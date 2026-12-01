"""Tests for 2026-11 Autopilot self-learning feedback loop.

Covers:
  * Pure helpers — bucket mapping, Wilson lower bound.
  * Leg normalization — only settled non-void legs flow into stats.
  * Aggregator — hit-rate / Wilson / ROI per dimension.
  * ``decide_auto_exclusions`` — 20-leg / 45% rule.
  * ``decide_bucket_floors`` — 20-leg / 50% rule.
  * ``adjust_candidate_score`` — multiplier curve, veto paths, no-op
    when disabled.
  * ``LearningState.is_excluded`` / ``pair_lookup`` lookups.
  * ``rank_candidates`` honours the state (hard veto drops the
    candidate; score boost / penalty applied; ``None`` state is
    full no-op).
"""
from __future__ import annotations

import math
import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


# ─── Pure helpers ──────────────────────────────────────────────

def test_confidence_bucket_boundaries():
    from autopilot_learning import confidence_bucket
    assert confidence_bucket(None) == "unknown"
    assert confidence_bucket(0) == "lt_55"
    assert confidence_bucket(54.9) == "lt_55"
    assert confidence_bucket(55.0) == "55_65"
    assert confidence_bucket(64.9) == "55_65"
    assert confidence_bucket(65.0) == "65_75"
    assert confidence_bucket(74.9) == "65_75"
    assert confidence_bucket(75.0) == "75_85"
    assert confidence_bucket(84.9) == "75_85"
    assert confidence_bucket(85.0) == "gte_85"
    assert confidence_bucket(100.0) == "gte_85"


def test_odds_band_boundaries():
    from autopilot_learning import odds_band
    assert odds_band(None) == "unknown"
    assert odds_band(1.49) == "lt_150"
    assert odds_band(1.50) == "150_200"
    assert odds_band(1.99) == "150_200"
    assert odds_band(2.00) == "200_300"
    assert odds_band(2.99) == "200_300"
    assert odds_band(3.00) == "300_500"
    assert odds_band(4.99) == "300_500"
    assert odds_band(5.00) == "gte_500"


def test_wilson_lower_bound_known_values():
    from autopilot_learning import wilson_lower_bound
    # Zero legs → zero (no false boost).
    assert wilson_lower_bound(0, 0) == 0.0
    # 100% hit rate on tiny sample is penalised hard.
    assert wilson_lower_bound(3, 3) < 0.6
    # 50% at huge sample ≈ 0.5.
    w = wilson_lower_bound(500, 1000)
    assert 0.46 < w < 0.50
    # Must always be in [0, 1].
    for h, n in [(0, 10), (1, 1), (37, 101), (999, 1000)]:
        v = wilson_lower_bound(h, n)
        assert 0.0 <= v <= 1.0


# ─── Normalization ─────────────────────────────────────────────

def test_normalize_leg_rejects_void_and_null_outcome():
    from autopilot_learning import normalize_leg
    slip = {"id": "s1", "updated_at": "2026-11-20T12:00:00+00:00"}
    for outcome in ("void", "push", "cancelled", None, "pending"):
        leg = {"outcome": outcome, "odds": 1.75, "league": "L",
                "country": "C", "market_label": "Match Result",
                "pick": "Home"}
        assert normalize_leg(slip, leg, source="x", leg_index=0) is None


def test_normalize_leg_requires_positive_odds():
    from autopilot_learning import normalize_leg
    slip = {"id": "s1", "updated_at": "2026-11-20T12:00:00+00:00"}
    for odds in (None, 0, 0.5, 1.0, -1.0, "nan"):
        leg = {"outcome": "win", "odds": odds, "league": "L",
                "country": "C", "market_label": "MR", "pick": "Home"}
        assert normalize_leg(slip, leg, source="x", leg_index=0) is None


def test_normalize_leg_prefers_canonical_side_over_pick():
    from autopilot_learning import normalize_leg
    slip = {"id": "s1", "updated_at": "2026-11-20T12:00:00+00:00"}
    leg = {"outcome": "win", "odds": 2.1, "league": "EPL",
            "country": "England", "market_label": "Match Result",
            "pick": "Manchester City", "canonical_side": "home"}
    nl = normalize_leg(slip, leg, source="auto_parlay_slips", leg_index=0)
    assert nl is not None
    assert nl.pick_side == "home"


# ─── Aggregator ───────────────────────────────────────────────

def _leg(outcome="win", *, odds=1.80, league="EPL", country="England",
         market="Match Result", side="home", conf=72.0):
    from autopilot_learning import normalize_leg
    slip = {"id": "s1", "updated_at": "2026-11-20T12:00:00+00:00"}
    leg = {"outcome": outcome, "odds": odds, "league": league,
            "country": country, "market_label": market, "pick": side,
            "confidence": conf}
    return normalize_leg(slip, leg, source="auto_parlay_slips", leg_index=0)


