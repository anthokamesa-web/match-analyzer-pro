"""Ticket 288530 - a leg that vanishes from Betway's slip is replaced, not retried."""
from x5_rollover_engine import drop_unplaceable_legs


def test_slip_leg_missing_leg_is_dropped():
    picks = [{"home": "A", "away": "B"}, {"home": "C", "away": "D"}, {"home": "E", "away": "F"}]
    skipped = [{"home_team": "C", "away_team": "D", "reason": "slip_leg_missing_after_add"}]
    assert drop_unplaceable_legs(picks, skipped) == [picks[0], picks[2]]


def test_schedulers_replace_on_slip_leg_missing():
    for f in ("t20_rollover_scheduler.py", "x5_rollover_scheduler.py"):
        assert '"slip_leg_missing"' in open(f).read()
