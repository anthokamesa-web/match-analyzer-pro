"""
Fixtures sync — populates db.matches for today + tomorrow from API-Sports.
Idempotent (uses fixture_id as upsert key). Replaces missing match-loader.

Iter 112 — every outbound HTTP call to API-Sports is now offloaded to
`asyncio.to_thread` so the synchronous `requests.get` (with up to 20s
timeout) never blocks the FastAPI event loop.  Previously a 7-day sync
running in the background would stall login + slip endpoints for tens
of seconds, producing 502s on the production gateway.
"""

import asyncio
import logging
import requests
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"


def _fetch_fixtures_for_date_sync(api_key: str, date_str: str) -> List[Dict]:
    """Blocking HTTP call — MUST be invoked through `asyncio.to_thread`
    from any async context to keep the event loop responsive."""
    if not api_key:
        return []
    headers = {"x-apisports-key": api_key}
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers=headers,
            params={"date": date_str, "timezone": "UTC"},
            timeout=20,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("errors"):
                logger.error(f"API-Sports errors for {date_str}: {data['errors']}")
                return []
            return data.get("response", [])
        logger.error(f"API-Sports HTTP {r.status_code} for {date_str}")
    except Exception as e:
        logger.error(f"Fixture fetch failed for {date_str}: {e}")
    return []


async def _fetch_fixtures_for_date(api_key: str, date_str: str) -> List[Dict]:
    return await asyncio.to_thread(_fetch_fixtures_for_date_sync, api_key, date_str)


def _fetch_fixture_by_id_sync(api_key: str, fixture_id: int) -> Optional[Dict]:
    """Blocking HTTP call — invoke through `asyncio.to_thread`."""
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"id": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("errors"):
            logger.warning(f"Fixture {fixture_id} errors: {data['errors']}")
            return None
        resp = data.get("response", []) or []
        return resp[0] if resp else None
    except Exception as e:
        logger.error(f"Fixture-by-id fetch failed for {fixture_id}: {e}")
        return None


async def _fetch_fixture_by_id(api_key: str, fixture_id: int) -> Optional[Dict]:
    return await asyncio.to_thread(_fetch_fixture_by_id_sync, api_key, fixture_id)


async def refresh_today_statuses(db, api_key: str) -> Dict:
    """Iter 145ab — Lightweight in-place refresh of live fields
    (status / goals_home / goals_away / ht_home / ht_away) for every
    fixture dated today UTC.  Does NOT delete or insert — only updates
    rows already in `db.matches`.  Designed to run hourly so the
    halftime betslip settle cron grades picks within minutes of HT/FT
    rather than waiting for the once-a-day 00:30 UTC full sync.
    """
    if not api_key:
        return {"refreshed": 0, "skipped": True, "reason": "no API key"}
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return await refresh_statuses_for_date(db, api_key, today, insert_missing=False)