def test_aggregate_stats_counts_hits_and_rois_per_dimension():
    from autopilot_learning import aggregate_stats
    legs = (
        [_leg("win", odds=2.0, market="Match Result")] * 6 +
        [_leg("loss", odds=2.0, market="Match Result")] * 4
    )
    stats = aggregate_stats(legs)
    mr = stats["market"][("Match Result",)]
    assert mr["legs"] == 10
    assert mr["hits"] == 6
    assert mr["hit_rate"] == 0.6
    # ROI = (6·(2-1) + 4·(-1)) / 10 = 0.2
    assert abs(mr["roi"] - 0.2) < 1e-6
    # Wilson lower is strictly less than naive 0.6 on 10 samples.
    assert mr["wilson_lower"] < 0.6
    # league_market composite tracks same counts under 3-tuple key.
    lm = stats["league_market"][("EPL", "England", "Match Result")]
    assert lm["legs"] == 10 and lm["hits"] == 6


def test_aggregate_stats_separates_odds_and_confidence_bands():
    from autopilot_learning import aggregate_stats
    legs = (
        [_leg("win",  odds=1.70, conf=70.0)] * 3 +    # 150_200 / 65_75
        [_leg("loss", odds=1.70, conf=70.0)] * 1 +
        [_leg("win",  odds=3.50, conf=80.0)] * 2 +    # 300_500 / 75_85
        [_leg("loss", odds=3.50, conf=80.0)] * 8      # bad high-odds streak
    )
    stats = aggregate_stats(legs)
    assert stats["odds_band"][("150_200",)]["hit_rate"] == 0.75
    assert stats["odds_band"][("300_500",)]["hit_rate"] == 0.2
    assert stats["conf_bucket"][("65_75",)]["legs"] == 4
    assert stats["conf_bucket"][("75_85",)]["legs"] == 10


# ─── decide_auto_exclusions / decide_bucket_floors ─────────────

def test_decide_auto_exclusions_triggers_at_threshold():
    from autopilot_learning import decide_auto_exclusions
    pair_stats = {
        ("EPL", "England", "Match Result"):
            {"legs": 25, "hits": 10, "hit_rate": 0.40,
              "wilson_lower": 0.25, "roi": -0.15},
        # Below sample floor — must not trip.
        ("La Liga", "Spain", "Match Result"):
            {"legs": 18, "hits": 6, "hit_rate": 0.333,
              "wilson_lower": 0.19, "roi": -0.2},
        # Below hit-rate but at sample floor — must trip.
        ("Serie A", "Italy", "BTTS"):
            {"legs": 20, "hits": 8, "hit_rate": 0.40,
              "wilson_lower": 0.22, "roi": -0.1},
        # Good hit-rate — must not trip.
        ("Bundesliga", "Germany", "Over 2.5"):
            {"legs": 50, "hits": 30, "hit_rate": 0.60,
              "wilson_lower": 0.47, "roi": 0.12},
    }
    out = decide_auto_exclusions(pair_stats)
    excluded_pairs = {(r["league"], r["country"], r["market_label"]) for r in out}
    assert ("EPL", "England", "Match Result") in excluded_pairs
    assert ("Serie A", "Italy", "BTTS") in excluded_pairs
    assert ("La Liga", "Spain", "Match Result") not in excluded_pairs
    assert ("Bundesliga", "Germany", "Over 2.5") not in excluded_pairs


def test_decide_bucket_floors_raises_underperforming_buckets():
    from autopilot_learning import decide_bucket_floors
    bucket_stats = {
        ("65_75",): {"legs": 30, "hits": 10, "hit_rate": 0.333,
                       "wilson_lower": 0.19, "roi": -0.15},
        ("75_85",): {"legs": 50, "hits": 35, "hit_rate": 0.70,
                       "wilson_lower": 0.58, "roi": 0.1},
        # Below sample floor — must not update.
        ("gte_85",): {"legs": 10, "hits": 2, "hit_rate": 0.20,
                        "wilson_lower": 0.05, "roi": -0.3},
    }
    floors = decide_bucket_floors(bucket_stats)
    # 65_75 → base 65 + 5 = 70.
    assert floors == {"65_75": 70.0}


# ─── adjust_candidate_score ────────────────────────────────────

def _state(*, enabled=True, pairs=None, excluded=None, floors=None):
    from autopilot_learning import LearningState, _norm
    s = LearningState(enabled=enabled)
    for key, row in (pairs or {}).items():
        s.pair_stats[tuple(_norm(x) for x in key)] = row
    for key in (excluded or []):
        s.excluded_pairs.add(tuple(_norm(x) for x in key))
    s.bucket_floor = dict(floors or {})
    return s


def test_adjust_candidate_score_noop_when_disabled():
    from autopilot_learning import adjust_candidate_score
    state = _state(enabled=False)
    score, meta = adjust_candidate_score(
        75.0, league="X", country="Y", market_label="Z",
        confidence=70.0, state=state,
    )
    assert score == 75.0
    assert meta["applied"] is False


def test_adjust_candidate_score_vetoes_excluded_pairs():
    from autopilot_learning import adjust_candidate_score
    state = _state(excluded=[("EPL", "England", "BTTS")])
    score, meta = adjust_candidate_score(
        80.0, league="EPL", country="England", market_label="BTTS",
        confidence=70.0, state=state,
    )
    assert score is None
    assert meta["reason"] == "auto_excluded_pair"


