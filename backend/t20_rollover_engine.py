"""Top-20 Elite Rollover — engine module.

Standalone copy of the X5 Rollover's engine responsibility ONLY for the
Top-20 Elite (New) list.  Reuses the pure combinatorial / kickoff /
subset helpers from `x5_rollover_engine` (nothing is modified there),
and keeps its own separate Mongo collections so the two rollovers do
not share state.

The config fields mirror X5ConfigIn 1:1 (starting_stake, max_stake,
min/max_combined_odds, kickoff_lead_min, min/max_legs, daily_run_time,
daily_run_timezone, retry_interval_min, cutoff_before_last_kickoff_min).
"""
from __future__ import annotations

from typing import Any, Dict

# Reuse the shared, pure constants from the X5 engine — the X5 module
# itself is NOT modified.
from x5_rollover_engine import (
    MIN_COMBINED_ODDS,
    MAX_COMBINED_ODDS,
    MIN_KICKOFF_LEAD_MIN,
)

# ─── Separate collections ─────────────────────────────────────────────
CONFIG_COL = "t20_rollover_config"
CYCLES_COL = "t20_rollover_cycles"
DAYS_COL = "t20_rollover_days"


def default_config(user_id: str) -> Dict[str, Any]:
    """Same field set as X5's default_config, but *enabled=False* by
    default per spec, and persisted into the T20 collections.
    """
    return {
        "user_id": user_id,
        "enabled": False,
        "starting_stake": 10.0,
        "max_stake": 500.0,
        "current_stake": 10.0,
        "current_cycle_id": None,
        "min_combined_odds": MIN_COMBINED_ODDS,
        "max_combined_odds": MAX_COMBINED_ODDS,
        "kickoff_lead_min": 60,
        "daily_run_time": "09:00",
        "daily_run_timezone": "America/Toronto",
        "retry_interval_min": 15,
        "cutoff_before_last_kickoff_min": 60,
        "max_legs": 5,
        "min_legs": 2,
        # 2026-02 — "Pick from" source:
        #   "saved_list"    → read the Schedule-saved Top 20 Elite (New) list
        #                     (default; unchanged behaviour).
        #   "live_schedule" → recompute `select_top20_elite` on today's live
        #                     schedule, freeze the chosen legs, no snapshot
        #                     write, no substitution from outside the frozen
        #                     slip on failures.
        "pick_from": "saved_list",
        "updated_at": None,
    }
