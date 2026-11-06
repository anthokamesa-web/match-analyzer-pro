"""Phase C — Selection Intelligence & Parlay Portfolio Optimization.

Tests the surgical Phase C corrections:
  * C1 — Candidate carries explicit expected_value_per_unit
  * C3 — ParlayVerdict exposes combined_probability_method and
          independence_warning when assumptions are violated
  * C5 — Smart-slip relaxed mode is labeled and lists relaxed filters
  * C7 — Fixture dedup fingerprint catches cross-provider duplicates
"""
from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ──────────────────────────────────────────────────────────────────
# C1 — Candidate.expected_value_per_unit
# ──────────────────────────────────────────────────────────────────
class TestC1_ExpectedValueOnCandidate:
    def test_ev_positive_for_edge(self):
        from autopilot_engine import Candidate
        # p=0.6, odds=2.0 → EV = 1·0.6 − 0.4 = 0.2
        c = Candidate(
            match_id="m", home_team="H", away_team="A", league="",
            kickoff_iso="2026-11-10T12:00:00+00:00",
            market_type="1X2", prediction="Home Win",
            canonical_market_key="1x2", canonical_side="home",
            pick_label="Home Win", confidence=60.0, risk_level="low",
            estimated_odds=2.0, stake=1.0, dedup_key="x",
            score=0.0, expected_value_per_unit=0.2,
        )
        d = c.to_dict()
        assert d["expected_value_per_unit"] == 0.2

    def test_ev_negative_for_bad_edge(self):
        from autopilot_engine import Candidate
        # p=0.4, odds=2.0 → EV = 1·0.4 − 0.6 = −0.2
        c = Candidate(
            match_id="m", home_team="H", away_team="A", league="",
            kickoff_iso="", market_type="", prediction="",
            canonical_market_key="x", canonical_side="x",
            pick_label="", confidence=40.0, risk_level="low",
            estimated_odds=2.0, stake=0.0, dedup_key="x",
            score=0.0, expected_value_per_unit=-0.2,
        )
        assert c.to_dict()["expected_value_per_unit"] == -0.2


# ──────────────────────────────────────────────────────────────────
# C3 — Independence assumption exposed
# ──────────────────────────────────────────────────────────────────
class TestC3_IndependenceAssumption:
    def _mk_leg(self, mid, home, away, league, odds=2.0, conf=60.0):
        from parlay_engine import ParlayLeg
        return ParlayLeg(
            match_id=mid, home_team=home, away_team=away, league=league,
            country=None, market_label="1X2", pick="Home Win",
            odds=odds, quantum_confidence=conf,
            event_match_confidence=None, kickoff_utc=None, is_live=False,
            note=None,
        )

    def _evaluate(self, legs, stake=10.0, allow_same=False):
        from parlay_engine import (
            evaluate_parlay, ParlayRequest, ParlayConfig,
        )
        from auto_bet_engine import AutoBetConfig
        req = ParlayRequest(legs=legs, stake=stake, note=None)
        cfg = ParlayConfig(allow_same_fixture_legs=allow_same)
        autobet_cfg = AutoBetConfig(
            min_odds=1.01, max_odds=1000.0,
            min_quantum_confidence=10.0,
            min_event_match_confidence=0.0,
        )
        return evaluate_parlay(req, cfg, autobet_cfg)

    def test_independent_legs_no_warning(self):
        legs = [
            self._mk_leg("m1", "H1", "A1", "Premier League"),
            self._mk_leg("m2", "H2", "A2", "La Liga"),
        ]
        v = self._evaluate(legs)
        assert v.combined_probability_method == "independence_assumed"
        assert v.independence_warning is None

    def test_same_fixture_warning(self):
        legs = [
            self._mk_leg("m1", "H1", "A1", "Premier League"),
            self._mk_leg("m1", "H1", "A1", "Premier League"),  # same match_id
        ]
        v = self._evaluate(legs, allow_same=True)
        assert v.independence_warning is not None
        assert "same-fixture" in v.independence_warning

    def test_same_league_warning(self):
        legs = [
            self._mk_leg("m1", "H1", "A1", "Premier League"),
            self._mk_leg("m2", "H2", "A2", "Premier League"),
        ]
        v = self._evaluate(legs)
        assert v.independence_warning is not None
        assert "Premier League" in v.independence_warning.lower() or \
               "premier league" in v.independence_warning

    def test_method_name_stable(self):
        """The method name is used downstream for log scraping — pin it."""
        legs = [
            self._mk_leg("m1", "H1", "A1", "Premier League"),
            self._mk_leg("m2", "H2", "A2", "La Liga"),
        ]
        v = self._evaluate(legs)
        assert v.combined_probability_method == "independence_assumed"


