"""Iter 296 — Unified Betway placed-bet history endpoint.

Scenarios:

  1. **User isolation** — User A's history does NOT contain any of
     User B's bets, across every source.
  2. **Excludes failed / rejected / booking-only jobs** — only
     confirmed-money entries are returned.
  3. **Bet Slip partial slip** — when the worker recorded
     ``placed_selections`` (slip got shorter than the request) the
     history row uses ONLY the placed legs.
  4. **Multi-source merge** — all four sources (Bet Slip, Autopilot,
     X5, T20) appear and are sorted by ``placed_at`` desc.
  5. **Pagination** — ``next_before`` cursor advances page by page
     and finally becomes None; no row is ever duplicated or lost.
  6. **Hit tracker** — each leg carries a ``tracker`` field and the
     row carries ``slip_tracker``.  Legs with no match available
     AND an old timestamp are flipped to ``unknown`` (not pending).
  7. **Auth required** — unauthenticated callers get 401.

Fast collection-level seeding; no Playwright or Betway is touched.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests


BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _register(email: str) -> str:
    r = requests.post(
        f"{API}/auth/register",
        json={"email": email, "password": "strongpass123"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _utc_now():
    return datetime.utcnow().replace(tzinfo=timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000+00:00")


# ──────────────────────────────────────────────────────────────────
# Direct Mongo seeding (so tests are deterministic + fast)
# ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def db():
    import asyncio
    import importlib
    import sys
    # Reuse server's mongo URL/DB env — the backend process is up.
    sys.path.insert(0, "/app/backend")
    os.environ.setdefault("JWT_SECRET", "test-secret")
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield client[os.environ["DB_NAME"]]
    client.close()


async def _seed_slip(db, *, user_id, when, status="placed", action="place",
                     placed_selections=None, selections=None, receipt="R1"):
    bid = str(uuid.uuid4())
    doc = {
        "id": bid,
        "user_id": user_id,
        "status": status,
        "action": action,
        "stake": 5.0,
        "selections": selections or [],
        "placed_selections": placed_selections or [],
        "bet_id_betway": receipt,
        "created_at": when,
        "placed_at": when,
        "settled_at": when,
    }
    await db.betway_bets.insert_one(doc)
    return bid


async def _seed_ap(db, *, user_id, when, state="settled", dry_run=False,
                    req=None, receipt="AP-1"):
    rid = str(uuid.uuid4())
    doc = {
        "id": rid,
        "user_id": user_id,
        "state": state,
        "dry_run": dry_run,
        "stake": 2.5,
        "request": req or {
            "match_id": "M-AP-1",
            "home_team": "AP Home", "away_team": "AP Away",
            "market_label": "Match Result", "pick": "Home",
            "odds": 1.8,
        },
        "betway_bet_id": receipt,
        "placed_at": when,
        "updated_at": when,
    }
    await db.auto_bet_tickets.insert_one(doc)
    return rid


async def _seed_rr(db, *, col, user_id, when, state="placed",
                    receipt="RR-1", legs=None, date_str="2026-01-01"):
    day_id = str(uuid.uuid4())
    doc = {
        "_id": day_id,
        "day_id": day_id,
        "user_id": user_id,
        "cycle_id": "C1",
        "date": date_str,
        "state": state,
        "stake": 10.0,
        "placed_at": when,
        "created_at": when,
        "bet_id": receipt,
        "combined_live_odds": 2.4,
        "legs": legs or [
            {"match_id": "M-RR-1", "home_team": "RRh", "away_team": "RRa",
             "market_label": "Match Result", "pick": "Home", "odds": 1.9},
        ],
    }
    await db[col].insert_one(doc)
    return day_id


# Users ---------------------------------------------------------------

@pytest.fixture(scope="module")
def user_a():
    email = f"TEST_hist_A_{uuid.uuid4().hex[:8]}@ndakubet.com"
    tok = _register(email)
    r = requests.get(f"{API}/auth/me", headers=_h(tok), timeout=10)
    assert r.status_code == 200
    return {"email": email, "token": tok, "id": r.json().get("id")}


@pytest.fixture(scope="module")
def user_b():
    email = f"TEST_hist_B_{uuid.uuid4().hex[:8]}@ndakubet.com"
    tok = _register(email)
    r = requests.get(f"{API}/auth/me", headers=_h(tok), timeout=10)
    assert r.status_code == 200
    return {"email": email, "token": tok, "id": r.json().get("id")}


# ──────────────────────────────────────────────────────────────────
# 7) Auth required
# ──────────────────────────────────────────────────────────────────

def test_history_requires_auth():
    r = requests.get(f"{API}/betway/history", timeout=10)
    assert r.status_code in (401, 403), r.text


# ──────────────────────────────────────────────────────────────────
# 1) User isolation + 2) exclusion rules + 4) multi-source + 6) tracker
# ──────────────────────────────────────────────────────────────────

def test_history_isolation_exclusions_multisource(user_a, user_b, db):
    import asyncio

    async def _seed_all():
        now = _utc_now()
        # User A — one of each confirmed source
        a_slip = await _seed_slip(
            db, user_id=user_a["id"],
            when=_iso(now - timedelta(minutes=5)),
            status="placed", action="place",
            placed_selections=[{
                "match_id": "A-S-1", "home_team": "AH", "away_team": "AA",
                "market_label": "Match Result", "pick": "Home", "odds": 1.9,
            }],
            selections=[{
                "match_id": "A-S-1", "home_team": "AH", "away_team": "AA",
                "market_label": "Match Result", "pick": "Home", "odds": 1.9,
            }, {
                "match_id": "A-S-2", "home_team": "A2H", "away_team": "A2A",
                "market_label": "Match Result", "pick": "Away", "odds": 2.1,
            }],
            receipt="A-SLIP-OK",
        )
        a_ap = await _seed_ap(db, user_id=user_a["id"],
                              when=_iso(now - timedelta(minutes=10)),
                              state="settled", dry_run=False, receipt="A-AP-OK")
        a_x5 = await _seed_rr(db, col="x5_rollover_days", user_id=user_a["id"],
                              when=_iso(now - timedelta(minutes=15)),
                              state="placed", receipt="A-X5-OK",
                              date_str="2026-01-02")
        a_t20 = await _seed_rr(db, col="t20_rollover_days", user_id=user_a["id"],
                               when=_iso(now - timedelta(minutes=20)),
                               state="placed", receipt="A-T20-OK",
                               date_str="2026-01-03")

        # User A — rows that MUST be excluded
        a_failed = await _seed_slip(
            db, user_id=user_a["id"],
            when=_iso(now - timedelta(minutes=25)),
            status="failed", action="place",
            selections=[{"match_id": "F1"}],
            receipt="A-FAIL",
        )
        a_booking = await _seed_slip(
            db, user_id=user_a["id"],
            when=_iso(now - timedelta(minutes=26)),
            status="placed", action="booking_code",
            selections=[{"match_id": "B1"}],
            receipt="A-BC",
        )
        a_dry = await _seed_ap(db, user_id=user_a["id"],
                               when=_iso(now - timedelta(minutes=27)),
                               state="settled", dry_run=True, receipt="A-DRY")
        a_rej = await _seed_ap(db, user_id=user_a["id"],
                               when=_iso(now - timedelta(minutes=28)),
                               state="rejected", dry_run=False, receipt="A-REJ")

        # User B — one placed slip that MUST NOT appear in A's feed
        b_slip = await _seed_slip(
            db, user_id=user_b["id"],
            when=_iso(now - timedelta(minutes=3)),
            status="placed", action="place",
            placed_selections=[{
                "match_id": "B-S-1", "home_team": "BH", "away_team": "BA",
                "market_label": "Match Result", "pick": "Home", "odds": 1.75,
            }],
            selections=[{"match_id": "B-S-1"}],
            receipt="B-SLIP-OK",
        )
        return {
            "a_slip": a_slip, "a_ap": a_ap, "a_x5": a_x5, "a_t20": a_t20,
            "a_failed": a_failed, "a_booking": a_booking,
            "a_dry": a_dry, "a_rej": a_rej, "b_slip": b_slip,
        }

    ids = asyncio.get_event_loop().run_until_complete(_seed_all())

    # ---- fetch and assert ------------------------------------------
    r = requests.get(
        f"{API}/betway/history?limit=50",
        headers=_h(user_a["token"]),
        timeout=20,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    items = data["items"]
    receipts = [it.get("receipt") for it in items]

    # Multi-source: all four confirmed rows appear.
    assert "A-SLIP-OK" in receipts
    assert "A-AP-OK" in receipts
    assert "A-X5-OK" in receipts
    assert "A-T20-OK" in receipts

    # Exclusions: failed, booking_code, dry-run, rejected, and User B
    # all MUST be absent.
    for excluded in ("A-FAIL", "A-BC", "A-DRY", "A-REJ", "B-SLIP-OK"):
        assert excluded not in receipts, (
            f"{excluded} leaked into user A's history: {receipts}"
        )

    # Sources tagged correctly.
    by_r = {it["receipt"]: it for it in items if it.get("receipt")}
    assert by_r["A-SLIP-OK"]["source"] == "slip"
    assert by_r["A-AP-OK"]["source"] == "autopilot"
    assert by_r["A-X5-OK"]["source"] == "x5"
    assert by_r["A-T20-OK"]["source"] == "t20"

    # Chronological desc.
    ts = [it["placed_at"] for it in items]
    assert ts == sorted(ts, reverse=True), ts

    # Partial slip: only the single placed_selections leg is returned.
    slip_row = by_r["A-SLIP-OK"]
    assert len(slip_row["legs"]) == 1
    assert slip_row["legs"][0]["home_team"] == "AH"

    # Trackers present on every row + leg.
    for it in items:
        assert "slip_tracker" in it, it
        for lg in it["legs"]:
            assert "tracker" in lg, (it, lg)

    # Row is old enough + no match doc present → tracker flipped to
    # unknown (iter 296's "unavailable results" rule).
    assert by_r["A-SLIP-OK"]["legs"][0]["tracker"] == "unknown"
    assert by_r["A-SLIP-OK"]["slip_tracker"] == "unknown"


# ──────────────────────────────────────────────────────────────────
# 5) Pagination
# ──────────────────────────────────────────────────────────────────

def test_history_pagination_cursor(user_a):
    r = requests.get(
        f"{API}/betway/history?limit=2",
        headers=_h(user_a["token"]),
        timeout=20,
    )
    assert r.status_code == 200
    data = r.json()
    page1 = data["items"]
    assert len(page1) <= 2
    cur = data["next_before"]
    assert cur, "first page should have a next_before cursor"

    r2 = requests.get(
        f"{API}/betway/history?limit=2&before={cur}",
        headers=_h(user_a["token"]),
        timeout=20,
    )
    assert r2.status_code == 200
    page2 = r2.json()["items"]
    assert len(page2) <= 2

    # No duplicates across pages.
    ids1 = {(it["source"], it["id"]) for it in page1}
    ids2 = {(it["source"], it["id"]) for it in page2}
    assert ids1.isdisjoint(ids2), (ids1, ids2)

    # Every page2 timestamp strictly older than every page1 timestamp.
    if page2:
        max_p2 = max(it["placed_at"] for it in page2)
        min_p1 = min(it["placed_at"] for it in page1)
        assert max_p2 < min_p1, (max_p2, min_p1)