def test_adjust_candidate_score_enforces_bucket_floor():
    from autopilot_learning import adjust_candidate_score
    state = _state(floors={"65_75": 70.0})
    # confidence 66 → bucket 65_75 → floor 70 → veto.
    score, meta = adjust_candidate_score(
        80.0, league="X", country="Y", market_label="Z",
        confidence=66.0, state=state,
    )
    assert score is None
    assert meta["reason"] == "below_bucket_min_confidence"
    # confidence 71 → passes.
    score2, meta2 = adjust_candidate_score(
        80.0, league="X", country="Y", market_label="Z",
        confidence=71.0, state=state,
    )
    assert score2 == 80.0
    assert meta2["applied"] is False   # no stats → no nudge, but allowed


def test_adjust_candidate_score_requires_min_samples():
    from autopilot_learning import adjust_candidate_score
    state = _state(pairs={
        ("EPL", "England", "BTTS"): {"legs": 10, "hits": 8,
                                        "hit_rate": 0.8, "wilson_lower": 0.6,
                                        "roi": 0.5}
    })
    score, meta = adjust_candidate_score(
        80.0, league="EPL", country="England", market_label="BTTS",
        confidence=70.0, state=state,  # legs=10 < min_samples=15
    )
    assert score == 80.0
    assert meta["applied"] is False


def test_adjust_candidate_score_boosts_good_pair():
    from autopilot_learning import adjust_candidate_score
    state = _state(pairs={
        ("EPL", "England", "BTTS"): {"legs": 50, "hits": 36,
                                        "hit_rate": 0.72,
                                        "wilson_lower": 0.60,
                                        "roi": 0.3}
    })
    score, meta = adjust_candidate_score(
        80.0, league="EPL", country="England", market_label="BTTS",
        confidence=70.0, state=state,
    )
    assert score is not None
    assert meta["applied"] is True
    # multiplier = 0.5 + 0.60 = 1.10 → new score 88.0
    assert math.isclose(score, 88.0, abs_tol=0.01)
    assert math.isclose(meta["multiplier"], 1.10, abs_tol=0.01)


def test_adjust_candidate_score_penalises_poor_pair():
    from autopilot_learning import adjust_candidate_score
    state = _state(pairs={
        ("EPL", "England", "BTTS"): {"legs": 50, "hits": 18,
                                        "hit_rate": 0.36,
                                        "wilson_lower": 0.25,
                                        "roi": -0.2}
    })
    score, meta = adjust_candidate_score(
        80.0, league="EPL", country="England", market_label="BTTS",
        confidence=70.0, state=state,
    )
    # multiplier = max(0.70, 0.5 + 0.25) = 0.75 → new score 60.0
    assert math.isclose(score, 60.0, abs_tol=0.01)
    assert math.isclose(meta["multiplier"], 0.75, abs_tol=0.01)


def test_adjust_candidate_score_clamps_multiplier():
    from autopilot_learning import adjust_candidate_score
    # Extreme wilson lower (0.95) → multiplier clamps at 1.20.
    state_hot = _state(pairs={
        ("EPL", "England", "BTTS"): {"legs": 200, "hits": 190,
                                        "hit_rate": 0.95,
                                        "wilson_lower": 0.95,
                                        "roi": 0.9}
    })
    score, meta = adjust_candidate_score(
        100.0, league="EPL", country="England", market_label="BTTS",
        confidence=90.0, state=state_hot,
    )
    assert math.isclose(meta["multiplier"], 1.20, abs_tol=0.01)
    assert math.isclose(score, 120.0, abs_tol=0.01)
    # Extreme low wilson (0.05) → multiplier clamps at 0.70.
    state_cold = _state(pairs={
        ("EPL", "England", "BTTS"): {"legs": 200, "hits": 10,
                                        "hit_rate": 0.05,
                                        "wilson_lower": 0.02,
                                        "roi": -0.9}
    })
    score, meta = adjust_candidate_score(
        100.0, league="EPL", country="England", market_label="BTTS",
        confidence=70.0, state=state_cold,
    )
    assert math.isclose(meta["multiplier"], 0.70, abs_tol=0.01)
    assert math.isclose(score, 70.0, abs_tol=0.01)


def test_learning_state_normalises_case_and_whitespace():
    from autopilot_learning import LearningState
    s = _state(pairs={
        ("  Premier League  ", "England", "BTTS"): {"legs": 20, "hits": 12,
                                                        "hit_rate": 0.6,
                                                        "wilson_lower": 0.42,
                                                        "roi": 0.15},
    })
    # Lookup with a slightly different casing/whitespace — must hit.
    assert s.pair_lookup("premier league", "ENGLAND", " BTTS ") is not None
    # Exclusions use the same normalisation.
    s2 = _state(excluded=[("Premier League", "England", "BTTS")])
    assert s2.is_excluded("premier league ", "england", "btts")


