"""
Iter 110 — Daily slip cron schedule + pre-warm regression.

User reported Saturday's curated slip was missing on production.  Root
cause was a cold prediction cache when the slip cron fired: no end-user
had hit `/api/predictions/top15`, so the slip compiler ran against an
empty pool.

Fix:
- Schedule: 06:00 UTC for the morning slip, 16:00 UTC for the evening
  bonus.  These must NOT depend on lazy user-driven cache hydration.
- Both jobs pre-warm `db.prediction_cache` (today + tomorrow) BEFORE
  invoking the slip compiler.

These tests pin the contract by inspecting the cron registration so any
future refactor can't silently revert the schedule or drop the warm-up.
"""

import re

import pytest


def test_daily_slip_schedule_is_0600_utc():
    """The morning cron must register at 06:00 UTC."""
    with open("/app/backend/cron_jobs.py", "r", encoding="utf-8") as f:
        src = f.read()

    assert 'daily-slip@06:00 UTC' in src, (
        "Daily slip schedule label is no longer 06:00 UTC"
    )
    m = re.search(
        r'_daily_loop\(\s*"daily-slip@06:00 UTC"\s*,\s*6\s*,\s*0\s*,',
        src,
    )
    assert m, "_daily_loop call for daily-slip is not (6, 0)"


def test_daily_slip_job_prewarms_prediction_cache():
    """The morning job must call get_top_predictions for today AND
    tomorrow before invoking build_daily_slip_for_date — otherwise we
    regress the missing-slip bug on cold cache."""
    with open("/app/backend/cron_jobs.py", "r", encoding="utf-8") as f:
        src = f.read()

    start = src.find("async def daily_slip_job")
    assert start != -1, "daily_slip_job not found"
    end = src.find("async def evening_slip_job", start)
    assert end != -1, "evening_slip_job marker not found after daily_slip_job"
    body = src[start:end]

    assert "get_top_predictions" in body, (
        "daily_slip_job no longer pre-warms the prediction cache"
    )
    assert 'day="today"' in body, "missing today pre-warm call"
    assert 'day="tomorrow"' in body, "missing tomorrow pre-warm call"

    pre_warm_idx = body.find("get_top_predictions")
    build_idx = body.find("build_daily_slip_for_date")
    assert pre_warm_idx != -1 and build_idx != -1
    assert pre_warm_idx < build_idx, (
        "Pre-warm runs after build_daily_slip_for_date — order regression"
    )


def test_evening_slip_job_also_prewarms():
    """User explicitly asked for the same auto-run / pre-warm pattern
    on the night curated slip."""
    with open("/app/backend/cron_jobs.py", "r", encoding="utf-8") as f:
        src = f.read()

    start = src.find("async def evening_slip_job")
    assert start != -1, "evening_slip_job not found"
    end_candidates = [
        src.find("async def _missing_morning_slip", start),
        src.find("    async def _missing_evening_slip", start),
        src.find("    tasks.append", start),
    ]
    end = min(e for e in end_candidates if e > 0)
    body = src[start:end]

    assert "get_top_predictions" in body, (
        "evening_slip_job must also pre-warm the prediction cache "
        "(user request: 'same time for the night curated slip')"
    )
    pre_warm_idx = body.find("get_top_predictions")
    build_idx = body.find("build_daily_slip_for_date")
    assert pre_warm_idx < build_idx, (
        "Evening pre-warm is after build_daily_slip_for_date"
    )


def test_evening_slip_schedule_is_1600_utc():
    with open("/app/backend/cron_jobs.py", "r", encoding="utf-8") as f:
        src = f.read()
    assert 'evening-slip@16:00 UTC' in src
    m = re.search(
        r'_daily_loop\(\s*"evening-slip@16:00 UTC"\s*,\s*16\s*,\s*0\s*,',
        src,
    )
    assert m, "Evening slip schedule changed unexpectedly"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
