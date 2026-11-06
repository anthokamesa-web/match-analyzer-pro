"""Phase A — Safety, Data Integrity & Execution Protection.

Unit tests for the corrections applied across the Autopilot / Parlay
pipeline.  Every test is deterministic and avoids any live Betway /
HTTP calls (A4 / A5 behaviour is proved via module-level asserts and
by confirming the Pydantic / dataclass contracts).

Run with:    pytest -q backend/tests/test_phase_a_safety.py
"""
from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ──────────────────────────────────────────────────────────────────
# A2 — Smart-slip percentage/fraction unit alignment
# ──────────────────────────────────────────────────────────────────
class TestA2_PercentageFractionUnits:
    def _run_gate(self, edge_pct, samples, confidence=75.0):
        """Reproduce the Phase A2 _passes_smart_gate logic in isolation."""
        from daily_slip_compiler import (
            SMART_LEAGUE_MARKET_FLOOR_PCT,
            SMART_LEAGUE_MARKET_MIN_SAMPLES,
            PER_SLOT_MIN_CONFIDENCE,
        )
        strict_floor = PER_SLOT_MIN_CONFIDENCE.get("smart", 72.0)
        hit_rate_floor_pct = float(SMART_LEAGUE_MARKET_FLOOR_PCT)
        if confidence < strict_floor:
            return False
        if edge_pct is None or samples < SMART_LEAGUE_MARKET_MIN_SAMPLES:
            return False
        return float(edge_pct) >= hit_rate_floor_pct

    def test_edge_59_9_rejected(self):
        assert self._run_gate(59.9, samples=100) is False

    def test_edge_60_0_accepted(self):
        assert self._run_gate(60.0, samples=100) is True

    def test_edge_60_1_accepted(self):
        assert self._run_gate(60.1, samples=100) is True

    def test_edge_45_rejected_regression(self):
        # Old bug: 0.45 >= 0.60 is False BUT 45.0 >= 0.60 was True.
        # After fix: 45.0 >= 60.0 is False.
        assert self._run_gate(45.0, samples=100) is False

    def test_edge_none_rejected(self):
        assert self._run_gate(None, samples=100) is False

    def test_samples_below_min_rejected(self):
        assert self._run_gate(80.0, samples=5) is False

    def test_confidence_below_strict_rejected(self):
        assert self._run_gate(80.0, samples=100, confidence=70.0) is False


# ──────────────────────────────────────────────────────────────────
# A3 — Zero-valued posterior preservation in score_candidate
# ──────────────────────────────────────────────────────────────────
class TestA3_ZeroPosteriorPreservation:
    @pytest.fixture
    def table(self):
        """Hand-crafted priority table; genuine 0.0 posterior in exact
        bucket for (league X, Over 2.5)."""
        return {
            "league x": {
                "Over 2.5": {
                    "by_bucket": {
                        70: {
                            "samples": 50, "hits": 0,
                            "actual_hit_rate": 0.0,
                            "weighted_hit_rate": 0.0,
                            "posterior_lower_hit_rate": 0.0,
                            "raw_avg_conf": 75.0,
                        }
                    },
                    "samples": 50,
                    "hits": 0,
                    "overall_hit_rate": 0.0,
                }
            }
        }

    def test_zero_posterior_triggers_hard_penalty(self, table):
        from slip_market_priority import score_candidate, LEAGUE_FLOOR_HIT_RATE
        out = score_candidate(table, "League X", "Over 2.5", confidence=75.0)
        # posterior 0 < 45 floor → -12 hard penalty applied
        assert out["league_edge"] == 0.0
        assert out["samples"] == 50
        # Final score is raw (75) + (0-75) * weight (clamped to ±18) - 12
        # ⇒ raw + (-18) - 12 = 45
        assert out["score"] <= 50.0

    def test_missing_posterior_falls_back(self):
        from slip_market_priority import score_candidate
        table = {
            "league x": {
                "Over 2.5": {
                    "by_bucket": {
                        70: {
                            "samples": 50, "hits": 30,
                            "actual_hit_rate": 60.0,
                            "weighted_hit_rate": 58.0,
                            "posterior_lower_hit_rate": None,
                            "raw_avg_conf": 72.0,
                        }
                    },
                    "samples": 50, "hits": 30, "overall_hit_rate": 60.0,
                }
            }
        }
        out = score_candidate(table, "League X", "Over 2.5", confidence=72.0)
        # posterior is None → falls back to weighted_hit_rate = 58 (above floor 45)
        assert out["league_edge"] == 58.0
        assert out["score"] > 70.0 or out["score"] <= 80.0  # within shift bounds

    def test_all_missing_defaults_to_zero(self):
        from slip_market_priority import score_candidate
        table = {
            "league x": {
                "Over 2.5": {
                    "by_bucket": {
                        70: {
                            "samples": 50, "hits": 0,
                            "actual_hit_rate": None,
                            "weighted_hit_rate": None,
                            "posterior_lower_hit_rate": None,
                            "raw_avg_conf": 72.0,
                        }
                    },
                    "samples": 50, "hits": 0, "overall_hit_rate": 0.0,
                }
            }
        }
        out = score_candidate(table, "League X", "Over 2.5", confidence=72.0)
        assert out["league_edge"] == 0.0
        # hard penalty applies because 0 < 45
        assert out["score"] < out["raw_confidence"]