async def refresh_statuses_for_date(
    db, api_key: str, date_str: str, *, insert_missing: bool = False
) -> Dict:
    """Iter 145ah — Generalised refresh for any UTC date.

    `insert_missing=True` rebuilds rows that fixtures_sync wiped from
    `db.matches` (yesterday's data wiped before the today-1 cutoff
    fix landed).  This restores them just enough to let the halftime
    settle cron grade picks against their actual HT scores.
    """
    if not api_key:
        return {"refreshed": 0, "skipped": True, "reason": "no API key"}
    if not date_str:
        return {"refreshed": 0, "skipped": True, "reason": "no date"}
    fx_list = await _fetch_fixtures_for_date(api_key, date_str)
    if not fx_list:
        return {"refreshed": 0, "fetched": 0, "date": date_str}
    refreshed = 0
    inserted = 0
    for fx in fx_list:
        fid = (fx.get("fixture") or {}).get("id")
        if not fid:
            continue
        fixture_block = fx.get("fixture") or {}
        status_block = fixture_block.get("status") or {}
        status = status_block.get("short", "")
        # Iter 270 — Bug fix for "live game stuck" in GOLD engine.
        # Previously we wrote status / goals but NEVER the minute /
        # elapsed field, so the live pill was frozen between the 3-min
        # cron ticks.  API-Sports puts the current in-play minute at
        # `fixture.status.elapsed` (int) and sometimes extras at
        # `fixture.status.extra` — persist both.
        elapsed = status_block.get("elapsed")
        extra = status_block.get("extra")
        goals = fx.get("goals") or {}
        ht = (fx.get("score") or {}).get("halftime") or {}
        update_doc = {
            "status": status,
            "goals_home": goals.get("home"),
            "goals_away": goals.get("away"),
            "ht_home": ht.get("home"),
            "ht_away": ht.get("away"),
            "minute": elapsed,
            "elapsed": elapsed,
            "minute_extra": extra,
        }
        # Strip None values so we don't clobber previously-set fields
        # (e.g. HT scores from a prior tick when the current tick is
        # from a rate-limited response with partial data).
        update_doc = {k: v for k, v in update_doc.items() if v is not None or k in ("goals_home", "goals_away")}
        res = await db.matches.update_one({"fixture_id": fid}, {"$set": update_doc})
        if res.matched_count:
            refreshed += 1
        elif insert_missing:
            doc = _to_match_doc(fx, "past")
            if doc:
                doc.update(update_doc)
                await db.matches.insert_one(doc)
                inserted += 1
    logger.info(
        "[fixtures-refresh] %s: %d updated + %d inserted of %d fetched",
        date_str, refreshed, inserted, len(fx_list),
    )
    return {
        "refreshed": refreshed,
        "inserted": inserted,
        "fetched": len(fx_list),
        "date": date_str,
    }


async def refresh_live_only(db, api_key: str, *, reconcile_stale: bool = True) -> Dict:
    """Iter 270 — Fast live-only refresh (targets `/fixtures?live=all`).

    Used by a 20 s cron so in-play minute + score updates stream to the
    GOLD schedule ~15× more often than the 3-minute `refresh_statuses_
    for_date` sweep.  Cheap on the API budget because `live=all` is a
    single call regardless of how many leagues are running.

    Iter 270c — When `reconcile_stale=True`, ALSO reconciles rows
    stranded in a live status (see Iter 270b).  Because the reconcile
    step issues up to 5 extra API calls, the caller should only enable
    it on the slower cron (every 3-5 minutes), keeping the 20-second
    "live tick" as cheap as one API call.
    """
    if not api_key:
        return {"refreshed": 0, "skipped": True, "reason": "no API key"}
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"live": "all"},
            timeout=15,
        )
        if r.status_code != 200:
            return {"refreshed": 0, "skipped": True,
                    "reason": f"http {r.status_code}"}
        body = r.json() or {}
    except Exception as e:
        return {"refreshed": 0, "skipped": True, "reason": str(e)[:200]}
    fx_list = body.get("response") or []
    live_ids_now: set = set()
    refreshed = 0
    for fx in fx_list:
        fid = (fx.get("fixture") or {}).get("id")
        if not fid:
            continue
        live_ids_now.add(int(fid))
        fixture_block = fx.get("fixture") or {}
        status_block = fixture_block.get("status") or {}
        status = status_block.get("short", "")
        elapsed = status_block.get("elapsed")
        extra = status_block.get("extra")
        goals = fx.get("goals") or {}
        ht = (fx.get("score") or {}).get("halftime") or {}
        update_doc = {
            "status": status,
            "goals_home": goals.get("home"),
            "goals_away": goals.get("away"),
            "ht_home": ht.get("home"),
            "ht_away": ht.get("away"),
            "minute": elapsed,
            "elapsed": elapsed,
            "minute_extra": extra,
        }
        update_doc = {k: v for k, v in update_doc.items() if v is not None or k in ("goals_home", "goals_away")}
        res = await db.matches.update_one({"fixture_id": fid}, {"$set": update_doc})
        if res.matched_count:
            refreshed += 1

    stale_updated = 0
    stuck_fids: List[int] = []
    if reconcile_stale:
        # ─── Iter 270b — reconcile stale rows ──────────────────────
        LIVE_STATUSES = ["1H", "2H", "HT", "ET", "P", "BT", "LIVE", "INT", "SUSP"]
        cursor = db.matches.find(
            {"status": {"$in": LIVE_STATUSES}},
            {"_id": 0, "fixture_id": 1},
        )
        async for m in cursor:
            fid = int(m.get("fixture_id") or 0)
            if fid and fid not in live_ids_now:
                stuck_fids.append(fid)
        if stuck_fids:
            # API-Sports accepts up to ~20 fixture IDs per call.
            BATCH = 20
            for i in range(0, min(len(stuck_fids), 100), BATCH):
                batch = stuck_fids[i:i + BATCH]
                try:
                    rr = requests.get(
                        f"{API_BASE_URL}/fixtures",
                        headers={"x-apisports-key": api_key},
                        params={"ids": "-".join(str(x) for x in batch)},
                        timeout=15,
                    )
                    if rr.status_code != 200:
                        continue
                    for fx in (rr.json() or {}).get("response") or []:
                        fid = (fx.get("fixture") or {}).get("id")
                        if not fid:
                            continue
                        fixture_block = fx.get("fixture") or {}
                        status_block = fixture_block.get("status") or {}
                        status = status_block.get("short", "")
                        goals = fx.get("goals") or {}
                        ht = (fx.get("score") or {}).get("halftime") or {}
                        update_doc = {
                            "status": status,
                            "goals_home": goals.get("home"),
                            "goals_away": goals.get("away"),
                            "ht_home": ht.get("home"),
                            "ht_away": ht.get("away"),
                        }
                        if status in ("FT", "AET", "PEN", "CANC", "PST", "ABD", "AWD", "WO"):
                            update_doc["minute"] = None
                            update_doc["elapsed"] = None
                        update_doc = {k: v for k, v in update_doc.items() if v is not None or k in ("goals_home", "goals_away", "minute", "elapsed")}
                        res = await db.matches.update_one({"fixture_id": int(fid)}, {"$set": update_doc})
                        if res.matched_count:
                            stale_updated += 1
                except Exception as e:
                    logger.debug("[live-refresh] stale reconcile batch failed: %s", e)
                    continue

    return {
        "refreshed": refreshed,
        "fetched": len(fx_list),
        "stale_reconciled": stale_updated,
        "stale_candidates": len(stuck_fids),
    }


