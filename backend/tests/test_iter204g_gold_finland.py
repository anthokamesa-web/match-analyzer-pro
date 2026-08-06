"""Iter 204g — Gold Finland live exact-score engine tests."""
import os

import pytest
import requests

from gold_finland_engine import (
    GOLD_CONFIDENCE_FLOOR,
    _lambda_remaining,
    _poisson_pmf,
    _early_decay,
    annotate_gold_finland,
    is_finland_fixture,
    predict_exact_score,
)

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


# ── Pure-math unit tests ────────────────────────────────────────────────

class TestPoissonAndDecay:
    def test_poisson_zero_lambda(self):
        assert _poisson_pmf(0, 0.0) == 1.0
        assert _poisson_pmf(1, 0.0) == 0.0

    def test_poisson_basic(self):
        # P(X=0 | λ=1) = e^-1 ≈ 0.368
        assert _poisson_pmf(0, 1.0) == pytest.approx(0.367879, rel=1e-4)

    def test_time_decay_curve(self):
        assert _early_decay(45) == 1.0
        assert _early_decay(60) == 1.0
        assert _early_decay(75) == pytest.approx(0.86, abs=0.01)
        assert _early_decay(90) == pytest.approx(0.72, abs=0.01)
        assert _early_decay(95) == 0.72

    def test_lambda_uses_xg_recent_when_present(self):
        stats = {"xg_recent": 0.30}
        # EARLY phase at minute 75 (boundary, still EARLY in _lambda)
        # → 15 min remaining → λ ≈ 0.30 / 15 × 15 × decay(0.86) ≈ 0.258
        lam = _lambda_remaining(stats, minute=75, intensity=1.0, late_phase=False)
        assert lam == pytest.approx(0.258, abs=0.02)

    def test_lambda_falls_back_to_proxy(self):
        stats = {"dangerous_attacks": 30, "shots_on_target": 4, "big_chances": 1}
        lam = _lambda_remaining(stats, minute=75, intensity=1.0, late_phase=False)
        assert lam > 0


# ── predict_exact_score behaviour ───────────────────────────────────────

class TestExactScore:
    def _snap(self, minute=80, sh=1, sa=0, xg_recent_h=0.10, xg_recent_a=0.05):
        return {
            "minute": minute,
            "score_home": sh, "score_away": sa,
            "home": {"xg_recent": xg_recent_h,
                     "dangerous_attacks": 30, "shots_on_target": 2},
            "away": {"xg_recent": xg_recent_a,
                     "dangerous_attacks": 18, "shots_on_target": 1},
        }

    def test_returns_none_pre_minute_15(self):
        assert predict_exact_score(self._snap(minute=10)) is None

    def test_returns_none_after_95(self):
        assert predict_exact_score(self._snap(minute=96)) is None

    def test_late_low_lambda_gold(self):
        """Minute 88, 1-0, very low recent xG → 1-0 should be GOLD."""
        snap = self._snap(minute=88, sh=1, sa=0,
                          xg_recent_h=0.04, xg_recent_a=0.02)
        pred = predict_exact_score(snap)
        assert pred is not None
        # Top exact score must be 1-0 with high confidence.
        top = pred["exact_scores"][0]
        assert top["score"] == "1-0"
        assert pred["is_gold"] is True
        assert pred["confidence_pct"] >= GOLD_CONFIDENCE_FLOOR
        assert pred["tier"] in ("A+ GOLD", "A GOLD", "B GOLD")
        # Sum of all returned exact-score probs ≤ 1.0 (top_n=3, allow
        # rounding wiggle from per-entry pct rounding).
        assert sum(s["probability_pct"] for s in pred["exact_scores"]) <= 100.5

    def test_open_match_not_gold(self):
        """Earlier match, even at 1-1 with high recent xG → not gold."""
        snap = self._snap(minute=55, sh=1, sa=1,
                          xg_recent_h=0.40, xg_recent_a=0.30)
        pred = predict_exact_score(snap)
        assert pred is not None
        assert pred["confidence_pct"] < GOLD_CONFIDENCE_FLOOR
        assert pred["is_gold"] is False

    def test_buckets_sum_to_100(self):
        pred = predict_exact_score(self._snap(minute=78))
        assert pred is not None
        fb = pred["final_bucket"]
        total = fb["no_more_goals_pct"] + fb["exactly_one_more_pct"] + fb["two_plus_more_pct"]
        assert total == pytest.approx(100.0, abs=0.5)

    def test_next_goal_owner_routing(self):
        # Home heavily favoured.
        s = self._snap(minute=75, xg_recent_h=0.50, xg_recent_a=0.05)
        p = predict_exact_score(s)
        assert p["next_goal_owner"] == "home"
        # Away heavily favoured.
        s = self._snap(minute=75, xg_recent_h=0.05, xg_recent_a=0.50)
        p = predict_exact_score(s)
        assert p["next_goal_owner"] == "away"


