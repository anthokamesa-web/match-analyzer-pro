"""Unit tests for Module 2 — Progressive Daily Auto-Betting Strategy."""
from __future__ import annotations

import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock

import progressive_strategy as ps


def test_default_config_shape():
    """DEFAULT_CONFIG must expose every documented knob."""
    expected = {
        "enabled", "stake_mode", "stake_value", "max_daily_stake",
        "min_confidence", "markets", "max_legs", "stop_loss_threshold",
        "auto_place", "review_day_of_week",
    }
    assert expected <= set(ps.DEFAULT_CONFIG.keys())


def test_compute_stake_fixed():
    cfg = {"stake_mode": "fixed", "stake_value": 5.0, "max_daily_stake": 50.0}
    assert ps._compute_stake(cfg, balance=100.0, last_payout=0.0) == 5.0


def test_compute_stake_percent_balance():
    cfg = {"stake_mode": "percent_balance", "stake_value": 0.10,
           "max_daily_stake": 50.0}
    # 10% of $200 balance = $20, well under the $50 cap
    assert ps._compute_stake(cfg, balance=200.0, last_payout=0.0) == 20.0


def test_compute_stake_capped_by_max_daily():
    cfg = {"stake_mode": "fixed", "stake_value": 500.0, "max_daily_stake": 50.0}
    # Requested stake exceeds cap → caller gets capped value
    assert ps._compute_stake(cfg, balance=10000.0, last_payout=0.0) == 50.0


def test_compute_stake_multiplier_uses_last_payout():
    cfg = {"stake_mode": "multiplier", "stake_value": 2.0,
           "max_daily_stake": 100.0}
    # Last payout was $10, multiplier 2x → $20 stake
    assert ps._compute_stake(cfg, balance=0.0, last_payout=10.0) == 20.0


def test_compute_stake_multiplier_falls_back_to_floor_when_no_payout():
    cfg = {"stake_mode": "multiplier", "stake_value": 2.0,
           "max_daily_stake": 100.0}
    # No prior payout → use the floor (stake_value) so the system can seed
    assert ps._compute_stake(cfg, balance=0.0, last_payout=0.0) == 2.0


@pytest.mark.asyncio
async def test_get_user_config_merges_defaults_and_overrides():
    db = MagicMock()
    db.progressive_strategy_configs.find_one = AsyncMock(
        return_value={"user_id": "u1", "stake_value": 25.0, "enabled": True}
    )
    cfg = await ps.get_user_config(db, "u1")
    assert cfg["enabled"] is True
    assert cfg["stake_value"] == 25.0
    # Defaults still present
    assert cfg["max_daily_stake"] == ps.DEFAULT_CONFIG["max_daily_stake"]


@pytest.mark.asyncio
async def test_get_user_config_falls_back_to_defaults_when_no_doc():
    db = MagicMock()
    db.progressive_strategy_configs.find_one = AsyncMock(return_value=None)
    cfg = await ps.get_user_config(db, "u1")
    assert cfg == ps.DEFAULT_CONFIG


@pytest.mark.asyncio
async def test_execute_skips_when_disabled():
    db = MagicMock()
    db.progressive_strategy_configs.find_one = AsyncMock(
        return_value={"user_id": "u1", "enabled": False}
    )
    db.progressive_strategy_runs.insert_one = AsyncMock()
    res = await ps.execute_strategy_for_user(db, "u1")
    assert res["status"] == "skipped"
    assert res["reason"] == "strategy_disabled"
    db.progressive_strategy_runs.insert_one.assert_called_once()


@pytest.mark.asyncio
async def test_execute_skips_when_no_betway_account():
    db = MagicMock()
    db.progressive_strategy_configs.find_one = AsyncMock(
        return_value={"user_id": "u1", "enabled": True, "auto_place": True}
    )
    db.progressive_strategy_runs.find_one = AsyncMock(return_value=None)  # no placed today
    db.progressive_strategy_runs.find = MagicMock()
    db.progressive_strategy_runs.find.return_value.sort.return_value.limit.return_value = _async_iter([])
    db.betway_accounts.find_one = AsyncMock(return_value=None)
    db.progressive_strategy_runs.insert_one = AsyncMock()
    res = await ps.execute_strategy_for_user(db, "u1")
    assert res["status"] == "skipped"
    assert res["reason"] == "no_betway_account"


@pytest.mark.asyncio
async def test_execute_dry_run_does_not_call_automation():
    db = MagicMock()
    db.progressive_strategy_configs.find_one = AsyncMock(return_value={
        "user_id": "u1", "enabled": True, "auto_place": True,
        "stake_mode": "fixed", "stake_value": 5.0, "max_daily_stake": 50,
        "min_confidence": 50.0, "markets": ["double_chance"],
        "max_legs": 1, "stop_loss_threshold": 0,
    })
    db.progressive_strategy_runs.find_one = AsyncMock(return_value=None)
    db.progressive_strategy_runs.find = MagicMock()
    db.progressive_strategy_runs.find.return_value.sort.return_value.limit.return_value = _async_iter([])
    db.betway_accounts.find_one = AsyncMock(return_value={
        "user_id": "u1", "enc_username": "x", "enc_password": "y",
    })
    db.double_chance_daily.find_one = AsyncMock(return_value={
        "date": ps._today_utc(),
        "picks": [{
            "fixture_id": 1, "match_id": "m1",
            "home_team": {"name": "Spain"},
            "away_team": {"name": "Saudi Arabia"},
            "league": {"name": "World Cup", "country": "World"},
            "pick": {"prediction": "Home Win or Draw", "dc_code": "1X",
                     "confidence": 90.0},
        }],
    })
    db.halftime_betslip_daily.find_one = AsyncMock(return_value=None)
    db.betway_bets.find_one = AsyncMock(return_value=None)
    db.progressive_strategy_runs.insert_one = AsyncMock()
    res = await ps.execute_strategy_for_user(db, "u1", dry_run=True)
    assert res["status"] == "dry_run"
    assert res["planned_stake"] == 5.0
    assert len(res["planned_selections"]) == 1
    assert res["planned_selections"][0]["home_team"] == "Spain"


def _async_iter(items):
    class A:
        def __init__(self, it): self._it = iter(it)
        def __aiter__(self): return self
        async def __anext__(self):
            try: return next(self._it)
            except StopIteration: raise StopAsyncIteration
    return A(items)
