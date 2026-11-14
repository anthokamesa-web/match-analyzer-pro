"""Iter 277 — Result-leakage-free x5 selector.

Pins the fix to ``x5_list_builder._build_x5_legs``: eligibility must
use only information available at selection time (kickoff / status),
NEVER ``outcome`` labels.

Scenarios covered (all with a frozen clock + frozen candidate pool):

  1. Swapping outcome labels (True ↔ False) on the same candidate
     pool produces the IDENTICAL leg set — proving the selector no
     longer leaks future information.
  2. A fixture whose kickoff has already passed relative to the
     frozen clock cannot enter a new prospective list — regardless
     of its confidence or outcome label.
  3. An unparseable / missing kickoff fails closed (not admitted) —
     we never admit a leg we can't certify as forward-looking.
  4. Existing locked snapshots are preserved verbatim by
     ``build_or_load_x5_snapshot`` even when the leakage-free
     selector would pick a different list.
  5. A fresh build at a frozen ``now_utc`` picks ONLY fixtures with
     kickoff > now_utc, honours Betway-eligibility, market whitelist
     and the ≥5.0 implied-odds stop-rule.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# Fixed "now" — all tests use this so the result is deterministic.
NOW_UTC = datetime(2026, 2, 15, 12, 0, 0, tzinfo=timezone.utc)


def _mk_candidates() -> List[Dict[str, Any]]:
    """Frozen candidate pool used across tests.

    Three fixtures:
      • m-future-hi  : kickoff NOW+6h, confidence 85, Double Chance
      • m-future-md  : kickoff NOW+8h, confidence 78, HT BTTS
      • m-past       : kickoff NOW-3h, confidence 99, Double Chance   ← ineligible
    Plus one non-X5 market on the future-hi fixture that must stay out
    of the pool regardless of outcome, and one Betway-ineligible leg
    at very high confidence to prove the Betway gate still applies.
    """
    return [
        {
            "match_id": "m-future-hi", "fixture_id": 1,
            "league_name": "EPL", "league_country": "England",
            "betway_eligible": True,
            "home": "A", "away": "B",
            "kickoff_iso": (NOW_UTC + timedelta(hours=6)).isoformat(),
            "market_type": "Double Chance", "prediction": "1X",
            "confidence": 85.0, "risk_level": "Low",
            "outcome": None,
        },
        {
            # Non-X5 market on the same fixture — must be excluded by
            # the market-whitelist filter, not by outcome.
            "match_id": "m-future-hi", "fixture_id": 1,
            "league_name": "EPL", "league_country": "England",
            "betway_eligible": True,
            "kickoff_iso": (NOW_UTC + timedelta(hours=6)).isoformat(),
            "market_type": "BTTS", "prediction": "Yes",
            "confidence": 95.0, "outcome": None,
        },
        {
            "match_id": "m-future-md", "fixture_id": 2,
            "league_name": "Serie A", "league_country": "Italy",
            "betway_eligible": True,
            "home": "C", "away": "D",
            "kickoff_iso": (NOW_UTC + timedelta(hours=8)).isoformat(),
            "market_type": "HT BTTS", "prediction": "No",
            "confidence": 78.0, "risk_level": "Low",
            "outcome": None,
        },
        {
            "match_id": "m-past", "fixture_id": 3,
            "league_name": "La Liga", "league_country": "Spain",
            "betway_eligible": True,
            "home": "E", "away": "F",
            "kickoff_iso": (NOW_UTC - timedelta(hours=3)).isoformat(),
            "market_type": "Double Chance", "prediction": "X2",
            "confidence": 99.0, "risk_level": "Low",
            "outcome": None,
        },
        {
            # Betway-ineligible — must never enter the pool even with
            # perfect confidence and a future kickoff.
            "match_id": "m-future-blocked", "fixture_id": 4,
            "league_name": "Lower League X", "league_country": "Nowhere",
            "betway_eligible": False,
            "kickoff_iso": (NOW_UTC + timedelta(hours=5)).isoformat(),
            "market_type": "Double Chance", "prediction": "1X",
            "confidence": 99.0, "outcome": None,
        },
    ]


def _leg_identity_set(result: Dict[str, Any]) -> set:
    return {
        (l.get("match_id"), l.get("market_type"), l.get("prediction"))
        for l in result.get("legs") or []
    }


# ── 1) Outcome-label swap must not change membership ────────────────

def test_outcome_label_swap_cannot_change_membership():
    from x5_list_builder import _build_x5_legs

    base = _mk_candidates()
    baseline = _build_x5_legs(base, now_utc=NOW_UTC)
    baseline_set = _leg_identity_set(baseline)

    # All picks are now stamped as losers (outcome=False).
    swapped_losers: List[Dict[str, Any]] = []
    for m in base:
        swapped_losers.append({**m, "outcome": False})
    r_losers = _build_x5_legs(swapped_losers, now_utc=NOW_UTC)
    assert _leg_identity_set(r_losers) == baseline_set, (
        "outcome=False labels leaked into selection — leg set changed"
    )

    # All picks are now stamped as winners (outcome=True).
    swapped_winners = [{**m, "outcome": True} for m in base]
    r_winners = _build_x5_legs(swapped_winners, now_utc=NOW_UTC)
    assert _leg_identity_set(r_winners) == baseline_set, (
        "outcome=True labels leaked into selection — leg set changed"
    )

    # Ordering + product must also be identical (the selector is pure
    # over selection-time info; swapping outcomes cannot nudge it).
    assert [l.get("match_id") for l in r_losers["legs"]] == \
           [l.get("match_id") for l in baseline["legs"]]
    assert round(r_winners["product"], 6) == round(baseline["product"], 6)


# ── 2) Already-started fixtures cannot enter a new prospective list ─

def test_already_started_fixtures_excluded():
    from x5_list_builder import _build_x5_legs

    base = _mk_candidates()
    res = _build_x5_legs(base, now_utc=NOW_UTC)
    ids = {l["match_id"] for l in res["legs"]}
    assert "m-past" not in ids, "a fixture whose kickoff already passed was admitted"
    # And even cranking confidence to the max doesn't rescue it — the
    # eligibility filter is selection-time, not confidence-driven.
    boosted = [
        {**m, "confidence": 99.0} if m["match_id"] == "m-past" else m
        for m in base
    ]
    res2 = _build_x5_legs(boosted, now_utc=NOW_UTC)
    assert "m-past" not in {l["match_id"] for l in res2["legs"]}


# ── 3) Unparseable / missing kickoff fails closed ───────────────────

def test_missing_or_garbage_kickoff_not_admitted():
    from x5_list_builder import _build_x5_legs

    rejects = [
        {
            "match_id": "m-no-ko", "betway_eligible": True,
            "market_type": "Double Chance", "prediction": "1X",
            "confidence": 95.0, "outcome": None,
            # No kickoff_iso at all.
        },
        {
            "match_id": "m-bad-ko", "betway_eligible": True,
            "market_type": "HT BTTS", "prediction": "No",
            "confidence": 95.0, "outcome": None,
            "kickoff_iso": "not-a-date",
        },
    ]
    res = _build_x5_legs(rejects, now_utc=NOW_UTC)
    assert res["legs"] == []


# ── 4) Betway-ineligible leagues excluded even with future kickoff ──

def test_betway_gate_still_applied():
    from x5_list_builder import _build_x5_legs

    base = _mk_candidates()
    res = _build_x5_legs(base, now_utc=NOW_UTC)
    assert "m-future-blocked" not in {l["match_id"] for l in res["legs"]}


# ── 5) Market whitelist still applied (non-X5 market excluded) ──────

def test_non_x5_markets_excluded():
    from x5_list_builder import _build_x5_legs

    base = _mk_candidates()
    res = _build_x5_legs(base, now_utc=NOW_UTC)
    # The BTTS market on m-future-hi was 95% confidence — it must NOT
    # appear because X5 only admits DC / HT BTTS / HT O/U 0.5.
    assert not any(l["market_type"] == "BTTS" for l in res["legs"])


# ── 6) Existing locked snapshot preserved verbatim ──────────────────

async def _snapshot_preserved_scenario():
    from x5_list_builder import build_or_load_x5_snapshot

    db = AsyncMongoMockClient()["test_iter277_snap_preserved"]
    date = NOW_UTC.strftime("%Y-%m-%d")
    # Seed a locked snapshot that includes a now-kicked-off fixture
    # AND a losing pick — neither of which the new selector would pick.
    await db.daily_picks_snapshots.insert_one({
        "date": date, "type": "x5", "list_key": "default",
        "created_at": NOW_UTC - timedelta(hours=10),
        "settled_at": None,
        "picks": [
            {"match_id": "locked-A", "market_type": "Double Chance",
             "prediction": "1X", "confidence": 80.0, "outcome": False,
             "kickoff_iso": (NOW_UTC - timedelta(hours=1)).isoformat(),
             "league_name": "EPL", "league_country": "England"},
            {"match_id": "locked-B", "market_type": "HT BTTS",
             "prediction": "No", "confidence": 75.0, "outcome": True,
             "kickoff_iso": (NOW_UTC + timedelta(hours=1)).isoformat(),
             "league_name": "Serie A", "league_country": "Italy"},
        ],
    })

    res = await build_or_load_x5_snapshot(
        db, date, only_betway_supported=False,
    )
    assert res["source"] == "snapshot"
    ids = {p["match_id"] for p in res["picks"]}
    assert ids == {"locked-A", "locked-B"}, "locked snapshot was mutated"


def test_existing_snapshot_preserved_verbatim():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_snapshot_preserved_scenario())


# ── 7) Fresh build at frozen clock picks the deterministic set ──────

def test_frozen_clock_fresh_build_deterministic():
    from x5_list_builder import _build_x5_legs

    base = _mk_candidates()
    res = _build_x5_legs(base, now_utc=NOW_UTC)
    ids = [l["match_id"] for l in res["legs"]]
    # highest-confidence future X5 pick first (85% DC on m-future-hi),
    # followed by 78% HT BTTS on m-future-md until product >= 5.0.
    assert ids[0] == "m-future-hi"
    # With confidences 85% and 78% the implied-odds product is
    # (100/85)*(100/78) ≈ 1.509 — below 5.0, so both legs are kept
    # and the builder stops at MAX_LEGS or exhausted pool.
    assert set(ids) == {"m-future-hi", "m-future-md"}
    # Product should equal product of implied odds, well below target.
    assert res["product"] < 5.0


# ── 8) `now_utc` advances → fewer legs; never retroactively "fixes" old picks ──

def test_now_advance_only_shrinks_prospective_pool():
    from x5_list_builder import _build_x5_legs

    base = _mk_candidates()
    # At NOW_UTC + 7h, m-future-hi has kicked off (6h after NOW) but
    # m-future-md (8h after NOW) is still future.  Only the latter stays.
    later = NOW_UTC + timedelta(hours=7)
    res = _build_x5_legs(base, now_utc=later)
    ids = {l["match_id"] for l in res["legs"]}
    assert ids == {"m-future-md"}
    # And at NOW_UTC + 1 day, everything has kicked off → empty list.
    way_later = NOW_UTC + timedelta(days=1)
    assert _build_x5_legs(base, now_utc=way_later)["legs"] == []
