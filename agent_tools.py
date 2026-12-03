"""Read-only data sources and the gated change executor for the Elite Master AI agent.

Everything in the "read" section only reads. The "changes" section is the single place
that can modify site content, and it is only ever called from the approval endpoints.
"""
import asyncio
import ipaddress
import json
import re
import socket
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import bleach
import httpx
from bs4 import BeautifulSoup

from admin_routes import normalize_seo
from database import db

BOT_UA = "EliteMasterSEOBot/1.2 (site audit; contact via elite-master.org.ua)"
LANGS = ("ua", "ru")
POST_SLUG_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
ALLOWED_TAGS = ["p", "br", "h2", "h3", "h4", "strong", "b", "em", "i", "u", "ul", "ol", "li", "a", "blockquote", "table", "thead", "tbody", "tr", "th", "td", "hr"]
ALLOWED_ATTRS = {"a": ["href", "title"]}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def clean_html(value: str) -> str:
    """Agent-written text is rendered as HTML on the public site, so strip anything unsafe."""
    value = (value or "").strip()
    if "<" not in value:
        return value
    return bleach.clean(value, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, protocols=["https", "http", "tel", "mailto"], strip=True)


def _words(text: str) -> int:
    return len(re.findall(r"\w+", text or ""))


# ---------------------------------------------------------------- read: own site

def _lang_fields(node, prefix=""):
    """Yield (path, {ua, ru}) for every bilingual text field inside a block."""
    if isinstance(node, dict):
        if any(k in node for k in LANGS) and all(isinstance(node.get(k, ""), str) for k in LANGS):
            yield prefix, {k: node.get(k, "") for k in LANGS}
            return
        for key, val in node.items():
            if key in ("id", "type"):
                continue
            yield from _lang_fields(val, f"{prefix}.{key}" if prefix else key)
    elif isinstance(node, list):
        for i, val in enumerate(node):
            yield from _lang_fields(val, f"{prefix}.{i}")


def _page_url(slug: str) -> str:
    return "/" if slug == "home" else f"/{slug}"


async def site_overview() -> dict:
    pages = await db.pages.find({}, {"_id": 0}).sort("order", 1).to_list(500)
    posts = await db.posts.find({}, {"_id": 0}).sort("created_at", -1).to_list(300)
    out_pages = []
    for p in pages:
        texts = [v["ua"] for b in p.get("blocks", []) for _, v in _lang_fields(b)]
        out_pages.append({
            "slug": p["slug"],
            "url": _page_url(p["slug"]),
            "published": p.get("published", True),
            "title": p.get("title", {}),
            "seo": normalize_seo(p.get("seo")),
            "block_types": [b.get("type") for b in p.get("blocks", [])],
            "words_ua": sum(_words(t) for t in texts),
            "updated_at": p.get("updated_at"),
        })
    out_posts = [{
        "slug": p["slug"],
        "url": f"/blog/{p['slug']}",
        "published": p.get("published", True),
        "title": p.get("title", {}),
        "seo": p.get("seo") or {},
        "words_ua": _words(BeautifulSoup(p.get("body", {}).get("ua", ""), "html.parser").get_text(" ")),
        "updated_at": p.get("updated_at"),
    } for p in posts]
    settings = await db.settings.find_one({"_key": "site"}, {"_id": 0, "phones": 1, "address": 1, "hours": 1, "brand": 1}) or {}
    return {"business": settings, "pages": out_pages, "posts": out_posts}


async def read_page(slug: str) -> dict:
    slug = (slug or "").strip("/") or "home"
    page = await db.pages.find_one({"slug": slug}, {"_id": 0})
    if not page:
        return {"error": f"Страница со slug '{slug}' не найдена"}
    blocks = []
    for b in page.get("blocks", []):
        blocks.append({"block_id": b.get("id"), "type": b.get("type"), "fields": {path: val for path, val in _lang_fields(b)}})
    return {
        "slug": page["slug"],
        "url": _page_url(page["slug"]),
        "published": page.get("published", True),
        "title": page.get("title", {}),
        "seo": normalize_seo(page.get("seo")),
        "blocks": blocks,
    }