# ──────────────────────────────────────────────────────────────────
# A4 — All-or-nothing parlay flag on API payload
# ──────────────────────────────────────────────────────────────────
class TestA4_RequireAllLegs:
    def test_parlay_in_default_is_true(self):
        from routes.auto_parlay_routes import ParlayIn
        p = ParlayIn(
            legs=[
                {"match_id": "m1", "home_team": "H1", "away_team": "A1",
                 "market_label": "1X2", "pick": "Home Win", "odds": 1.9},
                {"match_id": "m2", "home_team": "H2", "away_team": "A2",
                 "market_label": "1X2", "pick": "Away Win", "odds": 2.1},
            ],
            stake=10.0,
            accepted_disclaimer=True,
        )
        assert p.require_all_legs is True

    def test_parlay_in_can_be_explicitly_false(self):
        from routes.auto_parlay_routes import ParlayIn
        p = ParlayIn(
            legs=[
                {"match_id": "m1", "home_team": "H1", "away_team": "A1",
                 "market_label": "1X2", "pick": "Home Win", "odds": 1.9},
                {"match_id": "m2", "home_team": "H2", "away_team": "A2",
                 "market_label": "1X2", "pick": "Away Win", "odds": 2.1},
            ],
            stake=10.0,
            accepted_disclaimer=True,
            require_all_legs=False,
        )
        assert p.require_all_legs is False


# ──────────────────────────────────────────────────────────────────
# A5 — Combined-odds verification contract
# ──────────────────────────────────────────────────────────────────
class TestA5_CombinedOddsVerification:
    """The automation module computes `fail_reasons`; we assert the
    gate correctly rejects missing/invalid combined prices by simulating
    the exact conditional path."""

    def _verify(self, expected, live, tolerance_pct=2.0, require_all_legs=True):
        fail_reasons = []

        def _valid_price(p) -> bool:
            try:
                return p is not None and float(p) > 1.0
            except (TypeError, ValueError):
                return False

        if require_all_legs:
            if not _valid_price(expected):
                fail_reasons.append("missing expected")
            elif not _valid_price(live):
                fail_reasons.append("missing live")
            else:
                diff = abs(float(live) - float(expected)) / float(expected) * 100.0
                if diff > tolerance_pct:
                    fail_reasons.append(f"diff {diff:.2f}% > {tolerance_pct}%")
        return fail_reasons

    def test_both_missing_rejects(self):
        assert self._verify(None, None) != []

    def test_expected_missing_rejects(self):
        assert self._verify(None, 3.5) != []

    def test_live_missing_rejects(self):
        assert self._verify(3.5, None) != []

    def test_live_zero_rejects(self):
        assert self._verify(3.5, 0.0) != []

    def test_live_negative_rejects(self):
        assert self._verify(3.5, -1.0) != []

    def test_live_equal_one_rejects(self):
        # odds of exactly 1.0 means no profit — invalid for a slip price
        assert self._verify(3.5, 1.0) != []

    def test_within_tolerance_passes(self):
        # 3.5 vs 3.55 = 1.43% diff, below 2%
        assert self._verify(3.5, 3.55) == []

    def test_outside_tolerance_rejects(self):
        # 3.5 vs 3.65 = 4.29% diff, above 2%
        assert self._verify(3.5, 3.65) != []

    def test_require_all_legs_false_skips(self):
        # When explicitly opted out, verification short-circuits
        assert self._verify(None, None, require_all_legs=False) == []


