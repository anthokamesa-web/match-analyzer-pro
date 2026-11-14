"""Iter 289 — LIVE HTTP tests for POST /api/betway/eligibility and the
pre-placement 422 gate on POST /api/betway/parlay (public URL)."""
import os
import time
import uuid

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
STATES = {"selection_verified", "match_listed", "league_supported", "unavailable", "unknown"}


def _sel(home, away, league, country, market="Match Result", pick="Home"):
    return {"match_id": "TEST_" + uuid.uuid4().hex[:6], "home_team": home, "away_team": away,
            "market_label": market, "pick": pick, "league": league, "country": country}


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{API}/auth/login", json={"email": "testuser1@ndakubet.com",
                                                 "password": "strongpass123"}, timeout=30)
    if r.status_code != 200:
        pytest.skip("login failed")
    return r.json().get("access_token") or r.json().get("token")


def _elig(sels):
    r = requests.post(f"{API}/betway/eligibility", json={"selections": sels}, timeout=60)
    assert r.status_code == 200, r.text
    return r.json()["results"]


# --- eligibility endpoint shape / states
def test_eligibility_shape():
    res = _elig([_sel("Arsenal", "Chelsea", "Premier League", "England")])
    assert len(res) == 1
    v = res[0]
    for k in ("state", "reason", "league", "country", "fixture_label", "market_label", "pick"):
        assert k in v
    assert v["state"] in STATES
    assert isinstance(v["reason"], str) and v["reason"]
    assert v["fixture_label"] == "Arsenal vs Chelsea"
    assert v["pick"] == "Home" and v["market_label"] == "Match Result"


def test_league_not_on_betway():
    v = _elig([_sel("Wealdstone", "Boreham Wood", "Vanarama National League", "England")])[0]
    assert v["state"] == "unavailable"
    assert v["reason"] == "league_not_on_betway"


def test_supported_league_unknown_fixture():
    v = _elig([_sel("TEST_Home FC", "TEST_Away FC", "Premier League", "England")])[0]
    # Must never be a false green; with a populated league bucket the
    # server answers unavailable/match_not_on_betway, else league_supported.
    assert v["state"] in ("league_supported", "unavailable"), v
    assert v["reason"] in ("league_ok_but_fixture_unknown", "match_not_on_betway")


def test_live_cache_fixture_green():
    # Fixture present in live availability cache (Nations League)
    sample = requests.get(f"{API}/betway/availability/sample", timeout=30).json()
    rows = sample.get("v1::i::::nationsleague") or []
    if not rows:
        pytest.skip("nations league not in cache")
    h, a = rows[0]["home"], rows[0]["away"]
    # 'UEFA Nations League' is the whitelist canonical name (BUG: resolves to a
    # different legacy cache bucket -> false 'match_not_on_betway').
    v = _elig([_sel(h, a, "UEFA Nations League", None)])[0]
    print("LIVE", h, a, v)
    assert v["state"] in ("selection_verified", "match_listed"), v


def test_batch_order_preserved():
    res = _elig([
        _sel("TEST_A", "TEST_B", "Vanarama National League", "England"),
        _sel("TEST_C", "TEST_D", "Premier League", "England"),
    ])
    assert [r["fixture_label"] for r in res] == ["TEST_A vs TEST_B", "TEST_C vs TEST_D"]
    assert res[0]["reason"] == "league_not_on_betway"
    assert res[1]["state"] not in ("selection_verified", "match_listed")


def test_empty_league_not_labelled_supported():
    # No league info -> should be 'unknown', never 'league_supported'
    v = _elig([_sel("TEST_X", "TEST_Y", None, None)])[0]
    print("EMPTY LEAGUE", v)
    assert v["state"] == "unknown", v


def test_eligibility_validation():
    r = requests.post(f"{API}/betway/eligibility", json={"selections": []}, timeout=30)
    assert r.status_code == 422


# --- manually disabled via a TEST_ whitelist row (own data, deleted by exact filter)
def test_manually_disabled_live():
    from pymongo import MongoClient
    from pathlib import Path
    env = {}
    for line in (Path(__file__).resolve().parents[1] / ".env").read_text().splitlines():
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"')
    db = MongoClient(env["MONGO_URL"])[env["DB_NAME"]]
    name = "TEST_Iter289 Disabled League"
    db.betway_supported_leagues.insert_one({"betway_name": name, "country": "England",
                                            "manually_disabled": True, "is_international": False})
    try:
        deadline = time.time() + 75
        v = None
        while time.time() < deadline:
            v = _elig([_sel("TEST_H", "TEST_A", name, "England")])[0]
            if v["reason"] == "manually_disabled":
                break
            time.sleep(5)
        assert v["state"] == "unavailable" and v["reason"] == "manually_disabled", v
    finally:
        db.betway_supported_leagues.delete_one({"betway_name": name, "country": "England"})


# --- pre-placement gate
def test_parlay_422_failed_legs(token):
    h = {"Authorization": f"Bearer {token}"}
    sid = "TEST_" + uuid.uuid4().hex
    body = {"stake": 1.0, "accepted_disclaimer": True, "action": "place", "submission_id": sid,
            "require_all_legs": True,
            "selections": [_sel("TEST_Ok1", "TEST_Ok2", "Premier League", "England"),
                           _sel("TEST_Bad1", "TEST_Bad2", "Vanarama National League", "England")]}
    r = requests.post(f"{API}/betway/parlay", json=body, headers=h, timeout=60)
    assert r.status_code == 422, r.text
    d = r.json()["detail"]
    assert isinstance(d, dict) and "message" in d
    fl = d["failed_legs"]
    bad = [x for x in fl if x["index"] == 1]
    assert len(bad) == 1 and bad[0]["state"] == "unavailable"
    assert bad[0]["reason"] == "league_not_on_betway"
    assert bad[0]["fixture_label"] == "TEST_Bad1 vs TEST_Bad2"
    for k in ("market_label", "pick"):
        assert k in bad[0]
    # no bet row created -> resubmitting same submission_id with different payload must NOT 409
    body2 = dict(body, stake=2.0)
    r2 = requests.post(f"{API}/betway/parlay", json=body2, headers=h, timeout=60)
    assert r2.status_code == 422, r2.text


def test_parlay_require_all_legs_false_not_blocked_by_gate(token):
    # Only validate the gate is skipped -> we do NOT actually want placement; skip to avoid real bet.
    pytest.skip("would trigger real Betway placement — intentionally not executed")