# ─── Integration: rank_candidates honours learning_state ────────

def _schedule_payload(score_mod=0):
    """Minimal schedule payload with a single market."""
    from datetime import datetime, timezone, timedelta
    ko = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    return {
        "leagues": [{
            "league_name": "EPL",
            "league_country": "England",
            "betway_eligible": True,
            "fixtures": [{
                "match_id": "m1",
                "fixture_id": 1,
                "status": "NS",
                "kickoff_iso": ko,
                "home_team": {"name": "Home"},
                "away_team": {"name": "Away"},
                "markets": [{
                    # Must be a key in ``PROVIDER_MARKET_MAP`` so
                    # rank_candidates emits a candidate at all.
                    "market_type": "1X2 Match Result",
                    "prediction": "Home Win",
                    "confidence": 72.0 + score_mod,
                    "odds": 2.00,
                    "risk_level": "Medium",
                }],
            }],
        }],
    }


def _cfg():
    from autopilot_engine import AutopilotConfig
    return AutopilotConfig(
        min_confidence=55.0,
        allowed_markets=["FT_1X2"],
        kickoff_min_minutes_ahead=0,
        kickoff_max_hours_ahead=24,
        only_betway_eligible_leagues=False,
        exclude_high_risk=False,
    )


def test_rank_candidates_none_state_is_pure_noop():
    """Passing ``learning_state=None`` must give the exact same
    result as not passing it at all (backward compatibility)."""
    from autopilot_engine import rank_candidates
    a = rank_candidates(_schedule_payload(), _cfg())
    b = rank_candidates(_schedule_payload(), _cfg(), learning_state=None)
    assert len(a) == len(b) == 1
    assert a[0].score == b[0].score


def test_rank_candidates_drops_excluded_pair():
    from autopilot_engine import rank_candidates
    state = _state(excluded=[("EPL", "England", "1X2 Match Result")])
    out = rank_candidates(_schedule_payload(), _cfg(), learning_state=state)
    assert out == []


def test_rank_candidates_applies_score_boost_once_min_samples_met():
    from autopilot_engine import rank_candidates
    base = rank_candidates(_schedule_payload(), _cfg())[0].score
    state = _state(pairs={
        ("EPL", "England", "1X2 Match Result"): {
            "legs": 50, "hits": 36, "hit_rate": 0.72,
            "wilson_lower": 0.60, "roi": 0.3,
        }
    })
    boosted = rank_candidates(_schedule_payload(), _cfg(),
                                learning_state=state)
    assert len(boosted) == 1
    # Boosted score is ~1.10× the base.
    assert math.isclose(boosted[0].score, base * 1.10, rel_tol=0.01)
    # And the evaluation record carries the learning meta.
    rec = boosted[0].evaluation_record
    assert rec.get("learning", {}).get("applied") is True
    assert rec.get("learning", {}).get("samples") == 50


def test_rank_candidates_disabled_state_is_noop():
    """When the state is enabled=False, scores are untouched even if
    stats / exclusions are present in the state."""
    from autopilot_engine import rank_candidates
    base = rank_candidates(_schedule_payload(), _cfg())[0].score
    state = _state(
        enabled=False,
        pairs={("EPL", "England", "1X2 Match Result"): {
            "legs": 100, "hits": 80, "hit_rate": 0.80,
            "wilson_lower": 0.72, "roi": 0.5,
        }},
        excluded=[("EPL", "England", "1X2 Match Result")],
        floors={"65_75": 100.0},
    )
    out = rank_candidates(_schedule_payload(), _cfg(), learning_state=state)
    assert len(out) == 1
    assert math.isclose(out[0].score, base, abs_tol=0.01)
    # And NO learning meta attached.
    assert "learning" not in out[0].evaluation_record or \
            out[0].evaluation_record["learning"].get("applied") is False



# ─── Integration: real stored slips → settler → aggregator ───────
# These tests use mongomock_motor to feed through the entire path
# an actual Autopilot run would take: a PLACED parlay slip whose
# legs have NO pre-stored outcome, with finished matches /
# prediction_results sitting in Mongo.  We assert the settler
# persists the outcome back onto each leg, then the 30-day
# rebuild sees the newly-settled legs (settled_legs_scanned > 0)
# and the overview exposes the "N settled legs, last rebuild <time>"
# marker.

import asyncio
import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK,
                                    reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


