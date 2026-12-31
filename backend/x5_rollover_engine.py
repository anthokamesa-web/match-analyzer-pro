"""Iter 248 — X5 Rollover (DC + HT) engine (NEW, independent of parlay_engine).

Pure selection logic for the once-per-day X5 rollover feature.  The
scheduler and routes are thin shells around:

    * ``load_todays_x5_picks(db, date)`` — read the Schedule-locked
      snapshot (``daily_picks_snapshots`` where ``type='x5'`` and
      ``date=today UTC``).
    * ``filter_kickoff_window(picks, now, min_minutes=30)`` — drop
      games already kicked off or starting within ``min_minutes``.
    * ``build_candidate_order(picks)`` — sort by confidence desc so
      the search starts from the fewest, highest-confidence slip.
    * ``picks_to_parlay_selections(picks)`` — convert the snapshot
      pick dicts to the dict shape ``run_betway_parlay`` already
      expects (same shape the existing Parlay flow emits via
      ``to_betway_selections``).  **Does NOT edit parlay_engine.**

The actual odds-band search runs in the scheduler because it needs
``run_betway_parlay(action='verify_only')`` to read the Betway slip's
live combined price.  This module stays pure + unit-testable.
"""
from __future__ import annotations

import itertools
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from hidden_picks import drop_hidden, refresh as refresh_hidden

logger = logging.getLogger(__name__)

PICKS_COL = "daily_picks_snapshots"
MIN_KICKOFF_LEAD_MIN = 30         # Skip games kicking off within 30 min
MIN_COMBINED_ODDS = 2.00           # ⚠ kept for backward compat only — the
                                   #    live-odds engine no longer enforces
                                   #    a lower bound (per 2026-10-23 spec).
MAX_COMBINED_ODDS = 3.00


def today_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def tomorrow_utc_str() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")


async def load_x5_snapshot_picks(db, date_str: str,
                                  list_key: Optional[str] = None
                                  ) -> List[Dict[str, Any]]:
    """Return the list of pick dicts from the (date, type='x5') snapshot(s).

    If ``list_key`` is provided, read exactly that snapshot.  Otherwise
    merge every ``type='x5'`` snapshot for the day (dedup by match_id)
    so a user who filtered the Schedule into multiple x5 lists still
    gets the full universe.
    """
    q: Dict[str, Any] = {"date": date_str, "type": "x5"}
    if list_key:
        q["list_key"] = list_key
    out: List[Dict[str, Any]] = []
    seen: set = set()
    await refresh_hidden(db)
    async for snap in db[PICKS_COL].find(q, {"_id": 0, "picks": 1, "list_key": 1}):
        for p in drop_hidden(snap.get("picks") or []):
            mid = str(p.get("match_id") or "")
            if mid and mid in seen:
                continue
            if mid:
                seen.add(mid)
            out.append(dict(p))
    return out


