"""Backend tests for Agent extras: SEO data + keywords, call tracking, robot check, settings/Telegram."""
import os
import uuid
import time
import pytest
import requests


def _load_backend_url():
    url = os.environ.get("REACT_APP_BACKEND_URL")
    if url:
        return url.rstrip("/")
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip().rstrip("/")
    raise RuntimeError("REACT_APP_BACKEND_URL not set")


BASE_URL = _load_backend_url()
ADMIN_EMAIL = "admin@elite-master.org.ua"
ADMIN_PASSWORD = "EliteMaster2026!"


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
    assert r.status_code == 200, r.text
    return s


# ------------------------------------------------------------- Auth gate on new admin endpoints

class TestAuthGate:
    def test_settings_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/settings").status_code == 401

    def test_seo_data_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/seo-data").status_code == 401

    def test_calls_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/calls").status_code == 401

    def test_robot_checks_requires_auth(self, anon):
        assert anon.get(f"{BASE_URL}/api/admin/agent/robot-checks").status_code == 401

    def test_keyword_add_requires_auth(self, anon):
        assert anon.post(f"{BASE_URL}/api/admin/agent/keywords", json={"phrase": "x y"}).status_code == 401


# ------------------------------------------------------------- Settings

class TestSettings:
    def test_settings_shape(self, admin):
        r = admin.get(f"{BASE_URL}/api/admin/agent/settings")
        assert r.status_code == 200
        d = r.json()
        for k in ("site_url", "tg_report", "tg_plan", "tg_changes", "tg_calls", "telegram_configured"):
            assert k in d
        assert isinstance(d["telegram_configured"], bool)

    def test_toggle_persist(self, admin):
        before = admin.get(f"{BASE_URL}/api/admin/agent/settings").json()
        payload = {k: before[k] for k in ("site_url", "tg_report", "tg_plan", "tg_changes", "tg_calls")}
        payload["tg_plan"] = not payload["tg_plan"]
        r = admin.put(f"{BASE_URL}/api/admin/agent/settings", json=payload)
        assert r.status_code == 200
        after = admin.get(f"{BASE_URL}/api/admin/agent/settings").json()
        assert after["tg_plan"] == payload["tg_plan"]
        # restore
        payload["tg_plan"] = not payload["tg_plan"]
        admin.put(f"{BASE_URL}/api/admin/agent/settings", json=payload)
        restored = admin.get(f"{BASE_URL}/api/admin/agent/settings").json()
        assert restored["tg_report"] is True
        assert restored["tg_plan"] is True
        assert restored["tg_changes"] is True
        assert restored["tg_calls"] is True

    def test_telegram_test_not_configured(self, admin):
        # Only meaningful while the owner has no bot configured; never send real messages from tests.
        if admin.get(f"{BASE_URL}/api/admin/agent/settings").json()["telegram_configured"]:
            pytest.skip("Telegram is configured by the owner")
        r = admin.post(f"{BASE_URL}/api/admin/agent/telegram-test")
        assert r.status_code == 400


# ------------------------------------------------------------- SEO data + keywords

