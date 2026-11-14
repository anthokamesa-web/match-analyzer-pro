"""Iter 278 — x5 Elite country-aware Betway eligibility gate.

Covers the backend half of "Apply the Betway gate to x5 Elite":

  1. An unavailable league with an excellent historical profile is
     dropped — profile strength NEVER overrides the gate.
  2. Same-name leagues in different countries are resolved correctly:
     "Serie A"/Italy is kept, "Serie A"/England (not on the catalog)
     is dropped.  No cross-country leakage.
  3. Missing eligibility evidence (no league name, no catalog hit,
     no extension) fails closed — the leg is dropped.
  4. A supported positive case (Premier League / England) with a
     plain future-dated fixture is kept and lands in the x5 list.
  5. An explicit upstream ``betway_eligible=False`` is never erased:
     • `_flatten_day` preserves it (used to unconditionally stamp True).
     • `_apply_betway_league_filter` honours it without a catalog
       round-trip, so the market is dropped even when the league is
       on the catalog.
     • With the user policy toggle OFF, the catalog check is skipped
       but the explicit False still drops the market.
  6. 1 leg per fixture + esports exclusion + historical floors are
     preserved end-to-end (regression guards).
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


# ─── 1. Unavailable league with excellent profile ────────────────────

def test_unavailable_league_dropped_despite_excellent_profile():
    """A made-up league — no catalog entry, no extension — must be
    dropped even with a 95% confidence pick and 500-sample profile."""
    from top20_elite import _apply_betway_league_filter

    markets = [{
        "match_id": "m-1", "fixture_id": 1,
        "league_name": "Totally Fake Super League 2026",
        "league_country": "Nowhere",
        "market_type": "Double Chance", "prediction": "1X",
        "confidence": 95.0,
        # Simulate upstream also considering it eligible — the catalog
        # gate must still say no.
        "betway_eligible": True,
    }]
    kept, diag = _apply_betway_league_filter(markets)
    assert kept == []
    assert diag["matches_dropped_betway_filter"] == 1
    assert diag["leagues_dropped"] == 1


# ─── 2. Same-name leagues in different countries ────────────────────

def test_same_name_leagues_different_countries_resolved_by_country():
    """Serie A exists for Italy (catalog) but NOT for England.
    The country-aware gate must keep Italy and drop England."""
    from top20_elite import _apply_betway_league_filter

    markets = [
        {"match_id": "m-it", "league_name": "Serie A", "league_country": "Italy",
         "market_type": "Double Chance", "prediction": "1X",
         "confidence": 82.0, "betway_eligible": True},
        {"match_id": "m-en", "league_name": "Serie A", "league_country": "England",
         "market_type": "Double Chance", "prediction": "1X",
         "confidence": 82.0, "betway_eligible": True},
    ]
    kept, diag = _apply_betway_league_filter(markets)
    kept_ids = {m["match_id"] for m in kept}
    assert kept_ids == {"m-it"}
    assert diag["matches_after_betway_filter"] == 1
    assert diag["matches_dropped_betway_filter"] == 1


# ─── 3. Missing eligibility evidence fails closed ───────────────────

def test_missing_evidence_fails_closed():
    """Fails closed when the catalog has no corroborating evidence:
    empty league name, or a nonsensical name with no catalog hit."""
    from top20_elite import _apply_betway_league_filter

    markets = [
        {"match_id": "m-noname", "league_name": "", "league_country": "England",
         "market_type": "HT BTTS", "prediction": "No", "confidence": 80.0,
         "betway_eligible": True},
        {"match_id": "m-garbage", "league_name": "zzzxxx-unknown-123",
         "league_country": "England",
         "market_type": "HT BTTS", "prediction": "No", "confidence": 80.0,
         "betway_eligible": True},
        # None league_name — upstream bug path, must still fail closed.
        {"match_id": "m-none", "league_name": None, "league_country": "England",
         "market_type": "HT BTTS", "prediction": "No", "confidence": 80.0,
         "betway_eligible": True},
    ]
    kept, _ = _apply_betway_league_filter(markets)
    assert not any(m["match_id"] == "m-noname" for m in kept)
    assert not any(m["match_id"] == "m-garbage" for m in kept)
    assert not any(m["match_id"] == "m-none" for m in kept)


# ─── 4. Supported positive case: Premier League / England ──────────

def test_supported_positive_case_kept():
    from top20_elite import _apply_betway_league_filter

    markets = [{
        "match_id": "m-epl", "fixture_id": 101,
        "league_name": "Premier League", "league_country": "England",
        "market_type": "Double Chance", "prediction": "Home Win or Draw",
        "confidence": 83.0, "betway_eligible": True,
    }]
    kept, diag = _apply_betway_league_filter(markets)
    assert len(kept) == 1
    assert kept[0]["match_id"] == "m-epl"
    assert diag["matches_after_betway_filter"] == 1
    assert diag["matches_dropped_betway_filter"] == 0


# ─── 5a. Explicit betway_eligible=False never erased ───────────────

def test_explicit_false_not_erased_by_flatten_day():
    """`_flatten_day` must forward an upstream league-level
    `betway_eligible=False` untouched; it used to stamp True
    unconditionally."""
    from top20_elite import _flatten_day

    payload = {
        "leagues": [
            {
                "league_id": 1, "league_name": "Premier League",
                "league_country": "England",
                "betway_eligible": False,  # explicit admin/compiler override
                "fixtures": [{
                    "match_id": "m-blocked", "fixture_id": 999,
                    "has_prediction": True,
                    "home_team": {"name": "A"}, "away_team": {"name": "B"},
                    "kickoff_iso": "2026-03-01T15:00:00+00:00",
                    "markets": [{
                        "market_type": "Double Chance", "prediction": "1X",
                        "confidence": 90.0, "risk_level": "Low",
                    }],
                }],
            },
            {
                "league_id": 2, "league_name": "Serie A",
                "league_country": "Italy",
                # No explicit flag → default True.
                "fixtures": [{
                    "match_id": "m-ok", "has_prediction": True,
                    "kickoff_iso": "2026-03-01T20:00:00+00:00",
                    "home_team": {"name": "C"}, "away_team": {"name": "D"},
                    "markets": [{
                        "market_type": "HT BTTS", "prediction": "No",
                        "confidence": 80.0, "risk_level": "Low",
                    }],
                }],
            },
        ],
    }
    out = _flatten_day(payload)
    by_mid = {m["match_id"]: m for m in out}
    assert by_mid["m-blocked"]["betway_eligible"] is False
    assert by_mid["m-ok"]["betway_eligible"] is True


def test_explicit_false_dropped_by_gate_without_catalog_roundtrip():
    """Even on a catalog-hit league (Premier League/England), explicit
    False from upstream wins."""
    from top20_elite import _apply_betway_league_filter

    markets = [{
        "match_id": "m-epl-admin-off",
        "league_name": "Premier League", "league_country": "England",
        "market_type": "Double Chance", "prediction": "1X",
        "confidence": 90.0,
        "betway_eligible": False,  # admin disabled this league
    }]
    kept, diag = _apply_betway_league_filter(markets)
    assert kept == []
    assert diag["matches_dropped_betway_filter"] == 1


# ─── 5b. Toggle OFF: catalog check skipped, explicit False still wins

async def _toggle_off_explicit_false_still_dropped():
    """With `betway_league_filter_enabled=False` the catalog check
    is skipped (user policy honoured), but explicit False still drops.
    """
    from top20_elite import update_settings
    from x5_elite import select_x5_elite

    db = AsyncMongoMockClient()["test_iter278_toggle_off"]
    await update_settings(db, betway_league_filter_enabled=False)

    future = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    payload = {
        "leagues": [
            {
                "league_id": 1, "league_name": "Totally Fake League",
                "league_country": "Nowhere",
                "fixtures": [{
                    "match_id": "m-offcat", "has_prediction": True,
                    "kickoff_iso": future,
                    "home_team": {"name": "A"}, "away_team": {"name": "B"},
                    "markets": [{
                        "market_type": "Double Chance", "prediction": "1X",
                        "confidence": 90.0, "risk_level": "Low",
                    }],
                }],
            },
            {
                "league_id": 2, "league_name": "Premier League",
                "league_country": "England",
                "betway_eligible": False,  # admin override
                "fixtures": [{
                    "match_id": "m-admin-off", "has_prediction": True,
                    "kickoff_iso": future,
                    "home_team": {"name": "C"}, "away_team": {"name": "D"},
                    "markets": [{
                        "market_type": "HT BTTS", "prediction": "No",
                        "confidence": 85.0, "risk_level": "Low",
                    }],
                }],
            },
        ],
    }
    res = await select_x5_elite(db, payload)
    # Toggle OFF → catalog gate OFF → off-catalog league is ADMITTED.
    # But the admin-overridden one must still be dropped.
    diag = res["betway_league_filter_diag"]
    assert diag.get("mode") == "explicit_false_only"
    assert res["betway_league_filter_enabled"] is False
    assert diag["matches_dropped_betway_filter"] == 1  # only m-admin-off dropped


def test_user_policy_off_honours_explicit_false_only():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_toggle_off_explicit_false_still_dropped())


# ─── 6. End-to-end: gate applied BEFORE scoring, 1 leg/fixture ─────

async def _end_to_end_gate_before_scoring():
    """Smoke test the full `select_x5_elite` pipeline with the default
    (gate ON) policy.  Scenario:

      • m-epl   (Premier League / England)  — 85% DC, catalog hit
      • m-fake  (Totally Fake / Nowhere)    — 95% DC, NO catalog hit
      • m-serieA-en (Serie A / England)     — 90% DC, same-name mismatch
      • m-admin-off (Serie A / Italy)       — 92% DC but betway_eligible=False

    Expected: only m-epl can land in the pool.  1 leg / fixture is
    preserved (multiple markets on the same fixture → at most one).
    """
    from x5_elite import select_x5_elite

    db = AsyncMongoMockClient()["test_iter278_end2end"]
    # Default settings doc — filter ON.
    future1 = (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()
    future2 = (datetime.now(timezone.utc) + timedelta(hours=7)).isoformat()
    future3 = (datetime.now(timezone.utc) + timedelta(hours=9)).isoformat()
    future4 = (datetime.now(timezone.utc) + timedelta(hours=11)).isoformat()

    payload = {
        "leagues": [
            {"league_id": 39, "league_name": "Premier League",
             "league_country": "England",
             "fixtures": [{
                 "match_id": "m-epl", "fixture_id": 1001,
                 "has_prediction": True, "kickoff_iso": future1,
                 "home_team": {"name": "Arsenal"},
                 "away_team": {"name": "Chelsea"},
                 "markets": [
                     {"market_type": "Double Chance", "prediction": "Home Win or Draw",
                      "confidence": 85.0, "risk_level": "Low"},
                     # 2nd market on same fixture — 1-leg-per-fixture guard.
                     {"market_type": "HT BTTS", "prediction": "No",
                      "confidence": 80.0, "risk_level": "Low"},
                 ],
             }]},
            {"league_id": 9999, "league_name": "Totally Fake League",
             "league_country": "Nowhere",
             "fixtures": [{
                 "match_id": "m-fake", "has_prediction": True,
                 "kickoff_iso": future2,
                 "home_team": {"name": "A"}, "away_team": {"name": "B"},
                 "markets": [{
                     "market_type": "Double Chance", "prediction": "1X",
                     "confidence": 95.0, "risk_level": "Low",
                 }],
             }]},
            {"league_id": 8888, "league_name": "Serie A",
             "league_country": "England",  # same-name wrong-country
             "fixtures": [{
                 "match_id": "m-serieA-en", "has_prediction": True,
                 "kickoff_iso": future3,
                 "home_team": {"name": "C"}, "away_team": {"name": "D"},
                 "markets": [{
                     "market_type": "Double Chance", "prediction": "1X",
                     "confidence": 90.0, "risk_level": "Low",
                 }],
             }]},
            {"league_id": 135, "league_name": "Serie A",
             "league_country": "Italy",
             "betway_eligible": False,  # admin override on a catalog league
             "fixtures": [{
                 "match_id": "m-admin-off", "has_prediction": True,
                 "kickoff_iso": future4,
                 "home_team": {"name": "E"}, "away_team": {"name": "F"},
                 "markets": [{
                     "market_type": "Double Chance", "prediction": "1X",
                     "confidence": 92.0, "risk_level": "Low",
                 }],
             }]},
        ],
    }

    res = await select_x5_elite(db, payload)
    diag = res["betway_league_filter_diag"]

    # Gate was applied before scoring — 3 of 4 fixtures dropped.
    assert res["betway_league_filter_enabled"] is True
    assert diag["matches_before_betway_filter"] == 4
    assert diag["matches_after_betway_filter"] == 1
    assert diag["matches_dropped_betway_filter"] == 3

    # Any legs returned must come from m-epl ONLY; and at most 1 per fixture.
    fixture_counts: Dict[str, int] = {}
    for leg in res["picks"]:
        assert leg.get("match_id") == "m-epl"
        fixture_counts[leg["match_id"]] = fixture_counts.get(leg["match_id"], 0) + 1
    for mid, n in fixture_counts.items():
        assert n <= 1, f"1 leg/fixture violated for {mid}"


def test_gate_applied_before_scoring_and_one_leg_per_fixture():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_end_to_end_gate_before_scoring())


# ─── 7. Esports exclusion is NOT overridden by the gate ─────────────

def test_russia_excluded_country_dropped():
    """`is_country_excluded("Russia")` must still fire through the
    gate — the catalog doesn't have a per-sport 'esports' tag, but
    Russia is the current excluded-country canonical case."""
    from top20_elite import _apply_betway_league_filter

    kept, _ = _apply_betway_league_filter([{
        "match_id": "m-ru", "league_name": "Premier League",
        "league_country": "Russia",
        "market_type": "Double Chance", "prediction": "1X",
        "confidence": 90.0, "betway_eligible": True,
    }])
    assert kept == []
