"""Autopilot parlay 'Fixed leg count (ignore target odds)' — exercises the real live builder."""
import asyncio
import sys
import time

import pytest

sys.path.insert(0, "/app/backend")

import betway_availability  # noqa: E402
import daily_leg_blacklist  # noqa: E402
from auto_bet_engine import AutoBetConfig  # noqa: E402
from autopilot_engine import AutopilotConfig, Candidate  # noqa: E402
from routes import autopilot_routes as ar  # noqa: E402


def _cand(i, odds=1.2):
    return Candidate(
        match_id=f"m{i}", home_team=f"Home{i}", away_team=f"Away{i}", league="EPL",
        kickoff_iso="2027-01-01T15:00:00+00:00", market_type="1X2", prediction="Home Win",
        canonical_market_key="FT_1X2", canonical_side="home", pick_label="Home Win",
        confidence=80.0, risk_level="low", estimated_odds=odds, stake=1.0,
        dedup_key=f"m{i}|FT_1X2|home", score=80.0,
    )


@pytest.fixture
def patched(monkeypatch):
    async def _empty(*_a, **_k):
        return set()

    async def _autobet(_db, _uid):
        return AutoBetConfig(enabled=False, min_odds=1.01, max_odds=5.0)

    monkeypatch.setattr(ar, "_parlay_leg_dedup_keys_today", _empty)
    monkeypatch.setattr(ar, "_parlay_leg_fingerprints_today", _empty)
    monkeypatch.setattr(ar, "_load_autobet_config", _autobet)
    monkeypatch.setattr(daily_leg_blacklist, "load_today_keys", _empty)
    monkeypatch.setattr(betway_availability, "is_availability_degraded", lambda: (False, None))
    monkeypatch.setattr(betway_availability, "cache_status",
                        lambda: {"updated_at": "now", "age_s": 10, "leagues": {"EPL": 10}})
    monkeypatch.setattr(betway_availability, "is_match_available", lambda *a, **k: True)
    monkeypatch.setattr(betway_availability, "is_market_line_available", lambda *a, **k: None)


def _tick(cfg, ranked):
    return asyncio.new_event_loop().run_until_complete(
        ar._run_parlay_tick(None, "u1", cfg, "2027-01-01", ranked, set(), {}, time.time()))


def test_fixed_three_legs_built_below_target(patched):
    # 1.2^3 = 1.728 < 2.0 target: fixed mode must still build a 3-leg slip.
    cfg = AutopilotConfig(parlay_mode_enabled=True, parlay_legs=3, parlay_target_odds=2.0,
                          parlay_fixed_legs=True)
    env = _tick(cfg, [_cand(i) for i in range(6)])
    assert len(env["candidate"]["legs"]) == 3
    assert env["candidate"]["combined_odds"] == pytest.approx(1.728)
    assert env["skip_reason"] == "auto-bet master kill switch OFF"  # reached placement stage
    assert env["parlay_build_counters"]["parlay_fixed_legs"] is True


def test_grow_mode_still_refuses_below_target(patched):
    cfg = AutopilotConfig(parlay_mode_enabled=True, parlay_legs=3, parlay_target_odds=50.0)
    env = _tick(cfg, [_cand(i) for i in range(6)])
    assert "did not reach target" in env["skip_reason"]
    assert "candidate" not in env


def test_fixed_mode_keeps_max_odds_ceiling_and_leg_band(patched):
    cfg = AutopilotConfig(parlay_mode_enabled=True, parlay_legs=4, parlay_target_odds=2.0,
                          parlay_max_odds=3.0, parlay_fixed_legs=True)
    ranked = [_cand(0, 9.0), _cand(1, 1.2), _cand(2, 2.6), _cand(3, 1.2), _cand(4, 1.2), _cand(5, 1.2)]
    env = _tick(cfg, ranked)
    legs = env["candidate"]["legs"]
    assert len(legs) == 4 and env["candidate"]["combined_odds"] <= 3.0
    counters = env["parlay_build_counters"]
    assert counters["dropped_odds_band"] == 1  # 9.0 is outside the 1.01–5.0 per-leg band
    assert counters["dropped_odds_ceiling"] == 1  # 2.6 would push the slip past 3.0


def test_fixed_mode_uses_at_least_three_legs(patched):
    cfg = AutopilotConfig(parlay_mode_enabled=True, parlay_legs=2, parlay_fixed_legs=True)
    env = _tick(cfg, [_cand(i) for i in range(6)])
    assert len(env["candidate"]["legs"]) == 3


def test_config_round_trip():
    cfg = AutopilotConfig.from_dict({"parlay_fixed_legs": True, "parlay_legs": 4})
    assert cfg.parlay_fixed_legs is True and cfg.to_dict()["parlay_fixed_legs"] is True
    assert AutopilotConfig.from_dict({}).parlay_fixed_legs is False


def test_empty_target_means_no_minimum(patched):
    assert AutopilotConfig.from_dict({"parlay_target_odds": None}).parlay_target_odds is None
    assert AutopilotConfig.from_dict({}).parlay_target_odds == 2.0
    cfg = AutopilotConfig(parlay_mode_enabled=True, parlay_legs=3, parlay_target_odds=None)
    env = _tick(cfg, [_cand(i) for i in range(6)])
    assert len(env["candidate"]["legs"]) == 3  # no minimum: stops at the leg count