async def read_post(slug: str) -> dict:
    post = await db.posts.find_one({"slug": (slug or "").strip("/")}, {"_id": 0})
    if not post:
        return {"error": f"Статья со slug '{slug}' не найдена"}
    return {k: post.get(k) for k in ("slug", "published", "title", "excerpt", "body", "seo", "created_at")}


async def site_stats() -> dict:
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=30)).isoformat()
    top = await db.analytics_sessions.aggregate([
        {"$match": {"started_at": {"$gte": since}}},
        {"$unwind": "$pages"},
        {"$group": {"_id": "$pages.path", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
        {"$limit": 10},
    ]).to_list(10)
    devices = await db.analytics_sessions.aggregate([
        {"$match": {"started_at": {"$gte": since}}},
        {"$group": {"_id": "$device.type", "count": {"$sum": 1}}},
    ]).to_list(10)
    return {
        "period": "последние 30 дней",
        "visits": await db.analytics_sessions.count_documents({"started_at": {"$gte": since}}),
        "leads_from_forms": await db.leads.count_documents({"created_at": {"$gte": since}}),
        "top_pages": [{"path": r["_id"], "views": r["count"]} for r in top],
        "devices": {str(r["_id"]): r["count"] for r in devices},
        "phone_taps": {k: v for k, v in (await call_stats()).items() if k in ("week", "month", "by_page", "pages_without_clicks", "by_device", "note")},
    }


# ---------------------------------------------------------------- read: external pages

async def _public_host(host: str) -> bool:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    return bool(infos)


def normalize_url(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, re.I):
        raw = "https://" + raw
    parsed = urlparse(raw)
    if not parsed.hostname or "." not in parsed.hostname:
        return ""
    return raw


async def _get(client: httpx.AsyncClient, url: str) -> httpx.Response:
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not await _public_host(parsed.hostname or ""):
            raise ValueError("адрес недоступен или не является публичным сайтом")
        resp = await client.get(url)
        if resp.is_redirect and resp.headers.get("location"):
            url = urljoin(url, resp.headers["location"])
            continue
        return resp
    raise ValueError("слишком много перенаправлений")


async def _robots_allows(client: httpx.AsyncClient, url: str) -> bool:
    parsed = urlparse(url)
    try:
        resp = await _get(client, f"{parsed.scheme}://{parsed.netloc}/robots.txt")
        if resp.status_code != 200:
            return True
        parser = RobotFileParser()
        parser.parse(resp.text.splitlines())
        return parser.can_fetch(BOT_UA, url)
    except Exception:
        return True


def summarize_html(html: str, url: str) -> dict:
    soup = BeautifulSoup(html[:1_500_000], "html.parser")
    host = urlparse(url).hostname or ""

    def meta(**attrs):
        tag = soup.find("meta", attrs=attrs)
        return (tag.get("content") or "").strip() if tag else ""

    schema_types = []
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (ValueError, TypeError):
            continue
        for item in data if isinstance(data, list) else [data]:
            if isinstance(item, dict) and item.get("@type"):
                schema_types.append(str(item["@type"]))

    internal, external, phones = [], {}, []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith("tel:"):
            phones.append(href[4:])
            continue
        if href.startswith(("mailto:", "#", "javascript:")):
            continue
        full = urljoin(url, href)
        link_host = urlparse(full).hostname or ""
        if link_host == host:
            internal.append(full.split("#")[0])
        elif link_host:
            external[link_host] = external.get(link_host, 0) + 1

    images = soup.find_all("img")
    title = soup.title.get_text(strip=True) if soup.title else ""
    canonical = soup.find("link", rel="canonical")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ")).strip()
    return {
        "url": url,
        "title": title,
        "title_length": len(title),
        "description": meta(name="description"),
        "canonical": canonical.get("href", "") if canonical else "",
        "html_lang": (soup.html.get("lang") if soup.html else "") or "",
        "h1": [h.get_text(" ", strip=True) for h in soup.find_all("h1")][:5],
        "h2": [h.get_text(" ", strip=True) for h in soup.find_all("h2")][:15],
        "words": _words(text),
        "text_excerpt": text[:700],
        "internal_links": len(set(internal)),
        "external_link_domains": dict(sorted(external.items(), key=lambda kv: -kv[1])[:15]),
        "images": len(images),
        "images_without_alt": sum(1 for i in images if not (i.get("alt") or "").strip()),
        "schema_types": sorted(set(schema_types)),
        "phones": sorted(set(phones))[:5],
        "has_open_graph": bool(meta(property="og:title")),
        "has_viewport": bool(meta(name="viewport")),
        "_internal_urls": list(dict.fromkeys(internal)),
        **({"note": "В HTML почти нет текста: страница, вероятно, собирается JavaScript в браузере. Полный текст мне недоступен, а поисковые роботы могут видеть её так же бедно."} if _words(text) < 60 else {}),
    }


async def fetch_url(raw_url: str, client: httpx.AsyncClient | None = None) -> dict:
    url = normalize_url(raw_url)
    if not url:
        return {"error": "Некорректный адрес"}
    own = client is None
    client = client or httpx.AsyncClient(timeout=12, headers={"User-Agent": BOT_UA}, follow_redirects=False)
    try:
        if not await _robots_allows(client, url):
            return {"url": url, "error": "robots.txt сайта запрещает ботам читать эту страницу — не читаю"}
        resp = await _get(client, url)
        if resp.status_code != 200:
            return {"url": url, "error": f"Сайт ответил кодом {resp.status_code}"}
        if "html" not in resp.headers.get("content-type", ""):
            return {"url": url, "error": "Это не HTML-страница"}
        return summarize_html(resp.text, str(resp.url))
    except Exception as e:
        return {"url": url, "error": f"Не удалось открыть страницу: {e}"}
    finally:
        if own:
            await client.aclose()


_ASSET_RE = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|pdf|zip|css|js|xml|ico)(\?|$)", re.I)


async def crawl_site(raw_url: str, extra_pages: int = 4) -> dict:
    """Read the home page plus a few internal pages of a site (read-only, polite)."""
    url = normalize_url(raw_url)
    if not url:
        return {"error": "Некорректный адрес"}
    async with httpx.AsyncClient(timeout=12, headers={"User-Agent": BOT_UA}, follow_redirects=False) as client:
        home = await fetch_url(url, client)
        if home.get("error"):
            return {"domain": urlparse(url).hostname, "error": home["error"], "pages": []}
        candidates = [u for u in home.pop("_internal_urls", []) if not _ASSET_RE.search(u) and u.rstrip("/") != home["url"].rstrip("/")]
        pages = [home]
        for link in candidates[:extra_pages]:
            page = await fetch_url(link, client)
            page.pop("_internal_urls", None)
            if not page.get("error"):
                pages.append(page)
    return {"domain": urlparse(url).hostname, "fetched_at": now_iso(), "pages": pages}


async def list_competitors() -> list:
    return await db.agent_competitors.find({"removed": {"$ne": True}}, {"_id": 0}).sort("created_at", 1).to_list(50)


async def competitor_snapshot(domain: str) -> dict:
    """Fresh crawl of a tracked competitor; stored so weekly reports can show what changed."""
    snap = await crawl_site(domain)
    if snap.get("pages"):
        await db.agent_snapshots.insert_one({"id": str(uuid.uuid4()), **snap})
        snap.pop("_id", None)
    return snap


# ---------------------------------------------------------------- changes (approval-gated)

ACTION_TYPES = {
    "update_seo": "SEO-заголовок и описание",
    "update_block_text": "Текст блока на странице",
    "create_post_draft": "Черновик статьи блога",
    "publish_post": "Публикация статьи",
}


def _resolve(block: dict, path: str):
    node = block
    for seg in path.split("."):
        if isinstance(node, list) and seg.isdigit() and int(seg) < len(node):
            node = node[int(seg)]
        elif isinstance(node, dict) and seg in node and seg not in ("id", "type"):
            node = node[seg]
        else:
            return None
    if isinstance(node, dict) and any(k in node for k in LANGS) and all(isinstance(node.get(k, ""), str) for k in LANGS):
        return node
    return None


async def _target(kind: str, slug: str):
    coll = db.posts if kind == "post" else db.pages
    return coll, await coll.find_one({"slug": (slug or "").strip("/") or "home"})


async def describe_action(action: dict) -> dict:
    """Validate a proposed action without changing anything. Returns {title, before, after} or raises ValueError."""
    kind, p = action.get("type"), action.get("params") or {}
    if kind not in ACTION_TYPES:
        raise ValueError(f"Неизвестный тип действия: {kind}")
    if kind == "update_seo":
        if p.get("lang") not in LANGS:
            raise ValueError("lang должен быть ua или ru")
        if not (p.get("title") or p.get("description")):
            raise ValueError("Нужен title и/или description")
        _, doc = await _target(p.get("target"), p.get("slug"))
        if not doc:
            raise ValueError(f"Не найдено: {p.get('target')} {p.get('slug')}")
        current = normalize_seo(doc.get("seo")).get(p["lang"], {})
        after = {k: str(p[k]).strip()[:400] for k in ("title", "description") if p.get(k)}
        return {
            "title": f"SEO ({p['lang'].upper()}) — {'статья' if p.get('target') == 'post' else 'страница'} /{doc['slug']}",
            "before": {k: current.get(k, "") for k in after},
            "after": after,
        }
    if kind == "update_block_text":
        if p.get("lang") not in LANGS:
            raise ValueError("lang должен быть ua или ru")
        _, page = await _target("page", p.get("page_slug"))
        if not page:
            raise ValueError(f"Страница {p.get('page_slug')} не найдена")
        block = next((b for b in page.get("blocks", []) if b.get("id") == p.get("block_id")), None)
        node = _resolve(block, str(p.get("path", ""))) if block else None
        if node is None:
            raise ValueError("Блок или текстовое поле не найдены — сначала прочитай страницу через read_page")
        value = clean_html(str(p.get("value", "")))
        if not value:
            raise ValueError("Пустой текст")
        return {
            "title": f"Текст ({p['lang'].upper()}) — страница /{page['slug']}, блок «{block.get('type')}», поле {p['path']}",
            "before": node.get(p["lang"], ""),
            "after": value,
        }
    if kind == "create_post_draft":
        slug = str(p.get("slug", "")).strip("/").lower()
        if not POST_SLUG_RE.match(slug):
            raise ValueError("Некорректный slug статьи (латиница, цифры, дефис)")
        if await db.posts.find_one({"slug": slug}):
            raise ValueError(f"Статья со slug {slug} уже существует")
        title = p.get("title") or {}
        body = p.get("body") or {}
        if not all(title.get(k) and body.get(k) for k in LANGS):
            raise ValueError("Нужны title и body на обоих языках (ua и ru)")
        return {
            "title": f"Черновик статьи /blog/{slug} (не публикуется)",
            "before": None,
            "after": {"title": title, "words_ua": _words(BeautifulSoup(body["ua"], "html.parser").get_text(" "))},
        }
    _, post = await _target("post", p.get("slug"))
    if not post:
        raise ValueError(f"Статья {p.get('slug')} не найдена")
    if post.get("published"):
        raise ValueError("Статья уже опубликована")
    return {"title": f"Опубликовать статью /blog/{post['slug']}", "before": "черновик", "after": "опубликована"}


async def apply_action(action: dict) -> dict:
    """Apply one approved action. Returns the undo record. Call ONLY after explicit human approval."""
    await describe_action(action)
    kind, p = action["type"], action["params"]
    stamp = now_iso()
    if kind == "update_seo":
        coll, doc = await _target(p.get("target"), p.get("slug"))
        seo = normalize_seo(doc.get("seo"))
        before = json.loads(json.dumps(seo))
        seo.setdefault(p["lang"], {})
        for key in ("title", "description"):
            if p.get(key):
                seo[p["lang"]][key] = str(p[key]).strip()[:400]
        await coll.update_one({"id": doc["id"]}, {"$set": {"seo": seo, "updated_at": stamp}})
        return {"kind": kind, "collection": coll.name, "doc_id": doc["id"], "seo": before}
    if kind == "update_block_text":
        _, page = await _target("page", p.get("page_slug"))
        block = next(b for b in page["blocks"] if b.get("id") == p["block_id"])
        node = _resolve(block, p["path"])
        before = node.get(p["lang"], "")
        node[p["lang"]] = clean_html(str(p["value"]))
        await db.pages.update_one({"id": page["id"]}, {"$set": {"blocks": page["blocks"], "updated_at": stamp}})
        return {"kind": kind, "doc_id": page["id"], "block_id": p["block_id"], "path": p["path"], "lang": p["lang"], "value": before}
    if kind == "create_post_draft":
        doc = {
            "id": str(uuid.uuid4()),
            "slug": str(p["slug"]).strip("/").lower(),
            "title": {k: str(p["title"][k]).strip() for k in LANGS},
            "excerpt": {k: str((p.get("excerpt") or {}).get(k, "")).strip() for k in LANGS},
            "body": {k: clean_html(str(p["body"][k])) for k in LANGS},
            "image": "",
            "published": False,
            "seo": {k: {kk: str(vv) for kk, vv in ((p.get("seo") or {}).get(k) or {}).items() if kk in ("title", "description")} for k in LANGS},
            "created_at": stamp,
            "updated_at": stamp,
            "created_by": "ai-agent",
        }
        await db.posts.insert_one(doc)
        return {"kind": kind, "doc_id": doc["id"]}
    _, post = await _target("post", p.get("slug"))
    await db.posts.update_one({"id": post["id"]}, {"$set": {"published": True, "updated_at": stamp}})
    return {"kind": kind, "doc_id": post["id"]}


async def revert_action(undo: dict) -> None:
    kind, stamp = undo["kind"], now_iso()
    if kind == "update_seo":
        await db[undo["collection"]].update_one({"id": undo["doc_id"]}, {"$set": {"seo": undo["seo"], "updated_at": stamp}})
    elif kind == "update_block_text":
        page = await db.pages.find_one({"id": undo["doc_id"]})
        block = next((b for b in (page or {}).get("blocks", []) if b.get("id") == undo["block_id"]), None)
        node = _resolve(block, undo["path"]) if block else None
        if node is None:
            raise ValueError("Блок больше не существует — откатить нельзя")
        node[undo["lang"]] = undo["value"]
        await db.pages.update_one({"id": page["id"]}, {"$set": {"blocks": page["blocks"], "updated_at": stamp}})
    elif kind in ("create_post_draft", "publish_post"):
        # The agent never deletes content: an unwanted draft just stays unpublished.
        await db.posts.update_one({"id": undo["doc_id"]}, {"$set": {"published": False, "updated_at": stamp}})


# ---------------------------------------------------------------- agent settings & Telegram

DEFAULT_SETTINGS = {"site_url": "", "tg_report": True, "tg_plan": True, "tg_changes": True, "tg_calls": True}


async def get_agent_settings() -> dict:
    doc = await db.agent_settings.find_one({"_key": "agent"}, {"_id": 0, "_key": 0}) or {}
    return {**DEFAULT_SETTINGS, **doc}


async def telegram_configured() -> bool:
    site = await db.settings.find_one({"_key": "site"}) or {}
    return bool(site.get("telegram_bot_token") and site.get("telegram_chat_id"))


async def notify(kind: str, title: str, body: str = "") -> bool:
    """Send an agent notification to the owner's Telegram if that kind is switched on."""
    from html import escape

    from telegram import send_telegram

    site = await db.settings.find_one({"_key": "site"}) or {}
    token, chat = site.get("telegram_bot_token"), site.get("telegram_chat_id")
    if not token or not chat or not (await get_agent_settings()).get(f"tg_{kind}"):
        return False
    text = f"<b>{escape(title)}</b>" + (f"\n\n{escape(body[:3500])}" if body else "")
    result = await send_telegram(token, chat, text)
    return bool(result and result.get("ok"))


# ---------------------------------------------------------------- call tracking (taps on phone numbers)

async def track_call_click(*, sid: str, path: str, phone: str, ua: str, lang: str = "") -> None:
    from analytics import parse_device

    recent = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    if await db.call_clicks.find_one({"sid": sid, "phone": phone, "at": {"$gte": recent}}):
        return
    device = parse_device(ua)
    await db.call_clicks.insert_one({"id": str(uuid.uuid4()), "at": now_iso(), "sid": sid, "path": path[:200], "phone": phone[:40], "lang": lang[:5], "device": device})
    await notify("calls", "Нажатие на телефон на сайте", f"Страница: {path}\nНомер: {phone}\nУстройство: {device.get('type')} · {device.get('os')}")


async def call_stats(days: int = 30) -> dict:
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=days)).isoformat()

    async def count(delta):
        return await db.call_clicks.count_documents({"at": {"$gte": (now - delta).isoformat()}})

    by_page = await db.call_clicks.aggregate([
        {"$match": {"at": {"$gte": since}}},
        {"$group": {"_id": "$path", "clicks": {"$sum": 1}}},
        {"$sort": {"clicks": -1}},
        {"$limit": 30},
    ]).to_list(30)
    views = await db.analytics_sessions.aggregate([
        {"$match": {"started_at": {"$gte": since}}},
        {"$unwind": "$pages"},
        {"$group": {"_id": "$pages.path", "views": {"$sum": 1}}},
    ]).to_list(500)
    view_map = {v["_id"]: v["views"] for v in views}
    by_phone = await db.call_clicks.aggregate([
        {"$match": {"at": {"$gte": since}}},
        {"$group": {"_id": "$phone", "clicks": {"$sum": 1}}},
        {"$sort": {"clicks": -1}},
    ]).to_list(20)
    by_device = await db.call_clicks.aggregate([
        {"$match": {"at": {"$gte": since}}},
        {"$group": {"_id": "$device.type", "clicks": {"$sum": 1}}},
    ]).to_list(10)
    pages = []
    for row in by_page:
        seen = view_map.get(row["_id"], 0)
        pages.append({"path": row["_id"], "clicks": row["clicks"], "views": seen, "rate": round(row["clicks"] / seen * 100, 1) if seen else None})
    silent = sorted(({"path": p, "views": v} for p, v in view_map.items() if p not in {r["_id"] for r in by_page}), key=lambda r: -r["views"])[:10]
    return {
        "today": await count(now - now.replace(hour=0, minute=0, second=0, microsecond=0)),
        "week": await count(timedelta(days=7)),
        "month": await count(timedelta(days=30)),
        "by_page": pages,
        "pages_without_clicks": silent,
        "by_phone": [{"phone": r["_id"], "clicks": r["clicks"]} for r in by_phone],
        "by_device": {str(r["_id"]): r["clicks"] for r in by_device},
        "recent": await db.call_clicks.find({}, {"_id": 0, "sid": 0}).sort("at", -1).to_list(40),
        "note": "Считаются нажатия на телефонные номера на сайте. Это намерение позвонить, а не состоявшийся разговор; набор номера вручную не учитывается.",
    }


