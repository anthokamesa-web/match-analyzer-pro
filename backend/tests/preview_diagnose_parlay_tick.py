"""
Dry-run diagnostic for the Autopilot parlay tick.

Does NOT place any bet.  Walks the exact same pipeline the live tick uses
up to the ``betway_supported_leagues`` filter, then prints:

  (1) Every candidate the filter removed, with:
        app_country, app_league, Betway's canonical name (if any
        whitelist row resembles it) and the drop reason.

  (2) Every candidate that survived the filter, with the Kelly stake
      it would get (single-bet mode) AND whether the current parlay
      slip stake passes a $25 minimum.

Usage::

    cd /app/backend && python tests/preview_diagnose_parlay_tick.py
"""
from __future__ import annotations

import asyncio
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

# Make the backend package importable when run as a script.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient

MIN_STAKE_FLOOR = 25.0            # Betway "minimum $25" the user cares about


async def _load_whitelist_rows(db) -> List[Dict[str, Any]]:
    cursor = db.betway_supported_leagues.find({}, {"_id": 0})
    return [row async for row in cursor]


def _closest_whitelist_match(league: str, country: str,
                             rows: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Find the best candidate Betway row for a given (league, country).

    Priority: country-match + name-contains → country-match only → name
    substring match ignoring country.  Pure heuristic for reporting
    which Betway canonical name the system *would* have expected.
    """
    from betway_supported_leagues import _key, _country_key

    lk = _key(league)
    ck = _country_key(country)

    # 1. same country, name substring either direction
    for r in rows:
        if _country_key(r.get("country")) != ck:
            continue
        for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
            nk = _key(name)
            if not nk:
                continue
            if nk == lk or nk in lk or lk in nk:
                return r

    # 2. intl rows: name overlap
    for r in rows:
        if not r.get("is_international"):
            continue
        for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
            nk = _key(name)
            if nk and (nk == lk or nk in lk or lk in nk):
                return r

    # 3. any row with name overlap (ignore country)
    for r in rows:
        for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
            nk = _key(name)
            if nk and (nk == lk or nk in lk or lk in nk):
                return r

    return None


async def diagnose_for_user(db, user_id: str) -> None:
    from autopilot_engine import AutopilotConfig, rank_candidates, kelly_stake
    from schedule_routes import get_day_schedule
    from betway_supported_leagues import (
        get_history, verdict, _key, _country_key,
    )
    from betway_league_blacklist import all_blacklisted_leagues

    cfg_doc = await db.autopilot_configs.find_one({"user_id": user_id}, {"_id": 0})
    if not cfg_doc:
        # Synthesise a default config so the diagnostic still runs on
        # a preview pod with no armed users.  The config DEFAULTS mirror
        # autopilot_engine.AutopilotConfig defaults.
        print(f"  (no autopilot_configs row; using default AutopilotConfig for shape-check)")
        cfg = AutopilotConfig(
            enabled=False,
            only_betway_eligible_leagues=True,
            parlay_mode_enabled=True,
        )
    else:
        cfg = AutopilotConfig.from_dict(cfg_doc)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    schedule = await get_day_schedule(db, today, engine="standard")
    payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()

    ranked_initial = rank_candidates(payload, cfg)
    initial_count = len(ranked_initial)

    # Blacklist filter (same as live path).
    bl = await all_blacklisted_leagues(db) or set()
    ranked_after_bl = [c for c in ranked_initial
                       if (c.league or "").strip().lower() not in bl]

    # Betway-supported filter.
    history = await get_history(db)
    wl_rows = await _load_whitelist_rows(db)

    kept: List[Any] = []
    dropped: List[Tuple[Any, str]] = []
    for c in ranked_after_bl:
        ok, why = verdict(history, c.league, c.country)
        if ok:
            kept.append(c)
        else:
            dropped.append((c, why))

    bucket_counts: Dict[str, int] = {}
    for _, why in dropped:
        bucket_counts[why] = bucket_counts.get(why, 0) + 1

    print("=" * 96)
    print(f"USER {user_id}   cfg.parlay_mode_enabled={cfg.parlay_mode_enabled}  "
          f"only_betway_eligible_leagues={cfg.only_betway_eligible_leagues}")
    print(f"schedule date: {today} UTC")
    print(f"ranked (raw): {initial_count}")
    print(f"after blacklist: {len(ranked_after_bl)}   (blacklist removed "
          f"{initial_count - len(ranked_after_bl)})")
    print(f"after betway-supported filter: {len(kept)}   (filter removed "
          f"{len(dropped)}: {bucket_counts})")
    print("=" * 96)

    # ── (1) DROPPED CANDIDATES ─────────────────────────────────────────
    print("\n[1] DROPPED by betway-supported filter")
    print("-" * 96)
    hdr = (f"{'#':>3} | {'reason':<36} | {'app_country':<18} | "
           f"{'app_league':<34} | betway_name (closest row)")
    print(hdr)
    print("-" * len(hdr))
    for i, (c, why) in enumerate(dropped, 1):
        closest = _closest_whitelist_match(c.league or "", c.country or "", wl_rows)
        bname = closest.get("betway_name") if closest else "— none found —"
        bcountry = closest.get("country") if closest else ""
        shown = bname
        if closest and _country_key(bcountry) != _country_key(c.country):
            shown = f"{bname}   (whitelist country: {bcountry!r})"
        print(f"{i:>3} | {why:<36} | {(c.country or '-'):<18} | "
              f"{(c.league or '-')[:34]:<34} | {shown}")

    # ── (2) SURVIVING CANDIDATES + STAKE ───────────────────────────────
    print("\n[2] KEPT — stake sizing")
    print("-" * 96)
    if cfg.parlay_mode_enabled:
        print(f"Config is in PARLAY mode. One slip stake = cfg.parlay_stake = "
              f"${cfg.parlay_stake:.2f}")
        print(f"$25 minimum stake test on the SLIP: "
              f"{'PASS' if cfg.parlay_stake >= MIN_STAKE_FLOOR else 'FAIL'}\n")
    hdr2 = (f"{'#':>3} | {'conf':>5} | {'odds':>5} | {'kelly$':>7} | "
            f"{'pass$25?':<9} | {'country':<16} | league / pick")
    print(hdr2)
    print("-" * len(hdr2))
    for i, c in enumerate(kept, 1):
        stake = kelly_stake(
            c.confidence, c.estimated_odds, cfg.bankroll, cfg.kelly_fraction,
            cfg.min_stake, cfg.max_stake,
        )
        passes = "yes" if stake >= MIN_STAKE_FLOOR else "no"
        print(f"{i:>3} | {c.confidence:>5.1f} | {c.estimated_odds:>5.2f} | {stake:>7.2f} | "
              f"{passes:<9} | {(c.country or '-'):<16} | "
              f"{(c.league or '-')} / {c.pick_label}")

    # ── (3) Country-key sanity map ────────────────────────────────────
    print("\n[3] Country-key mapping used by the filter "
          "(showing *provider -> normalized*)")
    print("-" * 96)
    seen_country_pairs: Dict[str, str] = {}
    for c in ranked_after_bl:
        raw = (c.country or "").strip()
        if not raw:
            continue
        seen_country_pairs.setdefault(raw, _country_key(raw))
    for raw, norm in sorted(seen_country_pairs.items()):
        # Does any whitelist row use that normalized key?
        has_match = any(_country_key(r.get("country")) == norm for r in wl_rows)
        flag = "OK " if has_match else "MISS"
        print(f"  [{flag}] {raw!r:<24} -> {norm!r}")


async def main() -> None:
    mongo = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = mongo[os.environ["DB_NAME"]]

    # Pick the user: --user-id argv wins, else iterate enabled autopilot
    # configs.  Diagnostic is read-only; running over all enabled users
    # is safe.
    argv_user = None
    for a in sys.argv[1:]:
        if a.startswith("--user-id="):
            argv_user = a.split("=", 1)[1]

    if argv_user:
        await diagnose_for_user(db, argv_user)
        return

    cursor = db.autopilot_configs.find(
        {"enabled": True}, {"_id": 0, "user_id": 1}
    )
    users = [doc["user_id"] async for doc in cursor]
    if not users:
        # Fall back to ALL autopilot configs (not just enabled) so we
        # can still show the filter telemetry on a preview pod with no
        # armed bots.
        cursor = db.autopilot_configs.find({}, {"_id": 0, "user_id": 1})
        users = [doc["user_id"] async for doc in cursor]

    print(f"Scanning {len(users)} autopilot_configs row(s): {users}\n")
    for u in users:
        await diagnose_for_user(db, u)
        print()


if __name__ == "__main__":
    asyncio.run(main())