async def _seed_placed_parlay_slip(db):
    """Insert a realistic Autopilot slip + 2 finished matches +
    prediction_results so the settler has material to work on."""
    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(hours=1)).isoformat()
    placed_iso = (now - timedelta(hours=3)).isoformat()

    # Two finished matches.  Home wins both → home-pick leg hits,
    # away-pick leg misses.
    await db.matches.insert_many([
        {"id": "match-A", "fixture_id": 1000001,
         "status": "FT", "goals_home": 2, "goals_away": 0,
         "ht_home": 1, "ht_away": 0, "minute": 90},
        {"id": "match-B", "fixture_id": 1000002,
         "status": "FT", "goals_home": 3, "goals_away": 1,
         "ht_home": 2, "ht_away": 0, "minute": 90},
    ])

    # prediction_results rows - authoritative outcome store.
    await db.prediction_results.insert_many([
        {"fixture_id": 1000001,
         "results": [{"market_label": "1X2 Match Result",
                       "prediction": "Home", "outcome": True}]},
        {"fixture_id": 1000002,
         "results": [{"market_label": "1X2 Match Result",
                       "prediction": "Away", "outcome": False}]},
    ])

    # Placed parlay slip - legs carry no outcome yet
    # (parlay_tracker.enrich_slip never persisted it).  One leg
    # carries ``quantum_confidence`` only, to prove normalize_leg
    # reads that field.
    await db.auto_parlay_slips.insert_one({
        "id": "slip-settler-1",
        "state": "placed",
        "placed_at": placed_iso,
        "updated_at": recent_iso,
        "legs": [
            {"match_id": "match-A", "fixture_id": 1000001,
             "league": "EPL", "country": "England",
             "market_label": "1X2 Match Result",
             "pick": "Home", "canonical_side": "home",
             "odds": 1.85, "placed_odds": 1.85,
             "quantum_confidence": 72.0},
            {"match_id": "match-B", "fixture_id": 1000002,
             "league": "La Liga", "country": "Spain",
             "market_label": "1X2 Match Result",
             "pick": "Away", "canonical_side": "away",
             "odds": 2.40, "placed_odds": 2.40,
             "confidence": 61.0},
        ],
    })


@_skip_no_mock
def test_leg_settler_persists_outcomes_from_stored_slips():
    """A placed parlay slip with finished matches should end up
    with per-leg outcome + settled_at written back onto the slip,
    and the aggregator should then count both legs."""
    async def _main():
        from autopilot_leg_settler import persist_settled_outcomes

        db = AsyncMongoMockClient().test_db
        await _seed_placed_parlay_slip(db)

        res = await persist_settled_outcomes(db)
        assert res["ok"] is True
        assert res["slips_scanned"] == 1
        assert res["legs_newly_settled"] == 2
        assert res["slips_newly_settled"] == 1

        slip = await db.auto_parlay_slips.find_one(
            {"id": "slip-settler-1"}, {"_id": 0},
        )
        assert slip is not None
        assert slip["state"] == "settled"
        assert slip["slip_tracker"] == "miss"  # one hit + one miss
        leg_a, leg_b = slip["legs"][0], slip["legs"][1]
        assert leg_a["outcome"] == "win"
        assert leg_a["tracker"] == "hit"
        assert leg_a["settled_at"]
        assert leg_b["outcome"] == "loss"
        assert leg_b["tracker"] == "miss"
        assert leg_b["settled_at"]

        # Second pass is a no-op (idempotent).
        res2 = await persist_settled_outcomes(db)
        assert res2["ok"] is True
        assert res2["legs_newly_settled"] == 0

    _run(_main())


@_skip_no_mock
def test_rebuild_stats_sees_settler_output_end_to_end():
    """Full chain: seed placed slip → rebuild_stats(window_days=30)
    → settler persists outcomes → aggregator counts them → overview
    exposes settled_legs_30d + last_rebuild_at."""
    async def _main():
        from autopilot_learning import (rebuild_stats, get_overview,
                                          set_enabled)

        db = AsyncMongoMockClient().test_db
        await set_enabled(db, True)
        await _seed_placed_parlay_slip(db)

        out = await rebuild_stats(db, window_days=30)
        assert out["settled_legs_scanned"] == 2
        assert out["settler"]["ok"] is True
        assert out["settler"]["legs_newly_settled"] == 2

        ov = await get_overview(db)
        assert ov["enabled"] is True
        assert ov["settled_legs_30d"] == 2
        assert ov["last_rebuild_at"]  # ISO string populated
        assert ov["last_rebuild_30d_at"]

    _run(_main())


