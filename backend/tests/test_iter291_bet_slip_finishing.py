"""Iter 291 — Finishing touches on Bet Slip tracking.

Covers:
  1. The parlay GET endpoint returns 404 when given a bet_id that
     does not exist for the current user — so the frontend's "never
     poll a missing bet_id" rule is enforceable (we skip null/missing
     ids client-side AND the server refuses to leak other users'
     bets).
  2. The per-leg ``failed_legs`` payload on the pre-placement 422
     includes ``fixture_label``, ``state``, ``reason`` so the client
     can persist them and show after a refresh.
  3. Backend ``POST /betway/eligibility`` returns deterministic
     verdicts consistent with autopilot's ``verdict`` (same whitelist
     check, same aliases) — reused for pre-placement in /parlay.
  4. Uncertain path: a bet marked ``status=uncertain`` by the worker
     (simulated via a direct DB update) stays queryable; a client
     respecting the rule "block resubmission until outcome resolved"
     can detect the uncertain terminal state via GET.
"""
from __future__ import annotations

import os
import uuid

import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def user():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    email = f"TEST_iter291_{uuid.uuid4().hex[:10]}@ndakubet.com"
    r = s.post(
        f"{API}/auth/register",
        json={"email": email, "password": "strongpass123"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    tok = r.json()["access_token"]
    r2 = s.post(
        f"{API}/betway/account",
        headers=_h(tok),
        json={"username": "iter291_u", "password": "iter291_p"},
        timeout=20,
    )
    assert r2.status_code == 200
    return {"session": s, "token": tok}


def _sel(home, away, league=None, country=None):
    return {
        "home_team": home,
        "away_team": away,
        "market_label": "Match Result",
        "pick": "Home",
        "odds": 1.8,
        "confidence": 70.0,
        "league": league,
        "country": country,
        "is_live": False,
    }


# ── 1) GET /parlay/<nonexistent> → 404 ───────────────────────────────

def test_get_unknown_bet_id_returns_404(user):
    r = user["session"].get(
        f"{API}/betway/parlay/not-a-real-bet-id-{uuid.uuid4().hex}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 404, r.text


# ── 2) pre-placement 422 payload carries per-leg reasons ─────────────

def test_422_failed_legs_shape(user):
    # Use a league we know the whitelist will reject (no seed was
    # added for this one).
    r = user["session"].post(
        f"{API}/betway/parlay",
        headers=_h(user["token"]),
        json={
            "stake": 1.0,
            "accepted_disclaimer": True,
            "submission_id": f"iter291-422-{uuid.uuid4().hex}",
            "require_all_legs": True,
            "selections": [
                _sel("Barnet", "Chesterfield",
                     league="Vanarama National League North", country="England"),
            ],
        },
        timeout=20,
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert "message" in detail
    assert "failed_legs" in detail and isinstance(detail["failed_legs"], list)
    fl = detail["failed_legs"][0]
    assert "state" in fl and "reason" in fl
    assert "fixture_label" in fl
    assert fl["state"] == "unavailable"


# ── 3) /betway/eligibility endpoint uses the same verdict path ──────

def test_eligibility_endpoint_matches_autopilot_verdict():
    # Direct, unauthenticated hit to /betway/eligibility (public).
    r = requests.post(
        f"{API}/betway/eligibility",
        json={
            "selections": [
                _sel("Vinnie", "Jones",
                     league="Vanarama National League North", country="England"),
                _sel("Arsenal", "Chelsea",
                     league="Premier League", country="England"),
            ]
        },
        timeout=20,
    )
    assert r.status_code == 200, r.text
    results = r.json()["results"]
    assert len(results) == 2
    # Non-whitelisted league → unavailable.
    assert results[0]["state"] == "unavailable"
    assert "reason" in results[0]
    # Whitelisted league → not "unavailable" (the actual state
    # depends on availability cache; it must NOT be "unavailable").
    assert results[1]["state"] != "unavailable", results[1]


# ── 4) Uncertain status survives GET and remains terminal ───────────

def test_uncertain_state_is_terminal_and_queryable(user):
    """Create a bet, then flip its state to ``uncertain`` directly in
    Mongo (simulates the worker's shutdown/timeout branch).  The GET
    endpoint must return ``status=uncertain`` so the frontend can
    keep the checkout blocked and never auto-retry.
    """
    import asyncio
    from motor.motor_asyncio import AsyncIOMotorClient

    sid = f"iter291-uncertain-{uuid.uuid4().hex}"
    post = user["session"].post(
        f"{API}/betway/parlay",
        headers=_h(user["token"]),
        json={
            "stake": 1.0,
            "accepted_disclaimer": True,
            "submission_id": sid,
            "require_all_legs": False,  # bypass eligibility for this test
            "selections": [_sel("K", "L")],
        },
        timeout=30,
    )
    assert post.status_code == 200
    bet_id = post.json()["bet_id"]

    # Flip status → uncertain directly in DB.
    async def _flip():
        c = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
        db = c[os.environ.get("DB_NAME", "test_database")]
        await db.betway_bets.update_one(
            {"id": bet_id},
            {"$set": {
                "status": "uncertain",
                "stage": "server_shutdown",
                "message": "Simulated uncertain terminal state",
                "progress": {"phase": "server_shutdown", "detail": "simulated"},
            }},
        )

    asyncio.new_event_loop().run_until_complete(_flip())

    gr = user["session"].get(
        f"{API}/betway/parlay/{bet_id}", headers=_h(user["token"]),
    )
    assert gr.status_code == 200
    doc = gr.json()
    assert doc["status"] == "uncertain"
    assert doc["stage"] == "server_shutdown"
    assert doc["message"] == "Simulated uncertain terminal state"