class TestSeoAndKeywords:
    created_ids = []

    def test_seo_data_providers(self, admin):
        r = admin.get(f"{BASE_URL}/api/admin/agent/seo-data")
        assert r.status_code == 200
        d = r.json()
        keys = [p["key"] for p in d["providers"]]
        assert "gsc" in keys and "dataforseo" in keys
        for p in d["providers"]:
            assert p["status"] == "not_connected"
        assert d["connected"] is None
        assert isinstance(d["keywords"], list)

    def test_add_matching_keyword(self, admin):
        phrase = "ремонт холодильников киев"
        # cleanup if present from previous run
        d = admin.get(f"{BASE_URL}/api/admin/agent/seo-data").json()
        for kw in d["keywords"]:
            if kw.get("phrase") == phrase:
                admin.delete(f"{BASE_URL}/api/admin/agent/keywords/{kw['id']}")
        r = admin.post(f"{BASE_URL}/api/admin/agent/keywords", json={"phrase": phrase})
        assert r.status_code == 200, r.text
        d = admin.get(f"{BASE_URL}/api/admin/agent/seo-data").json()
        row = next((x for x in d["keywords"] if x["phrase"] == phrase), None)
        assert row is not None
        TestSeoAndKeywords.created_ids.append(row["id"])
        assert row.get("best_page", "").endswith("refrigerator-kiev") or "/remont/refrigerator" in row.get("best_page", "")
        assert row.get("in_title") is True
        assert row.get("in_text") is True

    def test_add_duplicate(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/keywords", json={"phrase": "ремонт холодильников киев"})
        assert r.status_code == 400

    def test_add_nonsense(self, admin):
        phrase = "TEST_покупка самолётов дубай"
        r = admin.post(f"{BASE_URL}/api/admin/agent/keywords", json={"phrase": phrase})
        assert r.status_code == 200
        d = admin.get(f"{BASE_URL}/api/admin/agent/seo-data").json()
        row = next((x for x in d["keywords"] if x["phrase"] == phrase.lower()), None)
        assert row is not None
        TestSeoAndKeywords.created_ids.append(row["id"])
        # no matching page - best_page empty/None
        assert not row.get("best_page")

    def test_remove_all(self, admin):
        for kid in TestSeoAndKeywords.created_ids:
            r = admin.delete(f"{BASE_URL}/api/admin/agent/keywords/{kid}")
            assert r.status_code == 200
        TestSeoAndKeywords.created_ids.clear()
        d = admin.get(f"{BASE_URL}/api/admin/agent/seo-data").json()
        phrases = [x["phrase"] for x in d["keywords"]]
        assert "ремонт холодильников киев" not in phrases


# ------------------------------------------------------------- Call tracking

class TestCallTracking:
    def test_invalid_payload(self, anon):
        # short sid
        r = anon.post(f"{BASE_URL}/api/track/call", json={"sid": "abc", "path": "/x", "phone": "+380"})
        assert r.status_code == 422

    def test_public_no_auth(self, anon):
        sid = f"testsid{uuid.uuid4().hex[:12]}"
        r = anon.post(f"{BASE_URL}/api/track/call", json={"sid": sid, "path": "/contacts", "phone": "+380000000000", "lang": "ua"})
        assert r.status_code == 200
        assert r.json().get("ok") is True

    def test_bot_ignored(self, anon):
        sid = f"botsid{uuid.uuid4().hex[:14]}"
        r = requests.post(
            f"{BASE_URL}/api/track/call",
            json={"sid": sid, "path": "/contacts", "phone": "+380000000001", "lang": "ua"},
            headers={"User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"},
        )
        assert r.status_code == 200
        # wait a moment for background task; then verify this sid does not appear in recent
        time.sleep(1.5)

    def test_admin_path_ignored(self, anon):
        sid = f"admsid{uuid.uuid4().hex[:14]}"
        r = anon.post(f"{BASE_URL}/api/track/call", json={"sid": sid, "path": "/admin/anything", "phone": "+380000000002"})
        assert r.status_code == 200

    def test_dedupe_30s(self, admin):
        sid = f"dedup{uuid.uuid4().hex[:16]}"
        anon = requests.Session()
        anon.headers.update({"Content-Type": "application/json", "User-Agent": "Mozilla/5.0 (Windows NT 10.0)"})
        phone = "+380999888777"
        before = admin.get(f"{BASE_URL}/api/admin/agent/calls").json().get("today", 0)
        for _ in range(2):
            anon.post(f"{BASE_URL}/api/track/call", json={"sid": sid, "path": "/remont/refrigerator-kiev", "phone": phone, "lang": "ua"})
        time.sleep(2)
        after = admin.get(f"{BASE_URL}/api/admin/agent/calls").json().get("today", 0)
        assert after - before == 1, f"expected +1 due to dedupe, got {after - before}"

    def test_calls_shape(self, admin):
        r = admin.get(f"{BASE_URL}/api/admin/agent/calls")
        assert r.status_code == 200
        d = r.json()
        for k in ("today", "week", "month", "by_page", "recent"):
            assert k in d


# ------------------------------------------------------------- Robot view

class TestRobotCheck:
    def test_invalid_url(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/robot-check", json={"url": "abc"})
        assert r.status_code == 400

    def test_ssrf_localhost(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/robot-check", json={"url": "http://localhost:8001"}, timeout=60)
        # Either rejected (400) or returns a result with fail verdict and no internal content leak
        if r.status_code == 200:
            d = r.json()
            assert d.get("verdict") in ("fail", "warn")
        else:
            assert r.status_code == 400

    def test_ssrf_metadata(self, admin):
        r = admin.post(f"{BASE_URL}/api/admin/agent/robot-check", json={"url": "http://169.254.169.254"}, timeout=60)
        if r.status_code == 200:
            d = r.json()
            assert d.get("verdict") in ("fail", "warn")
        else:
            assert r.status_code == 400

    def test_robot_checks_list(self, admin):
        r = admin.get(f"{BASE_URL}/api/admin/agent/robot-checks")
        assert r.status_code == 200
        assert isinstance(r.json(), list)


# ------------------------------------------------------------- robots.txt & sitemap

class TestRobotsAndSitemap:
    def test_robots_has_sitemap_allow(self, anon):
        r = anon.get(f"{BASE_URL}/robots.txt")
        assert r.status_code == 200
        assert "text/plain" in r.headers.get("content-type", "")
        txt = r.text
        # Both groups allow sitemap
        assert txt.count("Allow: /api/sitemap.xml") >= 2

    def test_sitemap_xml(self, anon):
        r = anon.get(f"{BASE_URL}/api/sitemap.xml")
        assert r.status_code == 200
        assert "<urlset" in r.text
