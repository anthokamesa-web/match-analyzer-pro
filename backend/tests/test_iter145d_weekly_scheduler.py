"""Iter 145d — Verify the weekly_predictor scheduler computes the
correct next-run timestamps for the 6h cadence + Sun 23:30 UTC
end-of-week trigger.

Replicates the cron arithmetic from `weekly_predict_scheduler` and
exercises representative time-of-week samples.
"""
from datetime import datetime, timedelta, timezone


def _compute_next_run(now: datetime):
    """Mirror of the scheduler's wait-loop arithmetic."""
    hour_block = ((now.hour // 6) + 1) * 6
    if hour_block >= 24:
        next_6h = (now + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
    else:
        next_6h = now.replace(
            hour=hour_block, minute=0, second=0, microsecond=0,
        )
    days_until_sun = (6 - now.weekday()) % 7
    next_eow = (now + timedelta(days=days_until_sun)).replace(
        hour=23, minute=30, second=0, microsecond=0,
    )
    if next_eow <= now:
        next_eow += timedelta(days=7)
    next_run = min(next_6h, next_eow)
    is_eow = next_run == next_eow
    return next_run, is_eow


def test_6h_cadence_morning():
    # Mon 14:52 UTC → next 6h block is 18:00 UTC same day.
    now = datetime(2026, 5, 18, 14, 52, 0, tzinfo=timezone.utc)
    nxt, is_eow = _compute_next_run(now)
    assert nxt == datetime(2026, 5, 18, 18, 0, 0, tzinfo=timezone.utc)
    assert is_eow is False


def test_6h_cadence_rolls_to_next_day():
    # Mon 18:30 UTC → next 6h block is 00:00 UTC Tue.
    now = datetime(2026, 5, 18, 18, 30, 0, tzinfo=timezone.utc)
    nxt, is_eow = _compute_next_run(now)
    assert nxt == datetime(2026, 5, 19, 0, 0, 0, tzinfo=timezone.utc)
    assert is_eow is False


def test_eow_fires_sunday_2330():
    # Sun 22:00 UTC → next event is Sun 23:30 UTC (EOW pass), not
    # the next 6h block at Mon 00:00 UTC.
    now = datetime(2026, 5, 24, 22, 0, 0, tzinfo=timezone.utc)  # Sunday
    assert now.weekday() == 6
    nxt, is_eow = _compute_next_run(now)
    assert nxt == datetime(2026, 5, 24, 23, 30, 0, tzinfo=timezone.utc)
    assert is_eow is True


def test_eow_skipped_after_2330_until_next_sunday():
    # Sun 23:45 UTC → past this week's EOW pass; next 6h is 00:00
    # Mon UTC, EOW pass moves to next Sunday 23:30.  Next run should
    # be the 6h tick, not EOW.
    now = datetime(2026, 5, 24, 23, 45, 0, tzinfo=timezone.utc)
    nxt, is_eow = _compute_next_run(now)
    assert nxt == datetime(2026, 5, 25, 0, 0, 0, tzinfo=timezone.utc)
    assert is_eow is False


def test_eow_priority_when_two_events_close():
    # Sun 23:00 UTC → 6h tick lands at Mon 00:00 (1h away), EOW
    # tick lands at Sun 23:30 (30min away).  EOW should win.
    now = datetime(2026, 5, 24, 23, 0, 0, tzinfo=timezone.utc)
    nxt, is_eow = _compute_next_run(now)
    assert nxt == datetime(2026, 5, 24, 23, 30, 0, tzinfo=timezone.utc)
    assert is_eow is True


def test_midweek_no_eow_pickup():
    # Wed 12:00 UTC → next 6h is 18:00 Wed; EOW is Sun 23:30 (4d away).
    now = datetime(2026, 5, 20, 12, 0, 0, tzinfo=timezone.utc)
    nxt, is_eow = _compute_next_run(now)
    assert nxt == datetime(2026, 5, 20, 18, 0, 0, tzinfo=timezone.utc)
    assert is_eow is False
