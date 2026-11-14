"""Iter 288 — extra Bet Slip checks: testuser1 idempotency, stage vocabulary
polling, concurrent duplicate submission_id race, auth guard."""
import os
import uuid
import time
import concurrent.futures as cf
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"

QUEUE_STAGES = {"queued", "waiting_for_slot", "acquiring_slot", "starting"}


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{API}/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"login failed {r.status_code}")
    return r.json()["access_token"]


def H(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _payload(sid=None, stake=1.0, teams=(("TEST_A", "TEST_B"),)):
    p = {
        "stake": stake, "action": "place", "accepted_disclaimer": True, "is_live": False,
        "require_all_legs": True,
        "selections": [{"match_id": f"t{i}", "home_team": h, "away_team": a,
                        "market_label": "DC", "pick": "1X", "odds": 1.8, "confidence": 70}
                       for i, (h, a) in enumerate(teams)],
    }
    if sid:
        p["submission_id"] = sid
    return p


# Auth guard
def test_parlay_requires_auth():
    r = requests.post(f"{API}/betway/parlay", json=_payload("x"), timeout=20)
    assert r.status_code in (401, 403)


# testuser1 account linked
def test_testuser1_linked(token):
    r = requests.get(f"{API}/betway/account", headers=H(token), timeout=20)
    assert r.status_code == 200 and r.json()["linked"] is True


# Idempotency + 409 + stage progression on testuser1
def test_idempotency_and_stage_flow(token):
    sid = f"TEST_iter288x-{uuid.uuid4().hex[:20]}"
    r1 = requests.post(f"{API}/betway/parlay", headers=H(token), json=_payload(sid), timeout=30)
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["status"] == "pending" and d1["idempotent"] is False and d1["submission_id"] == sid
    bet_id = d1["bet_id"]

    r2 = requests.post(f"{API}/betway/parlay", headers=H(token), json=_payload(sid), timeout=30)
    assert r2.status_code == 200
    assert r2.json()["bet_id"] == bet_id and r2.json()["idempotent"] is True
    print("idempotent response keys:", sorted(r2.json().keys()))

    r3 = requests.post(f"{API}/betway/parlay", headers=H(token), json=_payload(sid, stake=2.0), timeout=30)
    assert r3.status_code == 409
    r4 = requests.post(f"{API}/betway/parlay", headers=H(token),
                       json=_payload(sid, teams=(("TEST_X", "TEST_Y"),)), timeout=30)
    assert r4.status_code == 409

    seen = []
    for _ in range(8):
        g = requests.get(f"{API}/betway/parlay/{bet_id}", headers=H(token), timeout=15)
        assert g.status_code == 200
        doc = g.json()
        assert doc["require_all_legs"] is True
        assert isinstance(doc.get("progress"), dict) and "phase" in doc["progress"]
        seen.append((doc["status"], doc["stage"]))
        time.sleep(1.2)
    print("stage sequence:", seen)
    assert seen[0][1] in QUEUE_STAGES or seen[0][0] in ("running", "placed", "failed", "uncertain")
    assert "_id" not in doc


# Concurrent duplicate POSTs with same submission_id must not 500
def test_concurrent_same_submission_id(token):
    sid = f"TEST_iter288race-{uuid.uuid4().hex[:16]}"

    def post():
        return requests.post(f"{API}/betway/parlay", headers=H(token), json=_payload(sid), timeout=30)

    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(lambda _: post(), range(4)))
    codes = [r.status_code for r in results]
    print("race codes:", codes, [r.text[:120] for r in results])
    ok = [r for r in results if r.status_code == 200]
    assert all(c == 200 for c in codes), f"race produced non-200: {codes}"
    assert len({r.json()["bet_id"] for r in ok}) == 1