# ---------------------------------------------------------------- keywords (free on-page coverage)

def _stems(text: str) -> list:
    return [w[: max(4, len(w) - 2)] for w in re.findall(r"\w+", (text or "").lower()) if len(w) > 2]


async def keyword_coverage() -> list:
    """For every tracked keyword find the best matching page of our own site. No external data."""
    keywords = await db.agent_keywords.find({"removed": {"$ne": True}}, {"_id": 0}).sort("created_at", 1).to_list(200)
    if not keywords:
        return []
    pages = await db.pages.find({"published": True}, {"_id": 0}).to_list(500)
    index = []
    for p in pages:
        seo = normalize_seo(p.get("seo"))
        head = " ".join([*(p.get("title") or {}).values(), *(seo.get(k, {}).get("title", "") for k in LANGS)]).lower()
        body = " ".join(v[k] for b in p.get("blocks", []) for _, v in _lang_fields(b) for k in LANGS).lower()
        index.append((p["slug"], head, body))
    out = []
    for kw in keywords:
        stems = _stems(kw["phrase"])
        best = None
        for slug, head, body in index:
            in_title = sum(1 for s in stems if s in head)
            in_text = sum(1 for s in stems if s in body)
            score = in_title * 2 + in_text
            if stems and (best is None or score > best["score"]):
                best = {"score": score, "slug": slug, "in_title": in_title == len(stems), "in_text": in_text == len(stems)}
        found = bool(best and best["score"] > 0)
        out.append({
            **kw,
            "best_page": _page_url(best["slug"]) if found else None,
            "in_title": bool(found and best["in_title"]),
            "in_text": bool(found and best["in_text"]),
            "position": None,
        })
    return out


