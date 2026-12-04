"""Backend tests for Elite Master AI agent v1.2 (read-only gate, competitors, cron auth, SSRF)."""
import os
import time
import uuid
import json
import pytest
import requests

def _load_backend_url():
    url = os.environ.get("REACT_APP_BACKEND_URL")
    if url:
        return url.rstrip("/")
    env_path = "/app/frontend/.env"
    if os.path.exists(env_path):
        with open(env_path) as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.split("=", 1)[1].strip().rstrip("/")
    raise RuntimeError("REACT_APP_BACKEND_URL not set")


BASE_URL = _load_backend_url()
ADMIN_EMAIL = "admin@elite-master.org.ua"
ADMIN_PASSWORD = "EliteMaster2026!"


# ------------------------------------------------------------- fixtures

@pytest.fixture(scope="module")
def anon():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def admin():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    r = s.post(f"{BASE_URL}/api/auth/login", json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD})
    assert r.status_code == 200, f"Admin login failed: {r.status_code} {r.text}"
    return s


# ------------------------------------------------------------- auth gate

class TestAuthGate:
    def test_state_requires_auth(self, anon):
        r = anon.get(f"{BASE_URL}/api/admin/agent/state")
        assert r.status_code == 401

    def test_log_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/log").status_code == 401

    def test_sessions_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/sessions").status_code == 401

    def test_competitors_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/competitors").status_code == 401

    def test_reports_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/reports").status_code == 401

    def test_chat_requires_auth(self, anon):
        r = anon.post(f"{BASE_URL}/api/admin/agent/chat", json={"session_id": "selftest0001", "text": "hello"})
        assert r.status_code == 401


# ------------------------------------------------------------- state

class TestState:
    def test_state_shape(self, admin):
        r = admin.get(f"{BASE_URL}/api/admin/agent/state")
        assert r.status_code == 200
        data = r.json()
        assert data["version"] == "1.2"
        assert data["mode"] == "read-only"
        assert data["seo_data_service"] is None
        assert "allowed_actions" in data
        allowed = data["allowed_actions"]
        for key in ("update_seo", "update_block_text", "create_post_draft", "publish_post"):
            assert key in allowed


# ------------------------------------------------------------- competitors CRUD

class TestCompetitors:
    created_ids = []

    def test_add_invalid(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/competitors", json={"url": "abc"})
        assert r.status_code == 400

    def test_add_valid(self, admin):
        # Use a unique TEST_ domain unlikely to clash; test spec says wikipedia.org
        payload = {"url": "wikipedia.org", "note": "TEST_pytest"}
        r = admin.post(f"{BASE_URL}/api/admin/agent/competitors", json=payload)
        # If already there from previous test run, clean then retry
        if r.status_code == 400 and "уже" in r.text:
            lst = admin.get(f"{BASE_URL}/api/admin/agent/competitors").json()
            for c in lst:
                if c["domain"] == "wikipedia.org":
                    admin.delete(f"{BASE_URL}/api/admin/agent/competitors/{c['id']}")
            r = admin.post(f"{BASE_URL}/api/admin/agent/competitors", json=payload)
        assert r.status_code == 200, r.text
        doc = r.json()
        assert doc["domain"] == "wikipedia.org"
        TestCompetitors.created_ids.append(doc["id"])

    def test_add_duplicate(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/competitors", json={"url": "wikipedia.org"})
        assert r.status_code == 400

    def test_list_contains(self, admin):
        r = admin.get(f"{BASE_URL}/api/admin/agent/competitors")
        assert r.status_code == 200
        domains = [c["domain"] for c in r.json()]
        assert "wikipedia.org" in domains

    def test_remove(self, admin):
        for cid in TestCompetitors.created_ids:
            r = admin.delete(f"{BASE_URL}/api/admin/agent/competitors/{cid}")
            assert r.status_code == 200
        TestCompetitors.created_ids.clear()
        lst = admin.get(f"{BASE_URL}/api/admin/agent/competitors").json()
        assert all(c["domain"] != "wikipedia.org" for c in lst)


# ------------------------------------------------------------- cron auth

class TestCronAuth:
    def test_no_auth(self, anon):
        r = anon.post(f"{BASE_URL}/api/cron/competitor-report", json={"run_id": "test-noauth"})
        assert r.status_code == 401

    def test_wrong_bearer(self, anon):
        r = anon.post(
            f"{BASE_URL}/api/cron/competitor-report",
            headers={"Authorization": "Bearer wrong-secret", "Content-Type": "application/json"},
            json={"run_id": "test-wrong"},
        )
        assert r.status_code == 401


# ------------------------------------------------------------- plan approve 409 on non-existent plan

class TestPlanErrors:
    def test_approve_nonexistent(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/plans/{uuid.uuid4()}/approve", json={})
        assert r.status_code == 409

    def test_reject_nonexistent(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/plans/{uuid.uuid4()}/reject")
        assert r.status_code == 409


# ------------------------------------------------------------- public page baseline

class TestPublicPage:
    def test_refrigerator_page_accessible(self, anon):
        r = anon.get(f"{BASE_URL}/api/pages/by-slug/remont/refrigerator-kiev")
        assert r.status_code == 200
        data = r.json()
        assert "seo" in data
        assert "ru" in data["seo"]


# ------------------------------------------------------------- chat read-only + confirm phrase without pending plan

class TestChatConfirmNoPlan:
    def test_confirm_phrase_without_pending(self, admin):
        """Sending 'поехали' with no pending plan must change nothing and reply that nothing to do."""
        session_id = f"pytest-{uuid.uuid4().hex[:16]}"
        r = admin.post(
            f"{BASE_URL}/api/admin/agent/chat",
            json={"session_id": session_id, "text": "поехали"},
            stream=True,
            timeout=30,
        )
        assert r.status_code == 200
        events = []
        for line in r.iter_lines(decode_unicode=True):
            if line and line.startswith("data: "):
                events.append(json.loads(line[6:]))
        kinds = [e["type"] for e in events]
        assert "done" in kinds
        # No plan event expected
        assert not any(e["type"] == "plan" for e in events)
        delta_text = "".join(e.get("text", "") for e in events if e["type"] == "delta")
        assert "нет плана" in delta_text.lower() or "не выполнено" in delta_text.lower()