@_skip_no_mock
def test_settler_skips_legs_with_failure_reason_and_non_placed_slips():
    """A slip with no placed_at must be invisible to the settler;
    a leg flagged failure_reason must never gain an outcome."""
    async def _main():
        from datetime import datetime, timezone, timedelta
        from autopilot_leg_settler import persist_settled_outcomes

        db = AsyncMongoMockClient().test_db
        now = datetime.now(timezone.utc)
        recent_iso = (now - timedelta(hours=1)).isoformat()

        # Finished match used by both slips.
        await db.matches.insert_one({
            "id": "match-X", "fixture_id": 2000001,
            "status": "FT", "goals_home": 1, "goals_away": 0,
            "ht_home": 0, "ht_away": 0, "minute": 90,
        })
        await db.prediction_results.insert_one({
            "fixture_id": 2000001,
            "results": [{"market_label": "1X2 Match Result",
                          "prediction": "Home", "outcome": True}],
        })

        # (1) Draft slip - never placed → must be skipped.
        await db.auto_parlay_slips.insert_one({
            "id": "slip-draft", "state": "draft",
            "placed_at": None, "updated_at": recent_iso,
            "legs": [{
                "match_id": "match-X", "fixture_id": 2000001,
                "league": "EPL", "country": "England",
                "market_label": "1X2 Match Result",
                "pick": "Home", "canonical_side": "home",
                "odds": 1.9, "placed_odds": 1.9, "confidence": 70.0,
            }],
        })

        # (2) Placed slip - one good leg + one leg carrying a
        # failure_reason (league_url_dead).  Only the good leg
        # should gain an outcome.
        await db.auto_parlay_slips.insert_one({
            "id": "slip-mixed", "state": "placed",
            "placed_at": recent_iso, "updated_at": recent_iso,
            "legs": [
                {"match_id": "match-X", "fixture_id": 2000001,
                 "league": "EPL", "country": "England",
                 "market_label": "1X2 Match Result",
                 "pick": "Home", "canonical_side": "home",
                 "odds": 1.9, "placed_odds": 1.9, "confidence": 70.0},
                {"match_id": "match-X", "fixture_id": 2000001,
                 "league": "UEFA Youth League",
                 "country": "International",
                 "market_label": "1X2 Match Result",
                 "pick": "Home", "canonical_side": "home",
                 "odds": 1.5, "placed_odds": 1.5, "confidence": 68.0,
                 "failure_reason": "league_url_dead"},
            ],
        })

        res = await persist_settled_outcomes(db)
        assert res["ok"] is True
        # Only the mixed slip is "placed".  Only the good leg settles.
        assert res["slips_scanned"] == 1
        assert res["legs_newly_settled"] == 1

        draft = await db.auto_parlay_slips.find_one(
            {"id": "slip-draft"}, {"_id": 0, "legs": 1},
        )
        assert draft["legs"][0].get("outcome") is None

        mixed = await db.auto_parlay_slips.find_one(
            {"id": "slip-mixed"}, {"_id": 0},
        )
        assert mixed["legs"][0]["outcome"] == "win"
        assert mixed["legs"][1].get("outcome") is None
        assert mixed["legs"][1]["failure_reason"] == "league_url_dead"

    _run(_main())


@_skip_no_mock
def test_extract_settled_legs_reads_quantum_confidence():
    """The aggregator must bucket a leg by its quantum_confidence
    when the display ``confidence`` field is absent."""
    async def _main():
        from datetime import datetime, timezone, timedelta
        from autopilot_learning import _extract_settled_legs

        db = AsyncMongoMockClient().test_db
        now = datetime.now(timezone.utc)
        recent_iso = (now - timedelta(hours=1)).isoformat()
        await db.auto_parlay_slips.insert_one({
            "id": "slip-qc", "state": "settled",
            "placed_at": recent_iso, "updated_at": recent_iso,
            "settled_at": recent_iso,
            "legs": [{
                "outcome": "win", "odds": 1.9, "placed_odds": 1.9,
                "league": "EPL", "country": "England",
                "market_label": "1X2 Match Result",
                "pick": "Home", "canonical_side": "home",
                "quantum_confidence": 78.0,  # no ``confidence`` key
            }],
        })
        legs = await _extract_settled_legs(db, window_days=30)
        assert len(legs) == 1
        assert legs[0].confidence == 78.0

    _run(_main())



# ─── 2026-11-IV — tag_recent_missed_legs integration ─────────────

@_skip_no_mock
def test_tag_recent_missed_legs_resolves_fixture_id_from_match_id():
    """A lost Autopilot leg that carries ``match_id`` +
    ``kickoff_utc`` (but no ``fixture_id``, no ``kickoff``) must:
      * resolve its fixture_id by looking up db.matches by id,
      * pass that fixture_id + fallback kickoff + quantum_confidence
        into miss_analyzer.analyze_miss,
      * persist the resulting miss_reason onto the leg.
    """
    async def _main():
        import autopilot_learning as al
        from datetime import datetime, timezone, timedelta

        db = AsyncMongoMockClient().test_db
        now = datetime.now(timezone.utc)
        placed_iso = (now - timedelta(hours=3)).isoformat()
        recent_iso = (now - timedelta(hours=1)).isoformat()

        # Companion match doc — this is where the fixture_id lives.
        await db.matches.insert_one({
            "id": "match-xyz",
            "fixture_id": 7777001,
            "status": "FT",
            "goals_home": 0, "goals_away": 2,
        })

        # Placed slip with a LOST leg that only carries match_id +
        # kickoff_utc + quantum_confidence (no fixture_id, no
        # confidence, no kickoff).
        await db.auto_parlay_slips.insert_one({
            "id": "slip-mr-1",
            "state": "placed",
            "placed_at": placed_iso,
            "updated_at": recent_iso,
            "legs": [{
                "match_id": "match-xyz",
                "league": "EPL",
                "country": "England",
                "market_label": "1X2 Match Result",
                "pick": "Home",
                "odds": 1.9,
                "placed_odds": 1.9,
                "outcome": "loss",
                "quantum_confidence": 72.0,
                "kickoff_utc": (now - timedelta(days=1)).isoformat(),
            }],
        })

        captured = {}

        async def fake_analyze_miss(db_arg, pick, api_key=None):
            captured["pick"] = pick
            return {
                "verdict": "away_counter_attack_dominated",
                "tags": ["xg_delta_negative", "form_down"],
            }

        import miss_analyzer
        miss_analyzer.analyze_miss = fake_analyze_miss  # type: ignore

        res = await al.tag_recent_missed_legs(db, limit=10)
        assert res["ok"] is True
        assert res["processed"] == 1
        assert res["tagged"] == 1
        assert res["fixture_not_found"] == 0

        pick = captured["pick"]
        assert pick["fixture_id"] == 7777001, (
            "fixture_id must be resolved from matches.id"
        )
        assert pick["kickoff"], "kickoff must fall back to kickoff_utc"
        assert pick["confidence"] == 72.0, (
            "confidence must fall back to quantum_confidence"
        )

        slip = await db.auto_parlay_slips.find_one(
            {"id": "slip-mr-1"}, {"_id": 0, "legs": 1},
        )
        leg = slip["legs"][0]
        assert leg["miss_reason"] == "away_counter_attack_dominated"
        assert leg["miss_reason_at"]
        assert "xg_delta_negative" in (leg.get("miss_tags") or [])

    _run(_main())