# ---------------------------------------------------------------- robot view (what crawlers receive)

ROBOT_AGENTS = {
    "Googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "OAI-SearchBot (ChatGPT)": "Mozilla/5.0 (compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot)",
    "PerplexityBot": "Mozilla/5.0 (compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
}


def _robot_page(html: str, headers: dict) -> dict:
    soup = BeautifulSoup(html[:1_500_000], "html.parser")
    root = soup.find(id="root")
    title = soup.title.get_text(strip=True) if soup.title else ""
    desc = soup.find("meta", attrs={"name": "description"})
    robots_meta = soup.find("meta", attrs={"name": "robots"})
    canonical = soup.find("link", rel="canonical")
    h1 = len(soup.find_all("h1")) - len([h for n in soup.find_all("noscript") for h in n.find_all("h1")])
    noscript_words = sum(_words(n.get_text(" ")) for n in soup.find_all("noscript"))
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    words = _words(soup.body.get_text(" ") if soup.body else "")
    noindex_meta = "noindex" in ((robots_meta.get("content") if robots_meta else "") or "").lower()
    noindex_header = "noindex" in headers.get("x-robots-tag", "").lower()
    noindex = noindex_meta or noindex_header
    return {
        "title": title,
        "description": (desc.get("content") or "").strip() if desc else "",
        "canonical": canonical.get("href", "") if canonical else "",
        "noindex": noindex,
        "noindex_source": "заголовок сервера X-Robots-Tag" if noindex_header else ("метатег robots в HTML" if noindex_meta else ""),
        "h1": max(h1, 0),
        "words": words,
        "noscript_words": noscript_words,
        "empty_shell": bool(root is not None and not root.get_text(strip=True)) or words < 40,
    }


