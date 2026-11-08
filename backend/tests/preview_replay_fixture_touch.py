"""Replay the fixture-based last_seen stamping against the persisted
availability cache.  Does NOT re-scrape Betway.  Safe to run anytime
to re-materialise ``source=availability_fixtures`` rows in
``betway_league_last_seen`` after a logic change.
"""
from __future__ import annotations
import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app/backend")

from motor.motor_asyncio import AsyncIOMotorClient  # type: ignore


async def main() -> int:
    url = os.environ.get("MONGO_URL")
    dbn = os.environ.get("DB_NAME")
    client = AsyncIOMotorClient(url)
    db = client[dbn]

    # Wipe prior rows so we test the new logic cleanly.
    r = await db["betway_league_last_seen"].delete_many(
        {"source": "availability_fixtures"})
    print(f"deleted {r.deleted_count} prior availability_fixtures rows")

    # Load cached fixtures (same shape refresh_once produces for
    # ``new_leagues``: {league_key: [cards...]}).
    doc = await db["betway_availability_cache"].find_one({"_id": "latest"})
    if not doc:
        print("no cached availability doc")
        return 1
    leagues = doc.get("leagues") or {}
    non_empty = {k: v for k, v in leagues.items() if v}
    print(f"non-empty leagues in cache: {len(non_empty)}")

    # Reuse the stamping logic by calling the same helpers the inner
    # block uses — but inline (to avoid re-scraping).
    import betway_availability as ba
    ba.attach_db(db)
    import betway_league_last_seen as lls
    from betway_supported_leagues import (
        _load_whitelist, _key as wl_key, _country_key as wl_country_key,
    )
    wl = await _load_whitelist(db)
    wl_by_country = wl.get("by_country") or {}
    wl_intl = wl.get("intl") or {}

    import re
    BETTING_SUFFIX_RE = re.compile(r"\s+betting$", re.IGNORECASE)

    # Import the hard-coded URL map that refresh_once uses so we can
    # extract the country slug from each key.
    from betway_automation import _LEAGUE_URL_MAP

    fx_pairs = []
    seen_keys = set()
    for league_key, cards in non_empty.items():
        clean = BETTING_SUFFIX_RE.sub("", league_key).strip() or league_key
        path = _LEAGUE_URL_MAP.get(league_key) or ""
        m = re.search(r"/grp/soccer/([^/?#]+)/", path or "")
        country_slug = m.group(1) if m else ""

        row = None
        nk = wl_key(clean)
        ck_path = wl_country_key((country_slug or "").replace("-", " "))
        if ck_path and nk:
            row = wl_by_country.get((ck_path, nk))
        if row is None and nk and nk in wl_intl:
            row = wl_intl[nk]

        if row is not None:
            country_out = row.get("country") or ""
            bname = row.get("betway_name") or clean
            candidates = [bname]
            for al in (row.get("app_aliases") or []):
                if al and al not in candidates:
                    candidates.append(al)
            for nm_out in candidates:
                dk = (lls._country_norm(country_out), lls._norm(nm_out))
                if not dk[1] or dk in seen_keys:
                    continue
                seen_keys.add(dk)
                fx_pairs.append((country_out, nm_out))
            continue

        country_out = (country_slug or "").replace("-", " ")
        name_out = clean
        dk = (lls._country_norm(country_out), lls._norm(name_out))
        if not dk[1] or dk in seen_keys:
            continue
        seen_keys.add(dk)
        fx_pairs.append((country_out, name_out))

    print(f"fx_pairs to upsert: {len(fx_pairs)}")
    await lls.touch_many(db, fx_pairs, source="availability_fixtures")

    # Dump the fresh seen set.
    rows = []
    async for d in db["betway_league_last_seen"].find(
        {"source": "availability_fixtures"},
        {"_id": 0, "country_normalized": 1, "normalized": 1,
         "display_country": 1, "display_name": 1, "last_seen_at": 1}
    ).sort("display_country", 1):
        rows.append(d)
    print(f"\nnow seen with source=availability_fixtures: {len(rows)}")
    for r in rows:
        print(
            f"  {r.get('display_country') or r['country_normalized']:>22} / "
            f"{r.get('display_name') or r['normalized']:<42}"
            f"  (norm=({r['country_normalized']}, {r['normalized']}))"
        )

    # Rerun verdict on today's schedule.
    try:
        from schedule_routes import get_day_schedule
    except Exception as e:
        print(f"schedule import failed: {e}")
        return 1
    today = datetime.now(timezone.utc).date().isoformat()
    dto = await get_day_schedule(db, today, engine="standard", app_tz=True)
    payload = dto.model_dump() if hasattr(dto, "model_dump") else dto.dict()
    from autopilot_engine import AutopilotConfig, rank_candidates
    cfg = AutopilotConfig()
    ranked = rank_candidates(payload, cfg)
    before = len(ranked)

    # Flush betway-supported cache so verdict uses the fresh seen set.
    from betway_supported_leagues import _cache as bsl_cache, get_history, verdict
    bsl_cache.pop("data", None)
    bsl_cache["at"] = 0.0
    history = await get_history(db)
    kept, removed, lnrs = [], {}, []
    for c in ranked:
        ok, why = verdict(history, c.league, c.country)
        if ok:
            kept.append(c)
        else:
            removed[why] = removed.get(why, 0) + 1
            if why == "league_not_recently_seen_on_betway":
                lnrs.append((c.country, c.league))
    after = len(kept)
    print(f"\nranked BEFORE betway filter: {before}")
    print(f"ranked AFTER  betway filter: {after}  (removed {before - after})")
    print(f"removal reasons: {removed}")
    if lnrs:
        uniq = sorted(set(lnrs))
        print(
            f"\nleague_not_recently_seen_on_betway unique pairs ({len(uniq)}):"
        )
        for ctry, lg in uniq[:40]:
            print(f"  {ctry!r}  /  {lg!r}")

    print("\n=== DONE.  NO BETS PLACED. ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