# ──────────────────────────────────────────────────────────────────
# C5 — Smart-slip relaxation telemetry
# ──────────────────────────────────────────────────────────────────
class TestC5_SmartSlipRelaxationLabeling:
    def test_source_emits_publish_mode_relaxed_filters(self):
        src = (ROOT / "daily_slip_compiler.py").read_text()
        # The slip doc must carry both keys unconditionally
        assert '"publish_mode":' in src
        assert '"relaxed_filters":' in src

    def test_relaxed_path_logs_warning(self):
        src = (ROOT / "daily_slip_compiler.py").read_text()
        # Must warn (not just info) when relaxing
        assert 'logger.warning' in src
        assert "RELAXED publish" in src

    def test_strict_is_default(self):
        src = (ROOT / "daily_slip_compiler.py").read_text()
        assert 'smart_publish_mode = "strict"' in src

    def test_relaxed_filters_lists_exact_filters(self):
        """When we relax, we must record WHICH filter name was dropped."""
        src = (ROOT / "daily_slip_compiler.py").read_text()
        assert "league_market_hit_rate_floor" in src
        assert "league_market_min_samples" in src


# ──────────────────────────────────────────────────────────────────
# C7 — Fixture deduplication across providers
# ──────────────────────────────────────────────────────────────────
class TestC7_FixtureDedup:
    def test_normalize_strips_suffixes_and_punct(self):
        from autopilot_engine import _normalize_team
        assert _normalize_team("Manchester United FC") == "manchester united"
        assert _normalize_team("Manchester Utd.") == "manchester utd"
        # Different spellings still collapse enough to be caught by eye;
        # perfect alias resolution is NOT the goal here — the goal is to
        # catch obvious cross-provider duplicates.

    def test_kickoff_bucket_rounds_to_15min(self):
        from autopilot_engine import _kickoff_bucket
        a = _kickoff_bucket("2026-11-10T15:00:00+00:00")
        b = _kickoff_bucket("2026-11-10T15:05:00+00:00")
        c = _kickoff_bucket("2026-11-10T15:14:00+00:00")
        d = _kickoff_bucket("2026-11-10T15:15:00+00:00")
        assert a == b == c, "0-14 minutes must bucket to :00"
        assert d != a, ":15 must bucket differently"

    def test_fingerprint_catches_cross_provider_dup(self):
        from autopilot_engine import _match_fingerprint, Candidate
        c1 = Candidate(
            match_id="provider-A-123",
            home_team="Manchester United FC", away_team="Arsenal FC",
            league="Premier League",
            kickoff_iso="2026-11-10T15:00:00+00:00",
            market_type="1X2", prediction="Home Win",
            canonical_market_key="1x2", canonical_side="home",
            pick_label="Home Win", confidence=60.0, risk_level="low",
            estimated_odds=2.0, stake=1.0, dedup_key="a",
            score=0.0,
        )
        c2 = Candidate(
            match_id="provider-B-999",  # different id
            home_team="Manchester United",  # no " FC " suffix
            away_team="Arsenal",             # no " FC " suffix
            league="EPL",
            kickoff_iso="2026-11-10T15:03:00+00:00",  # 3 min off → same bucket
            market_type="1X2", prediction="Home Win",
            canonical_market_key="1x2", canonical_side="home",
            pick_label="Home Win", confidence=60.0, risk_level="low",
            estimated_odds=2.0, stake=1.0, dedup_key="b",
            score=0.0,
        )
        assert _match_fingerprint(c1) == _match_fingerprint(c2), (
            "Same game emitted by two providers must have same fingerprint"
        )

    def test_fingerprint_separates_different_games(self):
        from autopilot_engine import _match_fingerprint, Candidate
        c1 = Candidate(
            match_id="x", home_team="Chelsea", away_team="Arsenal",
            league="EPL", kickoff_iso="2026-11-10T15:00:00+00:00",
            market_type="1X2", prediction="H", canonical_market_key="1x2",
            canonical_side="home", pick_label="H", confidence=60.0,
            risk_level="low", estimated_odds=2.0, stake=1.0,
            dedup_key="a", score=0.0,
        )
        c2 = Candidate(
            match_id="y", home_team="Liverpool", away_team="Everton",
            league="EPL", kickoff_iso="2026-11-10T15:00:00+00:00",
            market_type="1X2", prediction="H", canonical_market_key="1x2",
            canonical_side="home", pick_label="H", confidence=60.0,
            risk_level="low", estimated_odds=2.0, stake=1.0,
            dedup_key="b", score=0.0,
        )
        assert _match_fingerprint(c1) != _match_fingerprint(c2)