async def robot_check(raw_url: str) -> dict:
    """Fetch a page the way search and AI crawlers do and report what they actually receive."""
    url = normalize_url(raw_url)
    if not url:
        return {"error": "Укажите адрес сайта"}
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    checks, bots = [], []

    def add(key, label, status, detail):
        checks.append({"key": key, "label": label, "status": status, "detail": detail})

    async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
        for name, ua in ROBOT_AGENTS.items():
            try:
                resp = await _get_with_ua(client, url, ua)
                page = _robot_page(resp.text, {k.lower(): v for k, v in resp.headers.items()}) if resp.status_code == 200 else {}
                bots.append({"bot": name, "status_code": resp.status_code, "final_url": str(resp.url), **page})
            except Exception as e:
                bots.append({"bot": name, "error": str(e)[:200]})

        google = bots[0]
        if google.get("error") or google.get("status_code") != 200:
            add("reachable", "Страница открывается для робота", "fail", google.get("error") or f"Сайт ответил кодом {google.get('status_code')}")
        else:
            add("reachable", "Страница открывается для робота", "ok", f"Код 200, адрес {google['final_url']}")
            for bot in bots:
                if bot.get("status_code") != 200:
                    reason = "сайт временно ограничил частоту запросов (код 429) — повторите проверку через минуту" if bot.get("status_code") == 429 else (bot.get("error") or f"код ответа {bot.get('status_code')}")
                    add(f"content-{bot['bot']}", f"{bot['bot']} получает текст страницы", "warn", f"Не удалось проверить: {reason}")
                    continue
                if bot["empty_shell"]:
                    is_google = bot["bot"] == "Googlebot"
                    add(f"content-{bot['bot']}", f"{bot['bot']} получает текст страницы", "warn" if is_google else "fail",
                        f"В HTML только {bot['words']} слов видимого текста — страница собирается JavaScript в браузере. "
                        + ("Google умеет выполнять JavaScript, но индексирует такие страницы медленнее и менее надёжно." if is_google else "Этот робот JavaScript не выполняет и видит пустую страницу.")
                        + (f" Запасной текст без JavaScript: {bot['noscript_words']} слов." if bot["noscript_words"] else ""))
                else:
                    add(f"content-{bot['bot']}", f"{bot['bot']} получает текст страницы", "ok", f"{bot['words']} слов видимого текста, заголовков H1: {bot['h1']}")
            add("noindex", "Страница не закрыта от индексации", "fail" if google["noindex"] else "ok", (f"Найден запрет noindex ({google['noindex_source']}) — Google не покажет страницу."
                 + (" Это адрес предпросмотра: он закрыт от поиска намеренно, проверяйте адрес живого сайта." if "preview.emergentagent.com" in url else ""))
                if google["noindex"] else "Запрета noindex нет")
            add("title", "Заголовок и описание в HTML", "ok" if google["title"] and google["description"] else "warn",
                f"title: «{google['title'] or '—'}» ({len(google['title'])} симв.); description: {len(google['description'])} симв.")
            canon_host = urlparse(google["canonical"]).hostname if google["canonical"] else None
            if not google["canonical"]:
                add("canonical", "Канонический адрес", "warn", "В HTML, который получает робот, canonical отсутствует (он добавляется JavaScript после загрузки)")
            elif canon_host != urlparse(google["final_url"]).hostname:
                add("canonical", "Канонический адрес", "fail", f"canonical указывает на другой сайт: {google['canonical']}")
            else:
                add("canonical", "Канонический адрес", "ok", google["canonical"])

        robots_text = ""
        try:
            robots = await _get_with_ua(client, origin + "/robots.txt", BOT_UA)
            text = robots.text if robots.status_code == 200 and "html" not in robots.headers.get("content-type", "") else ""
            if not text:
                add("robots", "Файл robots.txt", "fail", "robots.txt не найден или вместо него отдаётся HTML-страница")
            else:
                robots_text = text
                parser = RobotFileParser()
                parser.parse(text.splitlines())
                allowed = parser.can_fetch("Googlebot", url)
                has_sitemap = "sitemap:" in text.lower()
                add("robots", "Файл robots.txt", "fail" if not allowed else ("ok" if has_sitemap else "warn"),
                    "Googlebot запрещено читать сайт" if not allowed else ("Доступ открыт, ссылка на карту сайта есть" if has_sitemap else "Доступ открыт, но нет строки Sitemap со ссылкой на карту сайта"))
        except Exception as e:
            add("robots", "Файл robots.txt", "fail", f"Не удалось прочитать: {e}")

        declared = [u for u in re.findall(r"(?im)^sitemap:\s*(\S+)", robots_text) if urlparse(u).hostname == parsed.hostname]
        sitemap_ok, html_instead = False, []
        for sm_url in list(dict.fromkeys(declared + [origin + "/sitemap.xml", origin + "/api/sitemap.xml"]))[:4]:
            try:
                sm = await _get_with_ua(client, sm_url, ROBOT_AGENTS["Googlebot"])
            except Exception:
                continue
            if sm.status_code == 200 and sm.text.lstrip().startswith("<?xml"):
                locs = re.findall(r"<loc>([^<]+)</loc>", sm.text)
                foreign = [u for u in locs if urlparse(u).hostname != parsed.hostname]
                add("sitemap", "Карта сайта (sitemap)", "warn" if foreign else "ok",
                    f"{sm_url}: {len(locs)} адресов" + (f", из них {len(foreign)} ведут на другой домен" if foreign else ""))
                sitemap_ok = True
                break
            if sm.status_code == 200 and "html" in sm.headers.get("content-type", ""):
                html_instead.append(sm_url)
        if not sitemap_ok:
            add("sitemap", "Карта сайта (sitemap)", "fail",
                ("По адресу " + ", ".join(html_instead) + " вместо XML-карты отдаётся обычная HTML-страница сайта — Google считает такую карту недействительной." if html_instead
                 else "Настоящая XML-карта сайта не найдена."))

    worst = "fail" if any(c["status"] == "fail" for c in checks) else ("warn" if any(c["status"] == "warn" for c in checks) else "ok")
    return {"id": str(uuid.uuid4()), "url": url, "checked_at": now_iso(), "verdict": worst, "checks": checks, "bots": bots}


async def _get_with_ua(client: httpx.AsyncClient, url: str, ua: str) -> httpx.Response:
    for _ in range(4):
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not await _public_host(parsed.hostname or ""):
            raise ValueError("адрес недоступен или не является публичным сайтом")
        resp = await client.get(url, headers={"User-Agent": ua})
        if resp.status_code == 429:
            await asyncio.sleep(6)
            resp = await client.get(url, headers={"User-Agent": ua})
        await asyncio.sleep(1.2)
        if resp.is_redirect and resp.headers.get("location"):
            url = urljoin(url, resp.headers["location"])
            continue
        return resp
    raise ValueError("слишком много перенаправлений")
