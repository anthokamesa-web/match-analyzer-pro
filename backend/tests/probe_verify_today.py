"""
Verify-only probe (NO real bets placed).

Loads today's picks (the most recent auto_parlay_slip's selections) and
runs run_betway_parlay(action="verify_only") so we can see, per leg:
  * page reached (event URL / current page URL)
  * team names seen on the event page
  * whether it matched
  * the slip odds Betway showed

If no slip exists for today we fall back to a synthetic 2-leg parlay
built from the first two available whitelist entries.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

BACKEND = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND / ".env")
sys.path.insert(0, str(BACKEND))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from datetime import datetime, timezone, timedelta  # noqa: E402

from betway_automation import run_betway_parlay  # noqa: E402
import distributed_lock  # noqa: E402

OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)


def _leg_to_selection(leg: dict) -> dict:
    return {
        "match_id": str(leg.get("match_id") or ""),
        "home_team": leg.get("home_team") or "",
        "away_team": leg.get("away_team") or "",
        "market_label": leg.get("market_label") or "",
        "pick": leg.get("pick") or "",
        "league": leg.get("league") or "",
        "country": leg.get("country") or "",
        "is_live": bool(leg.get("is_live")),
    }


async def _load_today_selections(db) -> list[dict]:
    """Return selections from the most recent auto_parlay_slip (within 36h)."""
    now = datetime.now(timezone.utc)
    cutoff_iso = (now - timedelta(hours=36)).isoformat()
    # auto_parlay_slips.created_at is stored as an ISO-8601 string.
    s = await db.auto_parlay_slips.find_one(
        {"created_at": {"$gte": cutoff_iso}},
        sort=[("created_at", -1)],
    )
    if not s:
        # Fallback: just take the newest one if the filter didn't match.
        s = await db.auto_parlay_slips.find_one({}, sort=[("created_at", -1)])
    if not s:
        return []
    legs = s.get("selections") or s.get("legs") or []
    print(
        f"[probe] using slip {str(s.get('_id'))[:10]} created={s.get('created_at')} "
        f"stage={s.get('stage')!r} legs={len(legs)}"
    )
    return [_leg_to_selection(leg) for leg in legs if leg.get("home_team") and leg.get("away_team")]


async def _synth_from_whitelist(db) -> list[dict]:
    rows = await db.betway_supported_leagues.find(
        {"country": {"$nin": [None, ""]}}
    ).limit(2).to_list(2)
    out = []
    for r in rows:
        out.append({
            "match_id": "",
            "home_team": "Home",
            "away_team": "Away",
            "market_label": "Match Result",
            "pick": "Home",
            "league": r.get("canonical_name") or r.get("name") or "",
            "country": r.get("country") or "",
            "is_live": False,
        })
    return out


async def main():
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    # Required so placement_lock / mongo_lock can take a cross-process lock.
    distributed_lock.attach_db(db)

    selections = await _load_today_selections(db)
    if not selections:
        print("[probe] no slip in last 36h — falling back to synthetic 2-leg parlay from whitelist")
        selections = await _synth_from_whitelist(db)

    print(f"[probe] selections ({len(selections)}):")
    print(json.dumps(selections, indent=2, default=str))

    t0 = time.time()
    result = await run_betway_parlay(
        username=username,
        password=password,
        stake=0.0,              # not used in verify_only
        selections=selections,
        headless=True,
        slowmo_ms=50,
        betway_url=betway_url,
        action="verify_only",   # NO real bet placed
    )
    dur = time.time() - t0
    print(f"[probe] run complete in {dur:.1f}s")

    # Strip screenshot before dumping to stdout, write to file.
    shot = result.pop("screenshot_b64", "") or ""
    shot_path = None
    if shot:
        shot_path = OUT_DIR / f"probe_verify_today_{int(time.time())}.png"
        shot_path.write_bytes(base64.b64decode(shot))
        print(f"[probe] screenshot saved -> {shot_path}")

    # Per-leg breakdown exactly as requested
    print("\n================ PER-LEG REPORT ================")
    placed = result.get("placed_selections") or []
    skipped = result.get("skipped_selections") or []
    skipped_by_pair = {}
    for sk in skipped:
        key = (sk.get("home_team"), sk.get("away_team"))
        skipped_by_pair[key] = sk

    for i, sel in enumerate(selections, start=1):
        home = sel.get("home_team") or ""
        away = sel.get("away_team") or ""
        pair_key = (home, away)
        p = next(
            (pp for pp in placed
             if (pp.get("home_team") == home and pp.get("away_team") == away)),
            None,
        )
        sk = skipped_by_pair.get(pair_key)
        print(f"\nLeg #{i}: {home} vs {away}")
        print(f"  requested market/pick : {sel.get('market_label')!r} / {sel.get('pick')!r}")
        print(f"  league / country      : {sel.get('league')!r} / {sel.get('country')!r}")
        if p:
            print(f"  page reached          : {p.get('event_url') or '—'}")
            seen = (
                p.get("slip_names_after_click")
                or [p.get("clicked_outcome_name"), p.get("clicked_outcome_label")]
            )
            seen = [x for x in (seen or []) if x]
            print(f"  team names / names seen on page: {seen}")
            print(f"  matched?              : YES  (slip count after click = {p.get('slip_count_after_click')})")
            print(f"  clicked outcome       : {p.get('clicked_outcome_name')!r} "
                  f"pos={p.get('clicked_outcome_position')!r} label={p.get('clicked_outcome_label')!r}")
            print(f"  clicked button odds   : {p.get('clicked_button_odds')!r}")
        elif sk:
            print(f"  page reached          : (skipped) reason={sk.get('reason')!r}")
            print(f"  team names seen       : {sk.get('names_seen') or sk.get('slip_state') or '—'}")
            print(f"  matched?              : NO    ({sk.get('reason')})")
            print(f"  detail                : {json.dumps({k:v for k,v in sk.items() if k not in ('slip_state',)}, default=str)[:500]}")
        else:
            print(f"  page reached          : —")
            print(f"  matched?              : UNKNOWN (neither placed nor skipped — run likely aborted before this leg)")

    print("\n================ SLIP ODDS ================")
    slip_odds = result.get("slip_odds") or {}
    print(json.dumps(slip_odds, indent=2, default=str))

    print("\n================ OVERALL RESULT ================")
    print(f"success           : {result.get('success')}")
    print(f"stage             : {result.get('stage')}")
    print(f"message           : {result.get('message')}")
    print(f"skip_reason       : {result.get('skip_reason')}")
    print(f"placed_count      : {len(placed)}")
    print(f"skipped_count     : {len(skipped)}")
    print(f"screenshot        : {shot_path}")
    print(f"timeline (tail)   : {(result.get('timeline') or [])[-10:]}")

    # 2026-11 (speed-instrumentation) — pretty timings table
    timings = result.get("timings") or {}
    print("\n================ TIMINGS (per step) ================")
    print(f"connect        : {timings.get('connect_ms')} ms")
    print(f"session_check  : {timings.get('session_check_ms')} ms")
    for idx, lg in enumerate(timings.get("legs") or []):
        print(f"leg #{idx + 1}:")
        print(f"  league_page   : {lg.get('league_page_ms')} ms")
        print(f"  match_page    : {lg.get('match_page_ms')} ms")
        print(f"  country_menu  : {lg.get('country_menu_ms')} ms")
        print(f"  hub_scroll    : {lg.get('hub_scroll_ms')} ms")
        print(f"  click         : {lg.get('click_ms')} ms  (leg_t0 → outcome clicked)")
        print(f"  slip_settle   : {lg.get('slip_settle_ms')} ms")
        print(f"  leg_total     : {lg.get('leg_total_ms')} ms")
    print(f"stake          : {timings.get('stake_ms')} ms")
    print(f"odds_read      : {timings.get('odds_read_ms')} ms")
    print(f"place          : {timings.get('place_ms')} ms")
    print(f"TOTAL          : {timings.get('total_ms')} ms  (wall-clock in _run)")
    print(f"probe wall-clock: {dur * 1000:.1f} ms  (includes playwright teardown)")

    # Full JSON dump (small) at the end
    dump_path = OUT_DIR / f"probe_verify_today_{int(time.time())}.json"
    dump_path.write_text(json.dumps(result, indent=2, default=str))
    print(f"\n[probe] full result JSON -> {dump_path}")

    return result


if __name__ == "__main__":
    asyncio.run(main())
