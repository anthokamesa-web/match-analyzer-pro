"""Run one full hybrid refresh in the preview pod and print the per-source
metrics the user asked for:

  * Calendar source — matches + leagues contributed, non-whitelisted
    events filtered out
  * /all source     — whitelisted leagues seen (FixturesCount > 0) +
    non-whitelisted leagues filtered out
  * Per-league      — leagues scraped this pass, fixtures contributed
  * Full refresh duration
  * Today's 65%+ confidence picks: how many had Betway coverage BEFORE
    vs AFTER this refresh

NO BETS.  Read-only preview script.
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient


def _conf(pred: dict) -> float:
    try:
        return float((pred.get("meta") or {}).get("confidence") or 0.0)
    except Exception:
        return 0.0


async def _snapshot_coverage(db, cutoff_conf: float = 0.65):
    """Load today's QuantumPredictions, filter to 65%+ confidence and
    check each one against the current betway_availability cache."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cursor = db.quantum_predictions.find({}, {"_id": 0})
    all_rows = await cursor.to_list(5000)

    # Also pull matches collection to get kickoff date for each fixture
    fx = {}
    async for m in db.matches.find(
        {"date": {"$regex": f"^{today}"}, "status": "NS"},
        {"_id": 0, "fixture_id": 1, "date": 1, "home_team": 1,
         "away_team": 1, "league": 1},
    ):
        fx[int(m.get("fixture_id") or 0)] = m

    import betway_availability as _ba  # uses in-process cache
    picks_65 = []
    for p in all_rows:
        fid = int(p.get("fixture_id") or 0)
        if fid not in fx:
            continue
        if _conf(p) < cutoff_conf:
            continue
        m = fx[fid]
        home = (m.get("home_team") or {}).get("name") or p.get("home_team")
        away = (m.get("away_team") or {}).get("name") or p.get("away_team")
        league = (m.get("league") or {}).get("name") or p.get("league_name")
        country = (m.get("league") or {}).get("country")
        avail = _ba.is_match_available(
            league_name=league, home_team=home, away_team=away,
            country=country,
        )
        picks_65.append({
            "fixture_id": fid, "home": home, "away": away,
            "league": league, "country": country,
            "confidence": _conf(p), "available": avail,
        })
    passed = [p for p in picks_65 if p["available"] is True]
    unknown = [p for p in picks_65 if p["available"] is None]
    blocked = [p for p in picks_65 if p["available"] is False]
    return {
        "total": len(picks_65),
        "passed": len(passed),
        "unknown": len(unknown),
        "blocked": len(blocked),
        "picks": picks_65,
    }


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    import betway_availability as _ba
    _ba.attach_db(db)
    # Pull persisted cache into the in-process one so BEFORE numbers
    # match the live state.
    await _ba.load_persisted_cache()

    print("=" * 78)
    print("HYBRID BETWAY REFRESH — PREVIEW RUN")
    print("=" * 78)
    print(f"UTC now: {datetime.now(timezone.utc).isoformat()}")

    before = await _snapshot_coverage(db, cutoff_conf=0.65)
    print(f"\nBEFORE refresh — 65%+ confidence picks for today: "
          f"{before['total']}  (available={before['passed']}, "
          f"unknown={before['unknown']}, blocked={before['blocked']})")
    print(f"Cache fixtures total before: "
          f"{sum(len(v) for v in (_ba._CACHE.get('leagues') or {}).values())} "
          f"across {len(_ba._CACHE.get('leagues') or {})} league key(s)")

    # Reset refreshing flag defensively (in case a prior run crashed).
    _ba._CACHE["refreshing"] = False

    print("\nRunning refresh_once() ...")
    t0 = time.monotonic()
    result = await _ba.refresh_once()
    dt = time.monotonic() - t0
    print(f"\nrefresh_once() returned in {dt:.1f}s → keys={type(result).__name__}: "
          f"{list(result.keys())[:6] if isinstance(result, dict) else result}")

    prog = _ba._CACHE.get("pass_progress") or {}
    cal = prog.get("calendar_stats") or {}
    alltab = prog.get("all_tab_stats") or {}

    print("\n" + "-" * 78)
    print("PER-SOURCE CONTRIBUTION")
    print("-" * 78)
    print(f"Source A — Calendar  (/sports/cat/soccer/calendar)")
    print(f"  raw EventSummaries captured : {cal.get('raw_event_count', 0)}")
    print(f"  matches kept (whitelisted)  : {cal.get('whitelisted_event_count', 0)}")
    print(f"  matches filtered out        : {cal.get('filtered_out_event_count', 0)}")
    print(f"  leagues populated           : {cal.get('league_count', 0)}")
    print(f"  took                        : {cal.get('took_s', 0):.1f}s")
    print(f"  error                       : {cal.get('error')}")

    print(f"\nSource B — /all tab  (getCategoryDetails)")
    print(f"  total leagues in feed       : {alltab.get('total_leagues_in_feed', 0)}")
    print(f"  whitelisted leagues seen    : {alltab.get('seen_league_count', 0)}")
    print(f"  leagues filtered out        : {alltab.get('filtered_out_league_count', 0)}")
    print(f"  took                        : {alltab.get('took_s', 0):.1f}s")
    print(f"  error                       : {alltab.get('error')}")

    print(f"\nSource C — Per-league scraper")
    summary = prog.get("summary") or {}
    scr_fixtures = sum(int(v or 0) for v in summary.values())
    scr_leagues = sum(1 for v in summary.values() if (v or 0) > 0)
    print(f"  leagues attempted this pass : {len(summary)}")
    print(f"  leagues with fixtures>0     : {scr_leagues}")
    print(f"  fixtures collected          : {scr_fixtures}")
    print(f"  leagues timed out           : {len(prog.get('not_reached') or set()) + len(_ba._CACHE.get('pass_timeout_leagues') or set())}")
    print(f"  pass_no                     : {prog.get('pass_no')}")

    print(f"\nFull refresh duration: {dt:.1f}s")
    cache_total = sum(len(v) for v in (_ba._CACHE.get("leagues") or {}).values())
    print(f"Cache total AFTER refresh: {cache_total} fixtures across "
          f"{len(_ba._CACHE.get('leagues') or {})} league key(s)")

    after = await _snapshot_coverage(db, cutoff_conf=0.65)
    print("\n" + "-" * 78)
    print("TODAY'S 65%+ CONFIDENCE PICKS — BEFORE vs AFTER")
    print("-" * 78)
    print(f"{'':<10} {'total':>6} {'available':>10} {'unknown':>8} {'blocked':>8}")
    print(f"{'BEFORE':<10} {before['total']:>6} {before['passed']:>10} "
          f"{before['unknown']:>8} {before['blocked']:>8}")
    print(f"{'AFTER':<10} {after['total']:>6} {after['passed']:>10} "
          f"{after['unknown']:>8} {after['blocked']:>8}")
    delta_avail = after["passed"] - before["passed"]
    print(f"\nΔ available (65%+ passes): {delta_avail:+d}")

    # Show the picks that changed status
    before_by_fid = {p["fixture_id"]: p for p in before["picks"]}
    newly_available = [
        p for p in after["picks"]
        if p["available"] is True
        and (before_by_fid.get(p["fixture_id"]) or {}).get("available") is not True
    ]
    newly_blocked = [
        p for p in after["picks"]
        if p["available"] is False
        and (before_by_fid.get(p["fixture_id"]) or {}).get("available") is False
        is False  # noqa
    ]
    newly_unavailable = [
        p for p in after["picks"]
        if p["available"] is not True
        and (before_by_fid.get(p["fixture_id"]) or {}).get("available") is True
    ]
    if newly_available:
        print(f"\nPicks that gained Betway coverage ({len(newly_available)}):")
        for p in newly_available[:20]:
            print(f"  + {p['home']} vs {p['away']}  ({p['league']}) "
                  f"conf={p['confidence']*100:.1f}%")
    if newly_unavailable:
        print(f"\nPicks that LOST Betway coverage ({len(newly_unavailable)}):")
        for p in newly_unavailable[:20]:
            print(f"  - {p['home']} vs {p['away']}  ({p['league']}) "
                  f"conf={p['confidence']*100:.1f}%")

    print("\nDone.  No bets placed.")


if __name__ == "__main__":
    asyncio.run(main())