# ── Finland classifier ──────────────────────────────────────────────────

class TestFinlandClassifier:
    def test_classifies_by_country(self):
        assert is_finland_fixture({"league": {"country": "Finland", "name": "Veikkausliiga"}})
        assert is_finland_fixture({"league": {"country": "finland", "name": "x"}})

    def test_classifies_by_league_name_fallback(self):
        # Country mis-tagged but name still says Finnish league
        assert is_finland_fixture({"league": {"country": "World", "name": "Veikkausliiga"}})
        assert is_finland_fixture({"league": {"country": "", "name": "Ykkönen"}})

    def test_classifies_lower_tier_and_youth_leagues(self):
        # Lower senior tiers
        for league in ("Kolmonen", "Nelonen", "Vitonen", "Ykkösliiga"):
            assert is_finland_fixture({"league": {"country": "", "name": league}}), league
        # Women's pyramid
        for league in ("Kansallinen Liiga", "Naisten Ykkönen"):
            assert is_finland_fixture({"league": {"country": "", "name": league}}), league
        # Youth (Finnish FA SM-sarja branding + API-Sports naming)
        for league in ("U17 SM-sarja", "U19 SM-sarja", "Finland U20"):
            assert is_finland_fixture({"league": {"country": "", "name": league}}), league

    def test_rejects_non_finland(self):
        assert not is_finland_fixture({"league": {"country": "England", "name": "Premier League"}})
        assert not is_finland_fixture({"league": {"country": "Spain", "name": "La Liga"}})

    def test_no_league_block_safe(self):
        assert not is_finland_fixture({})


# ── annotate_gold_finland combines classifier + engine ─────────────────

class TestAnnotateGoldFinland:
    def test_rejects_non_finland(self):
        row = {
            "fixture_id": 1, "minute": 80,
            "score_home": 1, "score_away": 0,
            "home": {"xg_recent": 0.03}, "away": {"xg_recent": 0.02},
            "league": {"country": "England", "name": "Championship"},
        }
        assert annotate_gold_finland(row) is None

    def test_accepts_finland_finds_gold(self):
        row = {
            "fixture_id": 42, "minute": 88,
            "status": "2H",
            "score_home": 1, "score_away": 0,
            "home_team": "HJK", "away_team": "KuPS",
            "home": {"xg_recent": 0.03}, "away": {"xg_recent": 0.02},
            "league": {"country": "Finland", "name": "Veikkausliiga"},
            "data_source": "api_sports",
        }
        out = annotate_gold_finland(row)
        assert out is not None
        assert out["fixture_id"] == 42
        assert out["is_gold"] is True
        assert out["league"]["country"] == "Finland"
        assert out["exact_scores"][0]["score"] == "1-0"


# ── Live API endpoint ──────────────────────────────────────────────────

class TestGoldFinlandEndpoint:
    def test_endpoint_shape(self):
        r = requests.get(f"{API}/live/next-goal/gold-finland", timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        for k in ("gold_count", "watch_count", "gold", "watch",
                  "min_confidence_floor", "fetched_at"):
            assert k in d, f"missing key {k}"
        assert d["min_confidence_floor"] == 70.0
        assert isinstance(d["gold"], list)

    def test_endpoint_filters_by_min_confidence(self):
        r = requests.get(
            f"{API}/live/next-goal/gold-finland?min_confidence=99.9",
            timeout=30,
        )
        assert r.status_code == 200
        # 99.9% floor — no entry should slip through.
        assert r.json()["gold_count"] == 0


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
