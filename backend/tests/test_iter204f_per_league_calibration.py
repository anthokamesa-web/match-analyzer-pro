"""Iter 204f — Per-league calibration tier tuning + read-time outcome
overlay.

Tests:
1. The recalibrate response now exposes per-league change blocks.
2. The thresholds endpoint shape includes ``ah_by_league`` and
   ``gt_by_league`` mapping (empty if no league has enough volume yet,
   but always present).
3. Outcomes persist across recompiles — calling the slate endpoint
   twice (with a recompile in between) returns the same outcomes from
   the lifetime ledger.
4. The cap helper clamps per-league thresholds inside ±0.30 (AH) /
   ±0.10 (GT) of the global block.
"""
import os
import time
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


def _token() -> str:
    r = requests.post(
        f"{API}/auth/login",
        json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


class TestPerLeagueRecalibrate:
    @pytest.fixture(scope="class")
    def token(self):
        return _token()

    def test_recalibrate_response_includes_per_league(self, token):
        r = requests.post(
            f"{API}/asian-handicap/admin/recalibrate?days=90",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        assert r.status_code == 200, r.text
        d = r.json()
        for k in ("ah_changes", "gt_changes",
                  "ah_by_league_changes", "gt_by_league_changes",
                  "ah_leagues_tuned", "gt_leagues_tuned"):
            assert k in d, f"missing key {k}"
        # League changes are always lists (possibly empty).
        assert isinstance(d["ah_by_league_changes"], list)
        assert isinstance(d["gt_by_league_changes"], list)
        assert isinstance(d["ah_leagues_tuned"], list)
        assert isinstance(d["gt_leagues_tuned"], list)

    def test_thresholds_endpoint_shape(self, token):
        r = requests.get(
            f"{API}/asian-handicap/admin/thresholds",
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
        assert r.status_code == 200
        d = r.json()
        for k in ("ah", "gt", "ah_by_league", "gt_by_league"):
            assert k in d, f"missing key {k}"
        # Global blocks must contain all five tier keys.
        for key in ("ap_min_xgd", "a_min_xgd", "bp_min_xgd",
                    "b_min_xgd", "c_min_xgd"):
            assert key in d["ah"]
        for key in ("ap_min_fp", "a_min_fp", "bp_min_fp",
                    "b_min_fp", "c_min_fp"):
            assert key in d["gt"]
        assert isinstance(d["ah_by_league"], dict)
        assert isinstance(d["gt_by_league"], dict)


class TestOutcomeOverlay:
    """Outcomes from the lifetime ledger must be merged into the slate
    response on every read — i.e. they survive cache recompiles."""

    def test_ah_outcomes_persist_after_recompile(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        token = _token()
        # Trigger a settle to make sure outcomes exist.
        requests.post(
            f"{API}/asian-handicap/admin/settle?date={today}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        first = requests.get(f"{API}/asian-handicap/day/{today}", timeout=60).json()
        if first.get("n_picks", 0) == 0:
            pytest.skip("No fixtures today — overlay can't be observed.")
        # Now force a recompile (this would historically wipe outcomes)…
        requests.get(
            f"{API}/asian-handicap/day/{today}?force=true",
            timeout=60,
        )
        # …and confirm subsequent read still has the outcomes merged
        # from the lifetime ledger.
        time.sleep(1)
        second = requests.get(f"{API}/asian-handicap/day/{today}", timeout=60).json()
        first_outcomes = {p["fixture_id"]: p.get("outcome") for p in first["picks"]
                          if p.get("outcome") not in (None, "pending")}
        second_outcomes = {p["fixture_id"]: p.get("outcome") for p in second["picks"]
                           if p.get("outcome") not in (None, "pending")}
        # Every previously-settled outcome must still be present.
        for fid, outcome in first_outcomes.items():
            assert second_outcomes.get(fid) == outcome, \
                f"outcome lost for fid={fid}: was {outcome}, now {second_outcomes.get(fid)}"
        # Summary block must reflect the outcomes too.
        if first.get("settlement_summary", {}).get("graded", 0) > 0:
            assert second.get("settlement_summary") is not None
            assert second["settlement_summary"]["graded"] >= first["settlement_summary"]["graded"]

    def test_gt_outcomes_persist_after_recompile(self):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        token = _token()
        requests.post(
            f"{API}/goal-timing/admin/settle?date={today}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=60,
        )
        first = requests.get(f"{API}/goal-timing/day/{today}", timeout=60).json()
        if first.get("n_picks", 0) == 0:
            pytest.skip("No fixtures today.")
        requests.get(f"{API}/goal-timing/day/{today}?force=true", timeout=60)
        time.sleep(1)
        second = requests.get(f"{API}/goal-timing/day/{today}", timeout=60).json()
        first_outcomes = {p["fixture_id"]: p.get("outcome") for p in first["picks"]
                          if p.get("outcome") not in (None, "pending")}
        for fid, outcome in first_outcomes.items():
            new_outcome = next(
                (p.get("outcome") for p in second["picks"] if p.get("fixture_id") == fid),
                None,
            )
            assert new_outcome == outcome, \
                f"GT outcome lost for fid={fid}: was {outcome}, now {new_outcome}"


class TestCapHelper:
    """Per-league threshold cap (sanity-check the math directly so the
    rest of the calibration code doesn't drift wildly)."""

    def test_ah_cap_clamps_to_global_plus_minus_0_30(self):
        from markets_value_compiler import _cap_overrides
        global_block = {"ap_min_xgd": 1.50}
        # Override tries to push way past the cap.
        wild = {"ap_min_xgd": 1.50 + 1.00}
        capped = _cap_overrides(wild, global_block, max_delta=0.30)
        assert capped["ap_min_xgd"] == pytest.approx(1.80)
        wild_down = {"ap_min_xgd": 1.50 - 1.00}
        capped_down = _cap_overrides(wild_down, global_block, max_delta=0.30)
        assert capped_down["ap_min_xgd"] == pytest.approx(1.20)

    def test_gt_cap_clamps_to_global_plus_minus_0_10(self):
        from markets_value_compiler import _cap_overrides
        global_block = {"ap_min_fp": 0.88}
        wild = {"ap_min_fp": 0.99}
        capped = _cap_overrides(wild, global_block, max_delta=0.10)
        assert capped["ap_min_fp"] == pytest.approx(0.98)
        wild_down = {"ap_min_fp": 0.50}
        capped_down = _cap_overrides(wild_down, global_block, max_delta=0.10)
        assert capped_down["ap_min_fp"] == pytest.approx(0.78)


class TestEffectiveThresholds:
    """League with a per-league block overrides the global block."""

    def test_no_league_falls_back_to_global(self):
        from markets_value_compiler import _effective_thresholds
        global_block = {"ap_min_xgd": 1.50}
        per_league: dict = {}
        out = _effective_thresholds(global_block, per_league, "Premier League")
        assert out == global_block

    def test_league_override_supersedes_global(self):
        from markets_value_compiler import _effective_thresholds
        global_block = {"ap_min_xgd": 1.50, "a_min_xgd": 1.00}
        per_league = {"Premier League": {"ap_min_xgd": 1.70}}
        out = _effective_thresholds(global_block, per_league, "Premier League")
        assert out["ap_min_xgd"] == 1.70
        # Unset keys still inherit from global.
        assert out["a_min_xgd"] == 1.00


if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short"])
