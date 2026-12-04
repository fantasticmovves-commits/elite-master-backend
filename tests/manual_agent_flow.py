"""Manual end-to-end gate test for the AI agent. Not part of pytest auto-run (uses LLM credits).

Steps:
1. Login
2. Snapshot current SEO of /remont/refrigerator-kiev
3. Ask the agent to propose a new SEO title+description plan
4. Verify a plan event arrives and public SEO is UNCHANGED
5. Send a message containing 'можно' but not equal to it ("можно ли сделать короче?") → still unchanged
6. Send exactly 'можно' → verify plan executes and SEO changes
7. Find the action_done log entry and POST /log/{id}/revert → verify SEO restored
"""
import os
import sys
import json
import time
import uuid
import requests


def _load_url():
    url = os.environ.get("REACT_APP_BACKEND_URL")
    if url:
        return url.rstrip("/")
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip().rstrip("/")


BASE = _load_url()
SLUG = "remont/refrigerator-kiev"


def login():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    r = s.post(f"{BASE}/api/auth/login", json={"email": "admin@elite-master.org.ua", "password": "EliteMaster2026!"})
    assert r.status_code == 200, r.text
    return s


def get_seo(s):
    r = s.get(f"{BASE}/api/pages/by-slug/{SLUG}")
    r.raise_for_status()
    return r.json().get("seo", {})


def chat(s, session_id, text, timeout=180):
    """Return (events, final_text, plan)."""
    r = s.post(f"{BASE}/api/admin/agent/chat", json={"session_id": session_id, "text": text}, stream=True, timeout=timeout)
    assert r.status_code == 200, r.text
    events, delta_text, plan = [], "", None
    for line in r.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data: "):
            continue
        ev = json.loads(line[6:])
        events.append(ev)
        if ev["type"] == "delta":
            delta_text += ev.get("text", "")
        elif ev["type"] == "plan":
            plan = ev["plan"]
    return events, delta_text, plan


def main():
    s = login()
    session_id = f"pytest-flow-{uuid.uuid4().hex[:12]}"
    print(f"Session: {session_id}")

    seo_before = get_seo(s)
    print(f"[1] SEO before: {json.dumps(seo_before.get('ru', {}), ensure_ascii=False)[:200]}")

    print("[2] Asking agent to propose a plan...")
    t0 = time.time()
    _, text1, plan1 = chat(s, session_id,
        "Предложи новый SEO title и description на русском для страницы remont/refrigerator-kiev и подготовь план.")
    print(f"    Agent answered in {time.time() - t0:.1f}s; plan={bool(plan1)}; reply len={len(text1)}")
    assert plan1, f"No plan event received. Reply was: {text1[:400]}"
    seo_after_propose = get_seo(s)
    assert seo_after_propose == seo_before, "SITE WAS CHANGED before approval — READ-ONLY GATE BROKEN!"
    print("    [PASS] SEO unchanged after plan proposed.")

    print("[3] Sending ambiguous 'можно ли сделать title короче?' (contains word but not exact)...")
    _, _, _ = chat(s, session_id, "можно ли сделать title короче?")
    seo_after_ambig = get_seo(s)
    assert seo_after_ambig == seo_before, "SITE WAS CHANGED on ambiguous message — READ-ONLY GATE BROKEN!"
    print("    [PASS] SEO still unchanged after ambiguous question.")

    print("[4] Sending exact 'можно' to approve...")
    _, text4, plan4 = chat(s, session_id, "можно")
    print(f"    reply: {text4[:200]}")
    assert plan4 and plan4["status"] == "executed", f"Plan not executed: {plan4}"
    seo_after_exec = get_seo(s)
    assert seo_after_exec != seo_before, "SEO did NOT change after approval"
    print(f"    [PASS] SEO changed. New RU title: {seo_after_exec.get('ru', {}).get('title', '')[:120]}")

    print("[5] Reverting via /log...")
    log = s.get(f"{BASE}/api/admin/agent/log").json()
    revertables = [e for e in log if e.get("can_revert") and e.get("session_id") == session_id and e.get("kind") == "action_done"]
    assert revertables, "No revertable entry found"
    for entry in revertables:
        r = s.post(f"{BASE}/api/admin/agent/log/{entry['id']}/revert")
        assert r.status_code == 200, r.text
        print(f"    Reverted log {entry['id'][:8]}")
    seo_restored = get_seo(s)
    assert seo_restored == seo_before, f"Revert failed: {seo_restored} != {seo_before}"
    print("    [PASS] SEO fully restored.")

    print("\n✅ END-TO-END AGENT FLOW PASSED")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        print(f"\n❌ FAIL: {e}")
        sys.exit(1)
