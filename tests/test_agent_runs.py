"""Tests for the new polling chat-run endpoints (SSE-less long chat)."""
import os
import time

import pytest
import requests

def _load_backend_url():
    url = os.environ.get("REACT_APP_BACKEND_URL")
    if url:
        return url.rstrip("/")
    env = "/app/frontend/.env"
    if os.path.exists(env):
        for line in open(env):
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip().rstrip("/")
    raise RuntimeError("REACT_APP_BACKEND_URL not set")


BASE_URL = _load_backend_url()


@pytest.fixture(scope="module")
def admin_session():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={
        "email": "admin@elite-master.org.ua",
        "password": "EliteMaster2026!",
    }, timeout=20)
    assert r.status_code == 200, r.text
    return s


def test_chat_start_requires_auth():
    r = requests.post(f"{BASE_URL}/api/admin/agent/chat/start",
                      json={"session_id": "TEST_nolog1234", "text": "hi"}, timeout=10)
    assert r.status_code == 401


def test_runs_requires_auth():
    r = requests.get(f"{BASE_URL}/api/admin/agent/runs/unknown", timeout=10)
    assert r.status_code == 401


def test_runs_unknown_id_404(admin_session):
    r = admin_session.get(f"{BASE_URL}/api/admin/agent/runs/00000000-0000-0000-0000-000000000000", timeout=10)
    assert r.status_code == 404


def _poll(admin_session, run_id, max_s=160):
    events, next_cur, deadline = [], 0, time.time() + max_s
    while time.time() < deadline:
        r = admin_session.get(f"{BASE_URL}/api/admin/agent/runs/{run_id}?after={next_cur}", timeout=15)
        assert r.status_code == 200, r.text
        data = r.json()
        events.extend(data["events"])
        next_cur = data["next"]
        if data["done"]:
            return events
        time.sleep(0.7)
    pytest.fail(f"run did not complete in {max_s}s; events so far: {len(events)}")


def test_poehali_without_pending_plan_returns_hint(admin_session):
    sid = f"TEST_runpoehali_{int(time.time())}"
    r = admin_session.post(f"{BASE_URL}/api/admin/agent/chat/start",
                           json={"session_id": sid, "text": "поехали"}, timeout=10)
    assert r.status_code == 200
    run_id = r.json()["run_id"]
    assert isinstance(run_id, str) and len(run_id) >= 8
    events = _poll(admin_session, run_id, max_s=30)
    kinds = [e["type"] for e in events]
    assert "done" in kinds
    # no plan touched
    plan_events = [e for e in events if e["type"] == "plan"]
    assert plan_events == []
    delta_text = "".join(e.get("text", "") for e in events if e["type"] == "delta")
    assert "нет плана" in delta_text.lower() or "сейчас нет" in delta_text.lower()

    # Ensure the reply was saved to the dialog
    msgs = admin_session.get(f"{BASE_URL}/api/admin/agent/sessions/{sid}/messages", timeout=10).json()
    roles = [m["role"] for m in msgs]
    assert roles.count("user") == 1
    assert roles.count("assistant") == 1
    assert "нет плана" in msgs[-1]["text"].lower() or "сейчас нет" in msgs[-1]["text"].lower()


def test_short_chat_persists_reply(admin_session):
    sid = f"TEST_runshort_{int(time.time())}"
    r = admin_session.post(f"{BASE_URL}/api/admin/agent/chat/start",
                           json={"session_id": sid, "text": "привіт"}, timeout=10)
    assert r.status_code == 200
    run_id = r.json()["run_id"]
    events = _poll(admin_session, run_id, max_s=120)
    delta = "".join(e.get("text", "") for e in events if e["type"] == "delta").strip()
    assert len(delta) > 0, f"empty reply; events: {events}"
    assert events[-1]["type"] in ("done", "error") or any(e["type"] == "done" for e in events)

    msgs = admin_session.get(f"{BASE_URL}/api/admin/agent/sessions/{sid}/messages", timeout=10).json()
    assert msgs[-1]["role"] == "assistant"
    assert msgs[-1]["text"].strip() != ""
