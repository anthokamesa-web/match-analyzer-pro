"""
Verify-only probe (NO real bets placed) — custom selections.

Runs against 3 explicit picks whose kickoffs are >= 1h from now and
whose leagues are known to be in the Betway supported-leagues whitelist.

Prints, per leg:
    * page reached (event URL / current page URL)
    * team names seen on the event page
    * matched?
    * slip odds read
And the full timings table (per step + total).

Place NO bets.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

BACKEND = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND / ".env")
sys.path.insert(0, str(BACKEND))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)

from betway_automation import run_betway_parlay  # noqa: E402
import distributed_lock  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402


OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)


# Hand-picked, strictly from today's daily_slip (2026-11-12 UTC) picks whose
# kickoff is >= 1h from now and which are the highest-visibility European
# qualifier fixtures (tomorrow 19:45 UTC).  The verify-only run will tell us
# exactly whether Betway lists them yet.
SELECTIONS = [
    {
        "match_id": "scotland-fyr-macedonia",
        "home_team": "Scotland",
        "away_team": "FYR Macedonia",
        "market_label": "Over/Under 1.5",
        "pick": "Over",
        "league": "UEFA Nations League",
        "country": "World",
        "is_live": False,
    },
    {
        "match_id": "serbia-germany",
        "home_team": "Serbia",
        "away_team": "Germany",
        "market_label": "Over/Under 1.5",
        "pick": "Over",
        "league": "UEFA Nations League",
        "country": "World",
        "is_live": False,
    },
    {
        "match_id": "slovakia-faroe-islands",
        "home_team": "Slovakia",
        "away_team": "Faroe Islands",
        "market_label": "Over/Under 1.5",
        "pick": "Over",
        "league": "UEFA Nations League",
        "country": "World",
        "is_live": False,
    },
]


async def main():
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    distributed_lock.attach_db(db)

    now = datetime.now(timezone.utc)
    print(f"[probe] now_utc={now.isoformat()}")
    print(f"[probe] selections ({len(SELECTIONS)}):")
    print(json.dumps(SELECTIONS, indent=2))

    t0 = time.time()
    result = await run_betway_parlay(
        username=username,
        password=password,
        stake=0.0,
        selections=SELECTIONS,
        headless=True,
        slowmo_ms=50,
        betway_url=betway_url,
        action="verify_only",
    )
    dur = time.time() - t0
    print(f"[probe] run complete in {dur:.1f}s")

    # Strip screenshot, write it.
    shot = result.pop("screenshot_b64", "") or ""
    shot_path = None
    if shot:
        shot_path = OUT_DIR / f"probe_verify_custom_{int(time.time())}.png"
        shot_path.write_bytes(base64.b64decode(shot))
        print(f"[probe] screenshot saved -> {shot_path}")

    placed = result.get("placed_selections") or []
    skipped = result.get("skipped_selections") or []
    skipped_by_pair = {(sk.get("home_team"), sk.get("away_team")): sk for sk in skipped}

    print("\n================ PER-LEG REPORT ================")
    all_reached_match_page = True
    all_odds_read = True

    for i, sel in enumerate(SELECTIONS, start=1):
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
            print(f"  team names seen       : {seen}")
            print(f"  matched?              : YES  (slip count after click = {p.get('slip_count_after_click')})")
            print(f"  clicked outcome       : {p.get('clicked_outcome_name')!r} pos={p.get('clicked_outcome_position')!r} label={p.get('clicked_outcome_label')!r}")
            print(f"  clicked button odds   : {p.get('clicked_button_odds')!r}")
        elif sk:
            all_reached_match_page = False
            print(f"  page reached          : (skipped) reason={sk.get('reason')!r}")
            print(f"  team names seen       : {sk.get('names_seen') or sk.get('slip_state') or '—'}")
            print(f"  matched?              : NO    ({sk.get('reason')})")
            cg = sk.get("candidate_games") or []
            if cg:
                print(f"  first 5 candidate games on calendar: {[(g.get('start'), g.get('home'), 'vs', g.get('away')) for g in cg[:5]]}")
        else:
            all_reached_match_page = False
            print(f"  page reached          : —")
            print(f"  matched?              : UNKNOWN (neither placed nor skipped)")

    slip_odds = result.get("slip_odds") or {}
    print("\n================ SLIP ODDS ================")
    print(json.dumps(slip_odds, indent=2, default=str))
    # 2026-11 — the slip reader returns `combined_decimal` (and
    # `method`/`legs`).  Treat the odds as "read" when either the
    # Betway slip DOM gave us a combined price OR the verify_only
    # per-leg product fallback populated one.
    _cd = slip_odds.get("combined_decimal")
    try:
        _cd_ok = _cd is not None and float(_cd) > 1.0
    except (TypeError, ValueError):
        _cd_ok = False
    if not _cd_ok:
        all_odds_read = False

    print("\n================ OVERALL RESULT ================")
    print(f"success           : {result.get('success')}")
    print(f"stage             : {result.get('stage')}")
    print(f"message           : {result.get('message')}")
    print(f"skip_reason       : {result.get('skip_reason')}")
    print(f"placed_count      : {len(placed)}")
    print(f"skipped_count     : {len(skipped)}")
    print(f"screenshot        : {shot_path}")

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
        print(f"  click         : {lg.get('click_ms')} ms")
        print(f"  slip_settle   : {lg.get('slip_settle_ms')} ms")
        print(f"  leg_total     : {lg.get('leg_total_ms')} ms")
    print(f"stake          : {timings.get('stake_ms')} ms")
    print(f"odds_read      : {timings.get('odds_read_ms')} ms")
    print(f"place          : {timings.get('place_ms')} ms")
    print(f"TOTAL          : {timings.get('total_ms')} ms")
    print(f"probe wall-clock: {dur * 1000:.1f} ms")

    dump_path = OUT_DIR / f"probe_verify_custom_{int(time.time())}.json"
    dump_path.write_text(json.dumps(result, indent=2, default=str))
    print(f"\n[probe] full result JSON -> {dump_path}")

    print("\n================ PUBLISH DECISION ================")
    print(f"all_reached_match_page : {all_reached_match_page}")
    print(f"all_odds_read          : {all_odds_read}")
    if all_reached_match_page and all_odds_read:
        print("DECISION               : PUBLISH (all legs reached match page + slip odds were read)")
    else:
        print("DECISION               : STOP (not every leg reached its match page, or odds were not read)")

    return result


if __name__ == "__main__":
    asyncio.run(main())
