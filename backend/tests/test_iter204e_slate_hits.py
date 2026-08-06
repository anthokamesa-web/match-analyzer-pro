"""Iter 204e — AH + Goal Timing slate hit tracking, accuracy roll-ups,
and self-calibration."""
import os
from datetime import datetime, timezone

import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"
TEST_EMAIL = "testuser1@ndakubet.com"
TEST_PASSWORD = "strongpass123"


def _login_token() -> str:
    r = requests.post(
        f"{API}/auth/login",
        json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


# ── Accuracy endpoints ─────────────────────────────────────────────────

class TestAccuracyEndpoints:
    def test_ah_accuracy_shape(self):
        r = requests.get(f"{API}/asian-handicap/accuracy", timeout=30)
        assert r.status_code == 200
        d = r.json()
        for k in ("total_settled", "hit", "miss", "void", "hit_rate_pct",
                  "by_tier", "by_league", "recent"):
            assert k in d, f"missing key {k}"
        assert isinstance(d["by_tier"], dict)
        assert isinstance(d["by_league"], dict)
        assert isinstance(d["recent"], list)

    def test_gt_accuracy_shape(self):
        r = requests.get(f"{API}/goal-timing/accuracy", timeout=30)
        assert r.status_code == 200
        d = r.json()
        for k in ("total_settled", "hit", "miss", "void", "hit_rate_pct",
                  "by_tier", "by_league", "recent"):
            assert k in d

    def test_ah_accuracy_rolling_window(self):
        r = requests.get(f"{API}/asian-handicap/accuracy?days=30", timeout=30)
        assert r.status_code == 200
        # Rolling window is a subset of lifetime.
        d_all = requests.get(f"{API}/asian-handicap/accuracy", timeout=30).json()
        assert r.json()["total_settled"] <= d_all["total_settled"]


# ── Manual settle trigger ──────────────────────────────────────────────

class TestSettleTrigger:
    @pytest.fixture(scope="class")
    def token(self):
        return _login_token()

    def test_ah_settle_today(self, token):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = requests.post(
            f"{API}/asian-handicap/admin/settle?date={today}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        assert r.status_code == 200, r.text
        out = r.json()["results"][today]
        # Either updated with a summary, or no slate (acceptable when
        # the day's slate hasn't been compiled yet in the test env).
        if out.get("updated"):
            s = out["summary"]
            for k in ("hit", "miss", "void", "pending", "graded", "hit_rate"):
                assert k in s

    def test_gt_settle_today(self, token):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        r = requests.post(
            f"{API}/goal-timing/admin/settle?date={today}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        assert r.status_code == 200

    def test_ah_settle_requires_auth(self):
        r = requests.post(f"{API}/asian-handicap/admin/settle", timeout=10)
        assert r.status_code in (401, 403)

    def test_gt_settle_requires_auth(self):
        r = requests.post(f"{API}/goal-timing/admin/settle", timeout=10)
        assert r.status_code in (401, 403)


# ── Recalibration ──────────────────────────────────────────────────────

class TestRecalibration:
    @pytest.fixture(scope="class")
    def token(self):
        return _login_token()

    def test_recalibrate_runs(self, token):
        r = requests.post(
            f"{API}/asian-handicap/admin/recalibrate?days=90",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["ok"] is True
        assert isinstance(d["ah_changes"], list)
        assert isinstance(d["gt_changes"], list)


# ── Slate outcome propagation ──────────────────────────────────────────

class TestSlateOutcomes:
    def test_today_slate_includes_outcomes_when_settled(self):
        """After settle, today's AH slate should show an outcome on every
        pick (hit | miss | half_won | half_lost | push | pending)."""
        token = _login_token()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Trigger settle first.
        requests.post(
            f"{API}/asian-handicap/admin/settle?date={today}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        r = requests.get(f"{API}/asian-handicap/day/{today}", timeout=60)
        assert r.status_code == 200
        d = r.json()
        if d.get("n_picks", 0) > 0:
            outcomes = [p.get("outcome") for p in d["picks"]]
            valid = {"hit", "miss", "half_won", "half_lost", "push",
                     "pending", "void"}
            assert all(o in valid for o in outcomes), outcomes
            # Summary block present after settle.
            assert "settlement_summary" in d
            s = d["settlement_summary"]
            for k in ("hit", "miss", "void", "pending", "graded"):
                assert k in s


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