def _fetch_league_next_fixtures_sync(api_key: str, league_id: int, next_n: int = 50) -> List[Dict]:
    """Blocking — fetches the next N upcoming fixtures for a single
    league.  Uses API-Sports' `next` parameter which is season-agnostic
    so we don't have to guess the right season year for unfamiliar
    leagues (Iter 145b — cold-start auto-sync)."""
    if not api_key or not league_id:
        return []
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"league": int(league_id), "next": int(next_n)},
            timeout=20,
        )
        if r.status_code != 200:
            logger.warning("league-next fixtures HTTP %s for league=%s", r.status_code, league_id)
            return []
        data = r.json()
        if data.get("errors"):
            logger.warning("league-next fixtures errors league=%s: %s", league_id, data["errors"])
            return []
        return data.get("response", []) or []
    except Exception as exc:
        logger.warning("league-next fixtures fetch failed league=%s: %s", league_id, exc)
        return []


async def _fetch_league_next_fixtures(api_key: str, league_id: int, next_n: int = 50) -> List[Dict]:
    return await asyncio.to_thread(_fetch_league_next_fixtures_sync, api_key, league_id, next_n)


async def sync_league_fixtures(
    db,
    api_key: str,
    league_id: int,
    next_n: int = 50,
) -> Dict:
    """Iter 145b — League-scoped, non-destructive fixture upsert.

    Unlike the bulk `sync_fixtures` (which wipes by date+match_day before
    inserting fresh data), this helper ONLY upserts fixtures for the
    requested league.  Designed for the cold-start auto-sync trigger:
    when a league hits gap_score ≥ 2.0 we fire this to backfill its
    schedule without touching other leagues' data.

    Returns counts so callers can persist a sync-log doc.
    """
    if not api_key or not league_id:
        return {"success": False, "league_id": league_id, "reason": "missing api_key or league_id"}

    fixtures = await _fetch_league_next_fixtures(api_key, league_id, next_n=next_n)
    if not fixtures:
        return {
            "success": False,
            "league_id": league_id,
            "fetched": 0,
            "reason": "API returned 0 fixtures (rate-limited or league has no upcoming games)",
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }

    KEEP_STATUSES = {
        "NS", "TBD", "POSTP",
        "1H", "HT", "2H", "ET", "BT", "P", "LIVE", "INT",
        "FT", "AET", "PEN",
    }

    inserted = 0
    updated = 0
    skipped = 0
    today = datetime.now(timezone.utc).date()

    for fx in fixtures:
        status = fx.get("fixture", {}).get("status", {}).get("short", "")
        if status not in KEEP_STATUSES:
            skipped += 1
            continue
        fx_date = (fx.get("fixture") or {}).get("date", "")
        try:
            d = datetime.fromisoformat(fx_date.replace("Z", "+00:00")).date()
            if d == today:
                label = "today"
            elif d == today + timedelta(days=1):
                label = "tomorrow"
            elif d < today:
                label = "past"
            else:
                label = "future"
        except Exception:
            label = "future"
        doc = _to_match_doc(fx, label)
        if not doc:
            continue
        # Iter 145ay — preserve the existing UUID on update so foreign
        # keys (predictions.match_id, etc.) stay stable.  Only stamp a
        # fresh uuid on insert via $setOnInsert.
        new_id = doc.pop("id", None)
        res = await db.matches.update_one(
            {"fixture_id": doc["fixture_id"]},
            {
                "$set": doc,
                "$setOnInsert": {"id": new_id} if new_id else {},
            },
            upsert=True,
        )
        if res.upserted_id:
            inserted += 1
        else:
            updated += 1

    logger.info(
        "[league-sync] league=%s fetched=%d inserted=%d updated=%d skipped=%d",
        league_id, len(fixtures), inserted, updated, skipped,
    )
    return {
        "success": True,
        "league_id": league_id,
        "fetched": len(fixtures),
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }


def _fetch_league_season_fixtures_sync(api_key: str, league_id: int, season: int) -> List[Dict]:
    """Blocking — fetches ALL fixtures for a (league, season) tuple.

    Iter 262 — used to backfill 1-2 prior seasons per league so the
    prediction engine has a proper `_league_avg_goals` sample size and
    per-team form history that isn't dominated by the current thin
    early-season sample.
    """
    if not api_key or not league_id or not season:
        return []
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"league": int(league_id), "season": int(season)},
            timeout=30,
        )
        if r.status_code != 200:
            logger.warning("league-season fixtures HTTP %s league=%s season=%s",
                            r.status_code, league_id, season)
            return []
        data = r.json()
        if data.get("errors"):
            logger.warning("league-season errors league=%s season=%s: %s",
                            league_id, season, data["errors"])
            return []
        return data.get("response", []) or []
    except Exception as exc:
        logger.warning("league-season fetch failed league=%s season=%s: %s",
                        league_id, season, exc)
        return []


async def _fetch_league_season_fixtures(api_key: str, league_id: int, season: int) -> List[Dict]:
    return await asyncio.to_thread(_fetch_league_season_fixtures_sync, api_key, league_id, season)


async def sync_league_history(
    db,
    api_key: str,
    league_id: int,
    seasons: Optional[List[int]] = None,
) -> Dict:
    """Iter 262 — pull prior-seasons fixtures to grow the historical sample
    used by `_league_avg_goals` and `_team_form`.  Only settled fixtures
    (FT/AET/PEN) are kept.  Idempotent — upserts by fixture_id.
    """
    if not api_key or not league_id:
        return {"success": False, "league_id": league_id, "reason": "missing api_key or league_id"}
    if not seasons:
        now = datetime.now(timezone.utc)
        seasons = [now.year - 1, now.year - 2]
    KEEP_STATUSES = {"FT", "AET", "PEN"}
    total_fetched = 0
    total_inserted = 0
    total_updated = 0
    per_season = {}
    for season in seasons:
        fixtures = await _fetch_league_season_fixtures(api_key, league_id, season)
        inserted = 0
        updated = 0
        for fx in fixtures:
            status = ((fx.get("fixture") or {}).get("status") or {}).get("short", "")
            if status not in KEEP_STATUSES:
                continue
            doc = _to_match_doc(fx, "past")
            if not doc:
                continue
            new_id = doc.pop("id", None)
            res = await db.matches.update_one(
                {"fixture_id": doc["fixture_id"]},
                {"$set": doc, "$setOnInsert": {"id": new_id} if new_id else {}},
                upsert=True,
            )
            if res.upserted_id:
                inserted += 1
            else:
                updated += 1
        per_season[str(season)] = {"fetched": len(fixtures), "inserted": inserted, "updated": updated}
        total_fetched += len(fixtures)
        total_inserted += inserted
        total_updated += updated
    logger.info(
        "[league-history] league=%s seasons=%s fetched=%d inserted=%d updated=%d",
        league_id, seasons, total_fetched, total_inserted, total_updated,
    )
    return {
        "success": True,
        "league_id": league_id,
        "seasons": seasons,
        "fetched": total_fetched,
        "inserted": total_inserted,
        "updated": total_updated,
        "per_season": per_season,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }



async def upsert_match_from_fixture(db, fx: Dict) -> Optional[Dict]:
    """Insert or update a Match doc from an API-Sports fixture object. Returns the stored doc."""
    today = datetime.now(timezone.utc).date()
    fx_date = (fx.get("fixture") or {}).get("date", "")
    try:
        d = datetime.fromisoformat(fx_date.replace("Z", "+00:00")).date()
        if d == today:
            day = "today"
        elif d == today + timedelta(days=1):
            day = "tomorrow"
        elif d < today:
            day = "past"
        else:
            day = "future"
    except Exception:
        day = "today"
    doc = _to_match_doc(fx, day)
    if not doc:
        return None
    existing = await db.matches.find_one({"fixture_id": doc["fixture_id"]}, {"_id": 0})
    if existing:
        # keep stable id from existing record, but coerce to str in case
        # an older row stored an int (Iter 145ay regression guard).
        existing_id = existing.get("id")
        doc["id"] = str(existing_id) if existing_id is not None else doc["id"]
        await db.matches.update_one({"fixture_id": doc["fixture_id"]}, {"$set": doc})
        merged = {**existing, **doc}
        merged.pop("_id", None)
        return merged
    await db.matches.insert_one(doc)
    doc.pop("_id", None)  # strip Mongo-injected _id before returning
    return doc


def _to_match_doc(fx: Dict, match_day: str) -> Optional[Dict]:
    try:
        fixture = fx["fixture"]
        teams = fx["teams"]
        league = fx["league"]
        venue = (fixture.get("venue") or {}).get("name") or "TBD"
        return {
            "id": str(uuid.uuid4()),
            "fixture_id": fixture["id"],
            "date": fixture["date"],
            "timestamp": fixture["timestamp"],
            "match_day": match_day,
            "home_team": {
                "id": teams["home"]["id"],
                "name": teams["home"]["name"],
                "logo": teams["home"].get("logo"),
            },
            "away_team": {
                "id": teams["away"]["id"],
                "name": teams["away"]["name"],
                "logo": teams["away"].get("logo"),
            },
            "league": {
                "id": league["id"],
                "name": league["name"],
                "country": league.get("country") or "World",
                "logo": league.get("logo"),
                "flag": league.get("flag"),
                # Iter 145bn — Preserve round/stage so the World Cup
                # page can split fixtures into Group / R16 / QF / SF /
                # Final tabs.  API-Sports returns strings like "Group A
                # - 1" / "Round of 16" / "Quarter-finals".
                "round": league.get("round"),
                "season": league.get("season"),
            },
            "venue": venue,
            "status": fixture.get("status", {}).get("short", "NS"),
            "goals_home": (fx.get("goals") or {}).get("home"),
            "goals_away": (fx.get("goals") or {}).get("away"),
            # Iter 145w — Persist halftime split so the schedule cards
            # can render the "(HT 0-1)" inline chip without having to
            # hit API-Sports per-fixture.
            "ht_home": ((fx.get("score") or {}).get("halftime") or {}).get("home"),
            "ht_away": ((fx.get("score") or {}).get("halftime") or {}).get("away"),
        }
    except Exception as e:
        logger.error(f"to_match_doc failed: {e}")
        return None