def _parse_kickoff(ko_iso: Optional[str]) -> Optional[datetime]:
    if not ko_iso:
        return None
    try:
        if ko_iso.endswith("Z"):
            ko_iso = ko_iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ko_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def filter_kickoff_window(
    picks: List[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
    min_minutes: int = MIN_KICKOFF_LEAD_MIN,
) -> List[Dict[str, Any]]:
    """Drop picks whose kickoff is already past or within ``min_minutes``.

    Picks with no parseable kickoff are kept (the real parlay flow will
    reject them later if they truly aren't bookable).
    """
    now = now or datetime.now(timezone.utc)
    cutoff = now + timedelta(minutes=min_minutes)
    out: List[Dict[str, Any]] = []
    for p in picks:
        ko = _parse_kickoff(p.get("kickoff_iso"))
        if ko is None:
            out.append(p)
            continue
        if ko <= cutoff:
            continue
        out.append(p)
    return out


def sort_by_confidence_desc(picks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return sorted(
        picks,
        key=lambda p: (float(p.get("confidence") or 0.0), str(p.get("match_id") or "")),
        reverse=True,
    )


def picks_to_parlay_selections(picks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert snapshot picks to the selection dicts ``run_betway_parlay``
    expects.  Mirrors the shape produced by
    ``parlay_engine.to_betway_selections`` (NO import of that module,
    kept independent per spec).

    Each dict is enriched with ``selector`` + ``alt_selectors`` via
    the shared ``enrich_selection_with_locators`` — same match +
    market lookup the CDP runner uses live — so bridge-mode users
    can click the right outcome tile through ``bridge.exec``.
    """
    from betway_automation import enrich_selection_with_locators
    out: List[Dict[str, Any]] = []
    for p in picks:
        out.append(enrich_selection_with_locators({
            "match_id": str(p.get("match_id") or ""),
            "home_team": str(p.get("home") or p.get("home_team") or ""),
            "away_team": str(p.get("away") or p.get("away_team") or ""),
            "league": p.get("league_name") or p.get("league"),
            "country": p.get("league_country") or p.get("country"),
            "kickoff_iso": p.get("kickoff_iso"),
            "market_label": str(p.get("market_type") or p.get("market_label") or ""),
            "pick": str(p.get("prediction") or p.get("pick") or ""),
            "odds": float(p.get("odds") or 0.0) or 1.01,  # placeholder; real odds read live
            "confidence": float(p.get("confidence") or 0.0),
            "is_live": False,
        }))
    return out


def drop_unplaceable_legs(
    sorted_picks: List[Dict[str, Any]],
    skipped: Optional[List[Dict[str, Any]]],
) -> List[Dict[str, Any]]:
    """Ticket 288530 — remove the picks Betway couldn't add to the slip
    (``skipped_selections`` from ``run_betway_parlay``) from the candidate
    pool, so the next attempt replaces them with the next-best picks
    instead of shrinking the slip around legs that will fail again."""
    failed = {
        (str(s.get("home_team") or ""), str(s.get("away_team") or ""))
        for s in (skipped or [])
    }
    return [
        p for p in sorted_picks
        if (str(p.get("home") or p.get("home_team") or ""),
            str(p.get("away") or p.get("away_team") or "")) not in failed
    ]


def build_search_subsets(sorted_picks: List[Dict[str, Any]], *, max_size: int = 5,
                         min_size: int = 2) -> List[List[Dict[str, Any]]]:
    """Produce the ordered list of candidate subsets to try, STARTING
    at the biggest and SHRINKING by dropping the lowest-confidence leg.

    Spec:
      * Start with up to ``max_size`` top-confidence picks.
      * If the live combined price is above the band, drop the lowest-
        confidence leg (i.e. go one size smaller).
      * Stop at ``min_size`` (minimum legal parlay = 2).

    So for 5 sorted picks [p1,p2,p3,p4,p5] (conf desc) this returns::

        [p1,p2,p3,p4,p5]  → if > 3.00 drop p5
        [p1,p2,p3,p4]     → if still > 3.00 drop p4
        [p1,p2,p3]
        [p1,p2]           → smallest tried

    If the biggest subset is already BELOW the band (< 2.00), the
    scheduler skips the whole day (adding fewer legs would only lower
    the price further).
    """
    out: List[List[Dict[str, Any]]] = []
    n = len(sorted_picks)
    upper = min(n, max_size)
    for k in range(upper, max(min_size - 1, 1), -1):
        if k < min_size:
            break
        out.append(sorted_picks[:k])
    return out


def within_band(combined_odds: Optional[float]) -> bool:
    if combined_odds is None:
        return False
    return MIN_COMBINED_ODDS <= float(combined_odds) <= MAX_COMBINED_ODDS


def exceeds_band(combined_odds: Optional[float]) -> bool:
    if combined_odds is None:
        return False
    return float(combined_odds) > MAX_COMBINED_ODDS


def below_band(combined_odds: Optional[float]) -> bool:
    if combined_odds is None:
        return False
    return float(combined_odds) < MIN_COMBINED_ODDS


# ─────────────────────────────────────────────────────────────
# Config / cycle / day doc defaults  (collections created lazily)
# ─────────────────────────────────────────────────────────────
CONFIG_COL = "x5_rollover_config"
CYCLES_COL = "x5_rollover_cycles"
DAYS_COL = "x5_rollover_days"


def default_config(user_id: str) -> Dict[str, Any]:
    """Returned when no document exists yet. UI shows these as defaults
    and ``POST /config`` will upsert on first save."""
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
        # 2026-10-23 — Daily run clock (user-configurable).  Default
        # 09:00 America/Toronto per spec.  Scheduler polls every 15 min
        # and only ticks a user whose local wall-clock has passed this
        # time, giving the retry loop below a fresh entry each day.
        "daily_run_time": "09:00",
        "daily_run_timezone": "America/Toronto",
        # Retry window: once we start trying for a user today we keep
        # retrying every 15 min until a bet is placed OR until this many
        # minutes before the LAST usable kickoff passes (default 60).
        "retry_interval_min": 15,
        "cutoff_before_last_kickoff_min": 60,
        "max_legs": 5,
        "min_legs": 2,
        # 2026-02 — "Pick from" source:
        #   "saved_list"    → read the Schedule-locked X5 snapshot (default).
        #   "live_schedule" → rebuild from the live schedule using the same
        #                     X5 Odds (DC + HT) selection rules, freeze the
        #                     chosen legs, no snapshot write, no substitution
        #                     from outside the frozen slip on failures.
        "pick_from": "saved_list",
        "updated_at": None,
    }


# ─────────────────────────────────────────────────────────────
# Combinatorial pick-selector (NEW — 2026-10-23 spec)
# ─────────────────────────────────────────────────────────────
def _pick_identity(pick: Dict[str, Any]) -> str:
    """Stable key used to associate a pick with its probed live odds."""
    return str(pick.get("match_id") or f"{pick.get('home') or pick.get('home_team')}|{pick.get('away') or pick.get('away_team')}|{pick.get('market_type') or pick.get('market_label')}|{pick.get('prediction') or pick.get('pick')}")


def pick_best_combination(
    picks: Sequence[Dict[str, Any]],
    live_odds_by_id: Dict[str, float],
    *,
    min_legs: int = 2,
    max_legs: int = 5,
    max_combined: float = MAX_COMBINED_ODDS,
) -> Optional[Dict[str, Any]]:
    """Return the best in-memory combination of picks whose combined
    live-odds product is ≤ ``max_combined``.

    Rules (per 2026-10-23 spec):
      * Legs allowed: ``min_legs`` ≤ size ≤ ``max_legs``.
      * ONLY upper bound — there is NO 2.00 minimum anymore.
      * Among valid combos, prefer **more legs**.  Among same-size
        combos, prefer higher **total confidence**.
      * Picks without a known live odds entry are silently excluded.

    Returns ``None`` when no size-``min_legs``-or-larger subset fits
    under ``max_combined``.
    """
    # Only picks we actually know the live price for are considered.
    usable: List[Dict[str, Any]] = []
    for p in picks:
        key = _pick_identity(p)
        if key in live_odds_by_id and live_odds_by_id[key] and live_odds_by_id[key] > 1.0:
            usable.append(p)
    if len(usable) < min_legs:
        return None

    best: Optional[Tuple[int, float, float, Sequence[Dict[str, Any]], float]] = None
    # tuple layout: (n_legs, total_conf, -combined, combo, combined)
    #   n_legs       → bigger is better
    #   total_conf   → tiebreak, bigger is better
    #   -combined    → final tiebreak, smaller combined odds preferred
    #                   (lower variance for the roll-over)
    cap_size = min(max_legs, len(usable))
    for size in range(cap_size, min_legs - 1, -1):
        for combo in itertools.combinations(usable, size):
            combined = 1.0
            for pk in combo:
                combined *= float(live_odds_by_id[_pick_identity(pk)])
            if combined > max_combined + 1e-9:
                continue
            total_conf = sum(float(pk.get("confidence") or 0.0) for pk in combo)
            key = (size, total_conf, -combined)
            if best is None or key > (best[0], best[1], best[2]):
                best = (size, total_conf, -combined, combo, combined)
        # Early exit: if we already found a valid size-k combo, no
        # size-(k-1) combo can win on the primary key.
        if best is not None and best[0] == size:
            break

    if best is None:
        return None
    n_legs, total_conf, _, combo, combined = best
    return {
        "picks": list(combo),
        "combined_decimal": round(float(combined), 4),
        "n_legs": n_legs,
        "total_confidence": round(float(total_conf), 2),
    }
