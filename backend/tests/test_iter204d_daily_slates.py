"""Iter 204d — Daily 25 + Week strip endpoints for AH and Goal Timing."""
import os
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"


def _today_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _tomorrow_utc():
    return (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")


# === AH health and slate shape ===

class TestAHHealth:
    def test_health(self):
        r = requests.get(f"{API}/asian-handicap/health", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert d.get("ok") is True
        assert d.get("engine_version") == "ah-value-v1.0.0"
        assert isinstance(d.get("supported_lines"), list) and len(d["supported_lines"]) > 0


class TestAHDailySlate:
    def test_daily_no_param(self):
        r = requests.get(f"{API}/asian-handicap/daily", timeout=120)
        assert r.status_code == 200
        d = r.json()
        for k in ("date", "n_picks", "picks", "summary", "compiled_at", "engine_version"):
            assert k in d, f"missing key {k}"
        assert d["engine_version"] == "ah-value-v1.0.0"
        if d["n_picks"] > 0:
            p = d["picks"][0]
            for k in (
                "fixture_id", "kickoff", "league", "home_team", "away_team",
                "lambda_home", "lambda_away", "expected_goal_difference",
                "most_likely_margin", "fair_handicap_line", "headline_pick",
                "confidence_pct", "risk_tier", "score",
            ):
                assert k in p, f"missing pick key {k}"
            assert "name" in p["league"]
            assert "name" in p["home_team"]
            assert "name" in p["away_team"]
            assert "line" in p["headline_pick"] and "side" in p["headline_pick"]

    def test_day_today(self):
        r = requests.get(f"{API}/asian-handicap/day/{_today_utc()}", timeout=120)
        assert r.status_code == 200
        d = r.json()
        assert d["date"] == _today_utc()
        assert "n_picks" in d

    def test_day_tomorrow(self):
        r = requests.get(f"{API}/asian-handicap/day/{_tomorrow_utc()}", timeout=120)
        assert r.status_code == 200
        d = r.json()
        assert d["date"] == _tomorrow_utc()

    def test_week(self):
        r = requests.get(f"{API}/asian-handicap/week?days=7", timeout=60)
        assert r.status_code == 200
        d = r.json()
        assert "days" in d
        assert len(d["days"]) == 7
        for entry in d["days"]:
            assert "date" in entry and "n_picks" in entry
        # First day should be today
        assert d["days"][0]["date"] == _today_utc()

    def test_idempotency(self):
        r1 = requests.get(f"{API}/asian-handicap/daily", timeout=120)
        r2 = requests.get(f"{API}/asian-handicap/daily", timeout=120)
        assert r1.status_code == 200 and r2.status_code == 200
        d1, d2 = r1.json(), r2.json()
        assert d1["n_picks"] == d2["n_picks"]
        assert d1["compiled_at"] == d2["compiled_at"], (
            f"Compiled_at differs: {d1['compiled_at']} vs {d2['compiled_at']} — slate not cached"
        )


# === Goal Timing ===

class TestGTHealth:
    def test_health(self):
        r = requests.get(f"{API}/goal-timing/health", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert d.get("ok") is True
        assert d.get("engine_version") == "goal-timing-v1.0.0"
        assert isinstance(d.get("supported_styles"), list) and len(d["supported_styles"]) > 0


class TestGTDailySlate:
    def test_daily(self):
        r = requests.get(f"{API}/goal-timing/daily", timeout=120)
        assert r.status_code == 200
        d = r.json()
        for k in ("date", "n_picks", "picks", "summary", "compiled_at", "engine_version"):
            assert k in d
        assert d["engine_version"] == "goal-timing-v1.0.0"
        if d["n_picks"] > 0:
            p = d["picks"][0]
            for k in (
                "fixture_id", "kickoff", "league", "home_team", "away_team",
                "lambda_home", "lambda_away",
                "first_half_expected_goals", "second_half_expected_goals",
                "most_dangerous_quarter", "highest_scoring_half",
                "headline_pick", "confidence_pct", "risk_tier", "score",
            ):
                assert k in p, f"missing pick key {k}"
            assert "market" in p["headline_pick"] and "selection" in p["headline_pick"]

    def test_day_today(self):
        r = requests.get(f"{API}/goal-timing/day/{_today_utc()}", timeout=120)
        assert r.status_code == 200
        assert r.json()["date"] == _today_utc()

    def test_day_tomorrow(self):
        r = requests.get(f"{API}/goal-timing/day/{_tomorrow_utc()}", timeout=120)
        assert r.status_code == 200

    def test_week(self):
        r = requests.get(f"{API}/goal-timing/week?days=7", timeout=60)
        assert r.status_code == 200
        d = r.json()
        assert len(d["days"]) == 7
        assert d["days"][0]["date"] == _today_utc()

    def test_idempotency(self):
        r1 = requests.get(f"{API}/goal-timing/daily", timeout=120)
        r2 = requests.get(f"{API}/goal-timing/daily", timeout=120)
        assert r1.status_code == 200 and r2.status_code == 200
        d1, d2 = r1.json(), r2.json()
        assert d1["n_picks"] == d2["n_picks"]
        assert d1["compiled_at"] == d2["compiled_at"], (
            f"Compiled_at differs: {d1['compiled_at']} vs {d2['compiled_at']}"
        )


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