async def sync_fixtures(db, api_key: str, days: int = 2) -> Dict:
    """
    Fetch upcoming fixtures from API-Sports and upsert into db.matches.
    `days` controls how many days ahead from today (default 2 = today + tomorrow).
    days=7 syncs the next week.
    Returns counts. Only keeps fixtures with status NS / TBD / POSTP.
    """
    now_utc = datetime.now(timezone.utc)

    inserted = 0
    updated = 0
    skipped = 0
    per_day_summary = []

    # First, fetch everything. If everything fails, don't wipe existing data.
    # Iter 112 — fetch all days concurrently (gather) since each one is
    # now an awaitable that delegates to a thread pool.  Drops a 7-day
    # sync from ~7×latency serial to ~max(latency) parallel.
    fetched_per_day: List = []
    labels = []
    for offset in range(days):
        if offset == 0:
            labels.append("today")
        elif offset == 1:
            labels.append("tomorrow")
        else:
            labels.append(f"day_{offset}")
    date_strs = [
        (now_utc + timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(days)
    ]
    results = await asyncio.gather(
        *[_fetch_fixtures_for_date(api_key, d) for d in date_strs],
        return_exceptions=True,
    )
    for label, d, res in zip(labels, date_strs, results):
        fx_list = res if isinstance(res, list) else []
        fetched_per_day.append((label, d, fx_list))

    total_fetched = sum(len(fl) for _, _, fl in fetched_per_day)
    if total_fetched == 0:
        logger.warning("Fixture sync fetched 0 matches across all days — skipping delete to preserve existing data")
        return {
            "success": False,
            "reason": "API returned 0 fixtures (likely rate limit). Existing DB data preserved.",
            "days_attempted": days,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }

    # We have data — safe to wipe and rebuild
    # Iter 145aa — preserve yesterday's matches (date >= today-1) so the
    # halftime-betslip settle cron can still grade picks for that day
    # after the UTC midnight rollover.
    # Iter 145ba — retain 90 days of history so the Schedule page can
    # browse past slates with their settled outcomes.  Match docs are
    # tiny (~1 KB each) and a busy day = ~700 fixtures → ~63k docs /
    # ~63 MB at 90d cap — trivial vs the rest of the collection set.
    today = now_utc.strftime("%Y-%m-%d")  # noqa: F841 — kept for possible future use
    cutoff = (now_utc - timedelta(days=90)).strftime("%Y-%m-%d")
    await db.matches.delete_many({"date": {"$lt": cutoff}})
    # NOTE: we no longer wipe by match_day labels here.  The label-based
    # purge wiped "past" rows on every sync — which is exactly the
    # history users want to browse.  Date-based cutoff alone is enough.

    # Iter 97 — accept live + finished statuses so UEFA matches that
    # have already kicked off (1H/HT/2H/ET) or finished (FT/AET/PEN)
    # still surface in /matches and /predictions instead of vanishing.
    KEEP_STATUSES = {
        "NS", "TBD", "POSTP",                     # upcoming / unscheduled
        "1H", "HT", "2H", "ET", "BT", "P", "LIVE", "INT",  # live
        "FT", "AET", "PEN",                       # finished
    }

    for match_day_label, date_str, fx_list in fetched_per_day:
        day_inserted = 0
        for fx in fx_list:
            status = fx.get("fixture", {}).get("status", {}).get("short", "")
            if status not in KEEP_STATUSES:
                skipped += 1
                continue
            doc = _to_match_doc(fx, match_day_label)
            if not doc:
                continue
            # Iter 145ay — preserve UUID on update; only stamp on insert.
            new_id = doc.pop("id", None)
            res = await db.matches.update_one(
                {"fixture_id": doc["fixture_id"]},
                {
                    "$set": doc,
                    "$setOnInsert": {"id": new_id} if new_id else {},
                },
                upsert=True,
            )
            if res.upserted_id:
                inserted += 1
                day_inserted += 1
            else:
                updated += 1
        per_day_summary.append({"day": match_day_label, "date": date_str, "fetched": len(fx_list), "inserted": day_inserted})

    logger.info(f"Fixture sync done. inserted={inserted} updated={updated} skipped={skipped} days={days}")
    return {
        "success": True,
        "days_synced": days,
        "per_day": per_day_summary,
        "total_inserted": inserted,
        "total_updated": updated,
        "skipped_in_play_or_finished": skipped,
        "synced_at": datetime.now(timezone.utc).isoformat(),
    }
