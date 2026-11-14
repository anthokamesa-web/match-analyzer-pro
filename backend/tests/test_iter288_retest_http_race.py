"""Iter 288 retest — HTTP-level concurrent same-submission_id race (unique index
betway_bets_submission_uq) + regression of idempotent/409 response shapes."""
import os
import uuid
import concurrent.futures as cf
import pytest
import requests
from pymongo import MongoClient

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"

CREATED = []


def _db():
    from dotenv import dotenv_values
    env = dotenv_values("/app/backend/.env")
    return MongoClient(env["MONGO_URL"])[env["DB_NAME"]]


@pytest.fixture(scope="module", autouse=True)
def cleanup():
    yield
    if CREATED:
        _db().betway_bets.delete_many({"id": {"$in": list(set(CREATED))}})


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{API}/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"login failed {r.status_code}")
    return r.json()["access_token"]


def H(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _payload(sid, stake=1.0, home="TEST_RACE_A"):
    return {
        "stake": stake, "action": "booking_code", "accepted_disclaimer": True, "is_live": False,
        "require_all_legs": True, "submission_id": sid,
        "selections": [{"match_id": "t0", "home_team": home, "away_team": "TEST_RACE_B",
                        "market_label": "DC", "pick": "1X", "odds": 1.8, "confidence": 70}],
    }


# Unique index present in Mongo
def test_unique_index_exists():
    idx = {i["name"]: i for i in _db().betway_bets.list_indexes()}
    assert "betway_bets_submission_uq" in idx
    i = idx["betway_bets_submission_uq"]
    assert i.get("unique") is True
    assert i.get("partialFilterExpression") == {"submission_id": {"$type": "string"}}
    assert "sparse" not in i


# 4 (and 8) parallel POSTs same sid -> single bet_id, single doc
@pytest.mark.parametrize("n", [4, 8, 8])
def test_concurrent_same_sid_single_bet(token, n):
    sid = f"TEST_race-{uuid.uuid4().hex[:24]}"
    body = _payload(sid)
    with cf.ThreadPoolExecutor(max_workers=n) as ex:
        futs = [ex.submit(requests.post, f"{API}/betway/parlay", headers=H(token), json=body, timeout=40)
                for _ in range(n)]
        res = [f.result() for f in futs]
    codes = [r.status_code for r in res]
    print("codes", codes)
    assert all(c == 200 for c in codes), [r.text for r in res]
    data = [r.json() for r in res]
    ids = {d["bet_id"] for d in data}
    CREATED.extend(ids)
    assert len(ids) == 1, f"duplicate bets: {ids}"
    assert sum(1 for d in data if d["idempotent"] is False) == 1
    cnt = _db().betway_bets.count_documents({"submission_id": sid})
    assert cnt == 1
    print("idempotent response keys:", [sorted(d.keys()) for d in data if d["idempotent"]][:1])


# concurrent POSTs same sid with different payloads -> exactly one 200, rest 409 or 200 same id
def test_concurrent_mismatch_race(token):
    sid = f"TEST_race-{uuid.uuid4().hex[:24]}"
    bodies = [_payload(sid, stake=1.0 + i) for i in range(4)]
    with cf.ThreadPoolExecutor(max_workers=4) as ex:
        res = list(ex.map(lambda b: requests.post(f"{API}/betway/parlay", headers=H(token), json=b, timeout=40), bodies))
    codes = sorted(r.status_code for r in res)
    print("mismatch codes", codes)
    for r in res:
        if r.status_code == 200:
            CREATED.append(r.json()["bet_id"])
    assert codes.count(200) == 1 and codes.count(409) == 3
    assert _db().betway_bets.count_documents({"submission_id": sid}) == 1


# GET shape of a created bet
def test_progress_shape(token):
    assert CREATED
    g = requests.get(f"{API}/betway/parlay/{CREATED[0]}", headers=H(token), timeout=20)
    assert g.status_code == 200
    d = g.json()
    assert isinstance(d.get("progress"), dict) and "phase" in d["progress"] and "detail" in d["progress"]
    assert d["require_all_legs"] is True