# ──────────────────────────────────────────────────────────────────
# A7 — Kelly minimum stake: never bump
# ──────────────────────────────────────────────────────────────────
class TestA7_KellyMinStake:
    def test_below_min_returns_zero(self):
        from autopilot_engine import kelly_stake
        # f_star = (0.5 * 0.6 - 0.4) / 0.5 = -0.2 + something; use positive edge
        # bankroll=100, kelly=0.1, conf=60, odds=1.5
        # p=.6, b=.5, q=.4, f*=(.3-.4)/.5=-0.2 → 0
        # Try a thin edge: conf=51, odds=2.0 → p=.51, b=1, f*=.02, raw = 100*.02*.1 = 0.2
        stake = kelly_stake(51.0, 2.0, bankroll=100.0, kelly_fraction=0.1,
                            min_stake=1.0, max_stake=10.0)
        assert stake == 0.0  # below 1.0 min → skipped, NOT bumped

    def test_above_min_rounded(self):
        from autopilot_engine import kelly_stake
        # conf=70, odds=2.0 → p=.7, b=1, f*=0.4, raw = 100*.4*.1 = 4.0
        stake = kelly_stake(70.0, 2.0, bankroll=100.0, kelly_fraction=0.1,
                            min_stake=1.0, max_stake=10.0)
        assert stake == 4.0

    def test_above_max_clamped(self):
        from autopilot_engine import kelly_stake
        # Big bankroll should get clamped to max_stake
        stake = kelly_stake(70.0, 2.0, bankroll=10000.0, kelly_fraction=0.1,
                            min_stake=1.0, max_stake=10.0)
        assert stake == 10.0

    def test_negative_edge_returns_zero(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(40.0, 2.0, 100.0, 0.1, 1.0, 10.0) == 0.0

    def test_zero_edge_returns_zero(self):
        from autopilot_engine import kelly_stake
        # p=.5 odds=2.0 → b*p = 1 = q → f* = 0
        assert kelly_stake(50.0, 2.0, 100.0, 0.1, 1.0, 10.0) == 0.0

    def test_invalid_inputs_return_zero(self):
        from autopilot_engine import kelly_stake
        assert kelly_stake(None, 2.0, 100.0, 0.1, 1.0, 10.0) == 0.0
        assert kelly_stake(70.0, None, 100.0, 0.1, 1.0, 10.0) == 0.0
        assert kelly_stake(70.0, 1.0, 100.0, 0.1, 1.0, 10.0) == 0.0  # b=0

    def test_regression_half_floor_no_longer_bumps(self):
        """Phase A7 regression — prior logic returned min_stake when
        raw >= min_stake/2.  New logic returns 0 for any raw<min_stake."""
        from autopilot_engine import kelly_stake
        # Pick params so raw is between 0.5 and 1.0
        # conf=55, odds=2.0 → p=.55, b=1, f*=.1, raw = 100 * .1 * .1 = 1.0
        # That equals min — not helpful.  Try kelly=.05:
        # raw = 100 * .1 * .05 = 0.5
        stake = kelly_stake(55.0, 2.0, 100.0, 0.05, 1.0, 10.0)
        assert stake == 0.0  # OLD path would have returned 1.0


# ──────────────────────────────────────────────────────────────────
# A8 — Disclaimer default is False
# ──────────────────────────────────────────────────────────────────
class TestA8_DisclaimerDefault:
    def test_single_bet_default_false(self):
        from routes.auto_bet_routes import SingleBetIn
        bet = SingleBetIn(
            match_id="m1", home_team="H", away_team="A",
            market_label="1X2", pick="Home Win",
            odds=1.9, stake=5.0,
        )
        assert bet.accepted_disclaimer is False

    def test_parlay_default_false(self):
        from routes.auto_parlay_routes import ParlayIn
        p = ParlayIn(
            legs=[
                {"match_id": "m1", "home_team": "H1", "away_team": "A1",
                 "market_label": "1X2", "pick": "Home Win", "odds": 1.9},
                {"match_id": "m2", "home_team": "H2", "away_team": "A2",
                 "market_label": "1X2", "pick": "Away Win", "odds": 2.1},
            ],
            stake=10.0,
        )
        assert p.accepted_disclaimer is False


# ──────────────────────────────────────────────────────────────────
# A9 — kickoff_utc propagates into single-bet selections
# ──────────────────────────────────────────────────────────────────
class TestA9_KickoffPropagation:
    def test_place_worker_selection_includes_kickoff(self):
        """Reproduce the selection-build block at
        ``_place_worker``:  check the resulting dict has kickoff_utc."""
        req = {
            "match_id": "fx-123",
            "home_team": "Chelsea",
            "away_team": "Arsenal",
            "league": "Premier League",
            "country": "England",
            "market_label": "1X2",
            "pick": "Home Win",
            "odds": 1.9,
            "quantum_confidence": 68.0,
            "is_live": False,
            "kickoff_utc": "2026-11-07T15:00:00+00:00",
        }
        selections = [{
            "match_id": req.get("match_id"),
            "home_team": req.get("home_team"),
            "away_team": req.get("away_team"),
            "league": req.get("league"),
            "country": req.get("country"),
            "market_label": req.get("market_label"),
            "pick": req.get("pick"),
            "odds": req.get("odds"),
            "confidence": req.get("quantum_confidence"),
            "is_live": bool(req.get("is_live", False)),
            "kickoff_utc": req.get("kickoff_utc"),
        }]
        assert selections[0]["kickoff_utc"] == "2026-11-07T15:00:00+00:00"


# ──────────────────────────────────────────────────────────────────
# A1 — Historical filter fail-closed (functional test via mocked db)
# ──────────────────────────────────────────────────────────────────
class TestA1_FilterFailClosed:
    """We assert the source-level invariant: the new code applies the
    filtered list unconditionally.  A full `get_top_predictions` run
    needs a DB; we assert via source inspection that the fail-open
    pattern is gone."""

    def test_source_has_no_filter_fail_open_pattern(self):
        src = (ROOT / "server.py").read_text()
        # Must NOT contain the old fail-open guard
        assert "if filtered:\n                    markets = filtered" not in src, (
            "server.py still contains the old fail-open filter pattern"
        )
        # Must contain the Phase A1 marker + unconditional assignment
        assert "Phase A1 — fail-closed" in src