@_skip_no_mock
def test_tag_recent_missed_legs_persists_fixture_not_found():
    """When analyze_miss returns None (no fixture resolvable),
    the leg must be stamped with miss_reason='fixture_not_found'
    + timestamp so the same leg isn't retried every 30 min
    forever."""
    async def _main():
        import autopilot_learning as al
        from datetime import datetime, timezone, timedelta

        db = AsyncMongoMockClient().test_db
        now = datetime.now(timezone.utc)
        placed_iso = (now - timedelta(hours=3)).isoformat()
        recent_iso = (now - timedelta(hours=1)).isoformat()

        # NO matches doc → _resolve_fixture_id returns None.
        await db.auto_parlay_slips.insert_one({
            "id": "slip-nf-1",
            "state": "placed",
            "placed_at": placed_iso,
            "updated_at": recent_iso,
            "legs": [{
                "match_id": "match-ghost",
                "league": "UEFA Youth League",
                "country": "International",
                "market_label": "1X2 Match Result",
                "pick": "Home",
                "odds": 1.8,
                "placed_odds": 1.8,
                "outcome": "loss",
                "quantum_confidence": 68.0,
                "kickoff_utc": (now - timedelta(days=2)).isoformat(),
            }],
        })

        async def fake_analyze_miss(db_arg, pick, api_key=None):
            return None   # mimics the real "fixture not found" path

        import miss_analyzer
        miss_analyzer.analyze_miss = fake_analyze_miss  # type: ignore

        res = await al.tag_recent_missed_legs(db, limit=10)
        assert res["ok"] is True
        assert res["fixture_not_found"] == 1
        assert res["tagged"] == 0

        slip = await db.auto_parlay_slips.find_one(
            {"id": "slip-nf-1"}, {"_id": 0, "legs": 1},
        )
        leg = slip["legs"][0]
        assert leg["miss_reason"] == "fixture_not_found"
        assert leg["miss_reason_at"]

        # Second pass must be a no-op (idempotent — the leg now has
        # a miss_reason and won't be retried).
        res2 = await al.tag_recent_missed_legs(db, limit=10)
        assert res2["processed"] == 0
        assert res2["tagged"] == 0

    _run(_main())


