"""Agent add-ons: SEO-data slot + keywords, call tracking, robot view, Telegram notifications."""
import uuid
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel, Field

import agent_tools as tools
from agent import agent_router, log_event
from analytics import is_bot
from database import db

track_router = APIRouter(prefix="/api")

# Nothing here is connected or paid for: these are the options shown to the owner.
SEO_PROVIDERS = [
    {
        "key": "gsc",
        "name": "Google Search Console",
        "price": "Бесплатно",
        "gives": "Реальные позиции, показы и клики вашего сайта по каждому запросу и странице. Данные самого Google.",
        "limits": "Только ваш сайт: позиций конкурентов и обратных ссылок по API нет.",
        "needs": "Привязанный собственный домен, опубликованный сайт и доступ к вашему аккаунту Google.",
        "status": "not_connected",
    },
    {
        "key": "dataforseo",
        "name": "DataForSEO",
        "price": "Оплата по факту, пополнение от ~$50 (ориентировочно — проверьте на сайте сервиса)",
        "gives": "Позиции любых сайтов (ваших и конкурентов), частотность ключевых слов, обратные ссылки.",
        "limits": "Платный. Нужен ваш аккаунт; подключается только после вашего согласия.",
        "needs": "Ваш аккаунт DataForSEO и ключ доступа — вводится в защищённой форме, не в чате.",
        "status": "not_connected",
    },
]


# ---------------------------------------------------------------- settings / Telegram

class AgentSettings(BaseModel):
    site_url: str = Field(default="", max_length=200)
    tg_report: bool = True
    tg_plan: bool = True
    tg_changes: bool = True
    tg_calls: bool = True


@agent_router.get("/settings")
async def settings_get():
    return {**await tools.get_agent_settings(), "telegram_configured": await tools.telegram_configured()}


@agent_router.put("/settings")
async def settings_put(payload: AgentSettings):
    data = payload.model_dump()
    if data["site_url"].strip():
        data["site_url"] = tools.normalize_url(data["site_url"])
        if not data["site_url"]:
            raise HTTPException(status_code=400, detail="Введите адрес сайта, например elite-master.com.ua")
    await db.agent_settings.update_one({"_key": "agent"}, {"$set": {**data, "updated_at": tools.now_iso()}}, upsert=True)
    await log_event("settings", "Изменены настройки агента")
    return {**data, "telegram_configured": await tools.telegram_configured()}


@agent_router.post("/telegram-test")
async def telegram_test():
    if not await tools.telegram_configured():
        raise HTTPException(status_code=400, detail="Сначала укажите токен бота и chat ID в разделе «Налаштування»")
    from telegram import send_telegram

    site = await db.settings.find_one({"_key": "site"}) or {}
    result = await send_telegram(site["telegram_bot_token"], site["telegram_chat_id"], "<b>Elite Master AI агент</b>\n\nТестовое сообщение: уведомления агента в Telegram работают.")
    if not result or not result.get("ok"):
        raise HTTPException(status_code=502, detail="Telegram не принял сообщение. Проверьте токен бота и chat ID")
    await log_event("telegram", "Отправлено тестовое сообщение в Telegram")
    return {"ok": True}


# ---------------------------------------------------------------- SEO data slot + keywords

class KeywordReq(BaseModel):
    phrase: str = Field(min_length=2, max_length=120)


@agent_router.get("/seo-data")
async def seo_data():
    return {"providers": SEO_PROVIDERS, "connected": None, "keywords": await tools.keyword_coverage()}


@agent_router.post("/keywords")
async def keyword_add(payload: KeywordReq):
    phrase = " ".join(payload.phrase.lower().split())
    if await db.agent_keywords.find_one({"phrase": phrase, "removed": {"$ne": True}}):
        raise HTTPException(status_code=400, detail="Это ключевое слово уже в списке")
    if await db.agent_keywords.count_documents({"removed": {"$ne": True}}) >= 100:
        raise HTTPException(status_code=400, detail="В списке уже 100 ключевых слов")
    await db.agent_keywords.insert_one({"id": str(uuid.uuid4()), "phrase": phrase, "created_at": tools.now_iso(), "removed": False})
    await log_event("keyword", f"Добавлено ключевое слово «{phrase}»")
    return {"ok": True}


@agent_router.delete("/keywords/{keyword_id}")
async def keyword_remove(keyword_id: str):
    doc = await db.agent_keywords.find_one_and_update({"id": keyword_id, "removed": {"$ne": True}}, {"$set": {"removed": True}})
    if not doc:
        raise HTTPException(status_code=404, detail="Ключевое слово не найдено")
    await log_event("keyword", f"Ключевое слово «{doc['phrase']}» убрано из списка")
    return {"ok": True}


# ---------------------------------------------------------------- call tracking

class CallClick(BaseModel):
    sid: str = Field(min_length=8, max_length=64)
    path: str = Field(min_length=1, max_length=200)
    phone: str = Field(min_length=3, max_length=40)
    lang: Optional[str] = ""


@track_router.post("/track/call")
async def track_call(payload: CallClick, request: Request, background_tasks: BackgroundTasks):
    ua = request.headers.get("user-agent", "")
    if is_bot(ua) or not payload.path.startswith("/") or payload.path.startswith("/admin"):
        return {"ok": True}
    background_tasks.add_task(tools.track_call_click, sid=payload.sid, path=payload.path, phone=payload.phone, ua=ua, lang=payload.lang or "")
    return {"ok": True}


@agent_router.get("/calls")
async def calls():
    return await tools.call_stats()


# ---------------------------------------------------------------- robot view

class RobotReq(BaseModel):
    url: str = Field(default="", max_length=300)


@agent_router.get("/robot-checks")
async def robot_checks():
    return await db.agent_robot_checks.find({}, {"_id": 0}).sort("checked_at", -1).to_list(20)


@agent_router.post("/robot-check")
async def robot_check_run(payload: RobotReq):
    url = payload.url.strip() or (await tools.get_agent_settings())["site_url"]
    result = await tools.robot_check(url)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    await db.agent_robot_checks.insert_one(dict(result))
    labels = {"ok": "всё в порядке", "warn": "есть замечания", "fail": "есть проблемы"}
    await log_event("robot_check", f"Проверка «Вид робота»: {result['url']} — {labels[result['verdict']]}")
    return result
