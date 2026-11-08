"""Preview-only smoke/diagnostic for the fixture-based last_seen
stamping and the Autopilot "only Betway-eligible leagues" filter.

Runs one availability refresh in-process, then prints:

  1. Every league in ``betway_league_last_seen`` seen in the last 48h
     with its ``last_seen_at`` and ``source``.
  2. Candidate count BEFORE the betway-supported filter vs AFTER,
     plus the removal reasons.

Places NO bets.  Exits when done.
"""
from __future__ import annotations
import asyncio
import os
import sys
from datetime import datetime, timezone

# Allow running as a script from /app/backend
sys.path.insert(0, "/app/backend")

from motor.motor_asyncio import AsyncIOMotorClient  # type: ignore


async def main() -> int:
    url = os.environ.get("MONGO_URL")
    dbn = os.environ.get("DB_NAME")
    if not url or not dbn:
        print("MONGO_URL/DB_NAME missing from env")
        return 2
    client = AsyncIOMotorClient(url)
    db = client[dbn]

    # Attach to modules that need it.
    import betway_availability as ba
    import betway_league_filter as blf
    ba.attach_db(db)
    try:
        blf.attach_db(db)
    except Exception:
        pass

    print("=== Step 1: running availability refresh (one pass) ===")
    t0 = datetime.now(timezone.utc)
    try:
        summary = await ba.refresh_once()
    except Exception as e:
        print(f"refresh_once raised: {e}")
        summary = {}
    t1 = datetime.now(timezone.utc)
    print(f"refresh_once done in {(t1 - t0).total_seconds():.1f}s")
    if isinstance(summary, dict):
        sample = list(summary.items())[:20]
        print(f"summary ({len(summary)} league(s), top 20):")
        for k, v in sample:
            print(f"  {k}: {v}")

    # Let the fire-and-forget touch_many settle.
    await asyncio.sleep(5.0)

    print("\n=== Step 2: leagues in betway_league_last_seen (last 48h) ===")
    import betway_league_last_seen as lls
    seen_rows = []
    async for doc in db[lls.COLLECTION].find(
        {}, {"_id": 0, "country_normalized": 1, "normalized": 1,
             "display_country": 1, "display_name": 1,
             "last_seen_at": 1, "source": 1},
    ).sort("last_seen_at", -1):
        seen_rows.append(doc)
    now = datetime.now(timezone.utc)

    def _aware(ts):
        if ts is None:
            return None
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts

    fresh = [r for r in seen_rows
             if _aware(r.get("last_seen_at")) is not None
             and (now - _aware(r["last_seen_at"])).total_seconds() <= 48 * 3600]
    print(f"total seen rows: {len(seen_rows)}  fresh (<48h): {len(fresh)}")
    for r in fresh[:80]:
        age_m = (now - _aware(r["last_seen_at"])).total_seconds() / 60.0
        print(
            f"  [{r.get('source','?'):>25}] "
            f"{r.get('display_country') or r['country_normalized']:>20} / "
            f"{r.get('display_name') or r['normalized']:<40} "
            f"(age {age_m:.1f}m)"
        )
    if len(fresh) > 80:
        print(f"  ... and {len(fresh) - 80} more")

    print("\n=== Step 3: ranked candidates BEFORE vs AFTER filter ===")
    try:
        from schedule_routes import get_day_schedule
    except Exception as e:
        print(f"schedule module import failed: {e}")
        return 1

    today_iso = datetime.now(timezone.utc).date().isoformat()
    try:
        dto = await get_day_schedule(db, today_iso, engine="standard", app_tz=True)
        # Convert the Pydantic DTO to the plain dict shape rank_candidates expects.
        payload = dto.model_dump() if hasattr(dto, "model_dump") else dto.dict()
    except Exception as e:
        print(f"get_day_schedule failed: {e}")
        return 1

    from autopilot_engine import AutopilotConfig, rank_candidates
    cfg = AutopilotConfig()
    ranked = rank_candidates(payload, cfg)
    before = len(ranked)
    print(f"ranked candidates (pre-filter): {before}")

    try:
        from betway_supported_leagues import get_history, verdict
        # Force fresh history after the touches above.
        from betway_supported_leagues import _cache as _bsl_cache
        _bsl_cache.pop("data", None)
        _bsl_cache["at"] = 0.0
        history = await get_history(db)
        kept, removed = [], {}
        for c in ranked:
            ok, why = verdict(history, c.league, c.country)
            if ok:
                kept.append(c)
            else:
                removed[why] = removed.get(why, 0) + 1
        after = len(kept)
        print(f"ranked candidates (post-filter): {after}  (removed {before - after})")
        print(f"removal reasons: {removed}")
        # Also show which league:country pairs were removed for the
        # "league_not_recently_seen_on_betway" bucket specifically.
        lnrs = []
        for c in ranked:
            ok, why = verdict(history, c.league, c.country)
            if not ok and why == "league_not_recently_seen_on_betway":
                lnrs.append((c.country, c.league))
        if lnrs:
            # Dedupe for readability
            uniq = sorted(set(lnrs))
            print(f"'not recently seen' league:country pairs ({len(uniq)}):")
            for ctry, lg in uniq[:40]:
                print(f"  {ctry!r}  /  {lg!r}")
            if len(uniq) > 40:
                print(f"  ... and {len(uniq) - 40} more")
    except Exception as e:
        print(f"verdict pass failed: {e}")
        return 1

    print("\n=== Done.  NO BETS PLACED. ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