@_skip_no_mock
def test_tag_recent_missed_legs_skips_unplaced_and_failed_legs():
    """Legs on unplaced slips and legs carrying failure_reason
    must never reach analyze_miss."""
    async def _main():
        import autopilot_learning as al
        from datetime import datetime, timezone, timedelta

        db = AsyncMongoMockClient().test_db
        now = datetime.now(timezone.utc)
        recent_iso = (now - timedelta(hours=1)).isoformat()
        placed_iso = (now - timedelta(hours=3)).isoformat()

        await db.matches.insert_one({
            "id": "m-x", "fixture_id": 9000001, "status": "FT",
            "goals_home": 0, "goals_away": 1,
        })

        # (1) Draft slip - never placed.
        await db.auto_parlay_slips.insert_one({
            "id": "slip-draft", "state": "draft",
            "placed_at": None, "updated_at": recent_iso,
            "legs": [{
                "match_id": "m-x", "outcome": "loss",
                "league": "EPL", "market_label": "1X2 Match Result",
                "pick": "Home", "odds": 1.9, "placed_odds": 1.9,
                "quantum_confidence": 70.0,
                "kickoff_utc": (now - timedelta(days=1)).isoformat(),
            }],
        })

        # (2) Placed slip — one lost leg with failure_reason, one
        # clean lost leg.  Only the clean one must be analysed.
        await db.auto_parlay_slips.insert_one({
            "id": "slip-mixed", "state": "placed",
            "placed_at": placed_iso, "updated_at": recent_iso,
            "legs": [
                {"match_id": "m-x", "outcome": "loss",
                 "league": "EPL", "country": "England",
                 "market_label": "1X2 Match Result",
                 "pick": "Home", "odds": 1.9, "placed_odds": 1.9,
                 "quantum_confidence": 70.0,
                 "kickoff_utc": (now - timedelta(days=1)).isoformat()},
                {"match_id": "m-x", "outcome": "loss",
                 "league": "UEFA Youth League",
                 "country": "International",
                 "market_label": "1X2 Match Result",
                 "pick": "Home", "odds": 1.5, "placed_odds": 1.5,
                 "quantum_confidence": 68.0,
                 "failure_reason": "league_url_dead",
                 "kickoff_utc": (now - timedelta(days=1)).isoformat()},
            ],
        })

        calls = {"n": 0}

        async def fake_analyze_miss(db_arg, pick, api_key=None):
            calls["n"] += 1
            return {"verdict": "tactical_mismatch", "tags": ["form"]}

        import miss_analyzer
        miss_analyzer.analyze_miss = fake_analyze_miss  # type: ignore

        res = await al.tag_recent_missed_legs(db, limit=10)
        assert res["ok"] is True
        assert calls["n"] == 1, "only the clean lost leg should be analysed"
        assert res["tagged"] == 1
        assert res["processed"] == 1

        draft = await db.auto_parlay_slips.find_one(
            {"id": "slip-draft"}, {"_id": 0, "legs": 1},
        )
        assert draft["legs"][0].get("miss_reason") is None

        mixed = await db.auto_parlay_slips.find_one(
            {"id": "slip-mixed"}, {"_id": 0, "legs": 1},
        )
        assert mixed["legs"][0]["miss_reason"] == "tactical_mismatch"
        # Failure-reason leg must not have gained a miss_reason.
        assert mixed["legs"][1].get("miss_reason") is None

    _run(_main())


@_skip_no_mock
def test_tag_recent_missed_legs_respects_timeout():
    """A slow analyze_miss call must be cancelled by the 60s
    timeout; the leg is then stamped fixture_not_found so it
    isn't retried on every cycle."""
    async def _main():
        import autopilot_learning as al
        from datetime import datetime, timezone, timedelta

        # Temporarily shrink the timeout so the test is fast.
        original_timeout = al._ANALYZE_MISS_TIMEOUT_S
        al._ANALYZE_MISS_TIMEOUT_S = 0.05

        db = AsyncMongoMockClient().test_db
        now = datetime.now(timezone.utc)
        placed_iso = (now - timedelta(hours=3)).isoformat()
        await db.matches.insert_one({
            "id": "m-slow", "fixture_id": 8888001, "status": "FT",
            "goals_home": 0, "goals_away": 1,
        })
        await db.auto_parlay_slips.insert_one({
            "id": "slip-slow", "state": "placed",
            "placed_at": placed_iso, "updated_at": placed_iso,
            "legs": [{
                "match_id": "m-slow", "outcome": "loss",
                "league": "EPL", "country": "England",
                "market_label": "1X2 Match Result",
                "pick": "Home", "odds": 1.9, "placed_odds": 1.9,
                "quantum_confidence": 70.0,
                "kickoff_utc": (now - timedelta(days=1)).isoformat(),
            }],
        })

        async def slow_analyze(db_arg, pick, api_key=None):
            await asyncio.sleep(10)   # intentionally longer than timeout

        import miss_analyzer
        miss_analyzer.analyze_miss = slow_analyze  # type: ignore

        try:
            res = await al.tag_recent_missed_legs(db, limit=10)
            assert res["timeouts"] == 1
            assert res["tagged"] == 0
            assert res["fixture_not_found"] == 1   # stamped permanent
            slip = await db.auto_parlay_slips.find_one(
                {"id": "slip-slow"}, {"_id": 0, "legs": 1},
            )
            assert slip["legs"][0]["miss_reason"] == "fixture_not_found"
            assert "analyzer_timeout" in (
                slip["legs"][0].get("miss_analyzer_error") or ""
            )
        finally:
            al._ANALYZE_MISS_TIMEOUT_S = original_timeout

    _run(_main())


@_skip_no_mock
def test_overview_exposes_sample_progress():
    """The overview endpoint must surface progress toward the
    AUTO_EXCLUDE_MIN_LEGS threshold so the UI can render
    'largest pair: 14/20 legs' instead of just 'no data'."""
    async def _main():
        import autopilot_learning as al

        db = AsyncMongoMockClient().test_db
        # Seed one league_market row below the auto-exclude floor
        # but with a real sample.
        await db.autopilot_learning_stats.insert_one({
            "dimension": "league_market", "window_days": 30,
            "key": ["EPL", "England", "1X2 Match Result"],
            "legs": 14, "hits": 7, "hit_rate": 0.5,
            "wilson_lower": 0.30, "roi": -0.02,
        })
        await al.set_enabled(db, True)

        ov = await al.get_overview(db)
        prog = ov.get("progress") or {}
        assert prog["target_legs"] == al.AUTO_EXCLUDE_MIN_LEGS
        assert prog["largest_pair"]["legs"] == 14

    _run(_main())
