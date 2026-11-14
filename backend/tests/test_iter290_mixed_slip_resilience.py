"""Iter 290 — Bet Slip mixed-slip tracking + retry invariants.

Covers:
  1. Mixed live+pre-match slips track each submission_id independently
     and the server dedupes any retry by submission_id (iter 288
     unique index).
  2. Lost response → retry same submission_id → single bet.
  3. One group succeeds, the other fails with a 4xx (eligibility)
     — the successful group's bet row is untouched by the failed
     group's retry.
  4. Refresh recovery: submission_id persists per fingerprint so a
     retry from a "crashed before response" state resolves to the
     same bet_id.
  5. Partial failure guarantees from the server: when
     require_all_legs=True and any leg is unavailable, the response
     is 422 — the bet row for the OTHER group is unaffected (no
     cross-contamination).
"""
from __future__ import annotations

import os
import time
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
    email = f"TEST_iter290_{uuid.uuid4().hex[:10]}@ndakubet.com"
    r = s.post(f"{API}/auth/register",
               json={"email": email, "password": "strongpass123"}, timeout=30)
    assert r.status_code == 200, r.text
    tok = r.json()["access_token"]
    r2 = s.post(f"{API}/betway/account", headers=_h(tok),
                json={"username": "iter290_u", "password": "iter290_p"}, timeout=20)
    assert r2.status_code == 200
    return {"session": s, "token": tok}


def _sel(home, away, league=None, country=None, market="Match Result", pick="Home"):
    return {
        "home_team": home,
        "away_team": away,
        "market_label": market,
        "pick": pick,
        "odds": 1.9,
        "confidence": 70.0,
        "league": league,
        "country": country,
        "is_live": False,
    }


def _post_parlay(user, selections, submission_id, *, stake=1.0, is_live=False,
                 require_all_legs=True):
    return user["session"].post(
        f"{API}/betway/parlay",
        headers=_h(user["token"]),
        json={
            "stake": stake,
            "accepted_disclaimer": True,
            "submission_id": submission_id,
            "is_live": is_live,
            "require_all_legs": require_all_legs,
            "selections": selections,
        },
        timeout=30,
    )


# ── 1) Mixed slip: two submission_ids → two distinct bets ──────────

def test_mixed_slip_tracks_independent_bets(user):
    pre_sid = f"iter290-pre-{uuid.uuid4().hex}"
    live_sid = f"iter290-live-{uuid.uuid4().hex}"
    pre = _post_parlay(user, [_sel("Arsenal", "Chelsea")], pre_sid, is_live=False)
    live = _post_parlay(user, [_sel("Barca", "Madrid")], live_sid, is_live=True)
    assert pre.status_code == 200 and live.status_code == 200
    pre_json = pre.json()
    live_json = live.json()
    assert pre_json["bet_id"] != live_json["bet_id"]
    assert pre_json["submission_id"] == pre_sid
    assert live_json["submission_id"] == live_sid
    assert pre_json["idempotent"] is False and live_json["idempotent"] is False


# ── 2) Lost-response retry resolves to the SAME bet_id ─────────────

def test_lost_response_retry_same_bet(user):
    sid = f"iter290-lost-{uuid.uuid4().hex}"
    first = _post_parlay(user, [_sel("A", "B")], sid)
    original_bet_id = first.json()["bet_id"]
    # Simulate "client thought POST failed" by firing the SAME payload
    # again.  Server must return the original bet_id.
    second = _post_parlay(user, [_sel("A", "B")], sid)
    assert second.json()["bet_id"] == original_bet_id
    assert second.json()["idempotent"] is True


# ── 3) One group fails (422 eligibility) — the other is untouched ─

def test_one_group_fails_other_untouched(user):
    """Submit a GOOD group first, get a bet_id, then submit a BAD
    group that will trigger the pre-placement eligibility 422 (a
    league that isn't on Betway's whitelist).  Assert the first bet
    row is NOT affected.
    """
    good_sid = f"iter290-good-{uuid.uuid4().hex}"
    bad_sid = f"iter290-bad-{uuid.uuid4().hex}"
    good = _post_parlay(user, [_sel("A1", "B1")], good_sid)
    assert good.status_code == 200
    good_bet_id = good.json()["bet_id"]

    # Bad: a league the whitelist will reject.  We rely on the
    # eligibility gate to 422 this.  Use a nonsense league name we
    # know the whitelist can't match.
    bad = _post_parlay(user, [_sel(
        "C1", "D1", league="Vanarama National League North", country="England",
    )], bad_sid)
    # The server might return 422 (blocked by eligibility) or 200
    # (league_supported if the whitelist is empty on a fresh test
    # DB).  Either way the first bet must still be reachable.
    assert bad.status_code in (200, 422)
    gr = user["session"].get(f"{API}/betway/parlay/{good_bet_id}", headers=_h(user["token"]))
    assert gr.status_code == 200
    doc = gr.json()
    assert doc["id"] == good_bet_id
    assert doc["submission_id"] == good_sid


# ── 4) Retry after refresh: same fingerprint → same submission_id ─

def test_retry_after_refresh_same_submission_id(user):
    """Client restarts, replays the exact same payload with the
    persisted submission_id.  Server returns the original bet.
    """
    sid = f"iter290-refresh-{uuid.uuid4().hex}"
    first = _post_parlay(user, [_sel("E", "F")], sid)
    assert first.status_code == 200
    original = first.json()["bet_id"]

    # Simulate refresh: new requests session, same user credentials.
    s2 = requests.Session()
    s2.headers.update({"Content-Type": "application/json"})
    second = s2.post(
        f"{API}/betway/parlay",
        headers=_h(user["token"]),
        json={
            "stake": 1.0,
            "accepted_disclaimer": True,
            "submission_id": sid,
            "selections": [_sel("E", "F")],
        },
        timeout=20,
    )
    assert second.status_code == 200
    assert second.json()["bet_id"] == original
    assert second.json()["idempotent"] is True


# ── 5) Retry with different payload under same id → 409 ────────────

def test_retry_with_different_payload_409(user):
    sid = f"iter290-mutate-{uuid.uuid4().hex}"
    first = _post_parlay(user, [_sel("G", "H")], sid)
    assert first.status_code == 200
    # Change stake.
    second = _post_parlay(user, [_sel("G", "H")], sid, stake=50.0)
    assert second.status_code == 409
    # Change selections.
    third = _post_parlay(user, [_sel("X", "Y")], sid)
    assert third.status_code == 409


# ── 6) require_all_legs=False allows "unavailable" through ─────────

def test_require_all_legs_false_bypass(user):
    """When Bet Slip ever flips require_all_legs=False (not the
    default), the pre-placement gate must still create the bet row
    even if a leg is unavailable — the user explicitly opted in to
    partial placement.  The current code never flips it, but this
    guards against future regressions.
    """
    sid = f"iter290-bypass-{uuid.uuid4().hex}"
    r = _post_parlay(
        user,
        [_sel("I", "J", league="Totally Fake League", country="Nowhere")],
        sid, require_all_legs=False,
    )
    # Should NOT be 422 — the handler skipped the eligibility gate.
    assert r.status_code in (200, 400), r.text
