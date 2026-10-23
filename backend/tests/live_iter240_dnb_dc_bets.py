"""Iter 240 live validation — one $1 CAD bet for Draw No Bet, one for Double Chance.

Autopilot MUST be OFF (script aborts if not).

Flow (same bones as iter239 harness):
  1. Query Mongo `matches` for status=NS fixtures 30 min..20 h out.
  2. Filter via the app's canonical `is_league_betway_eligible`.
  3. Probe each candidate with `run_betway_parlay(probe_only=True)`
     to confirm the Betway event page exposes the TWO required
     sections — "Draw No Bet" and "Double Chance" — AND captures
     Betway's displayed team names (so DNB/DC outcome buttons that
     use team names can be matched).
  4. First candidate exposing BOTH sections is used for the two
     placements; otherwise fall through to one-each.  Never fall
     back to a different market when a section/button isn't found —
     skip the leg with the automation's `*_not_found` reason.
  5. Place $1 Draw No Bet / Home, then $1 Double Chance / 1X.
  6. Print section, exact button clicked, slip odds, screenshot.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout, force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)
logger = logging.getLogger("iter240_live")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from betway_automation import run_betway_parlay  # noqa: E402
from betway_league_filter import is_league_betway_eligible  # noqa: E402

OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)

_DNB_HEADER = "Draw No Bet"
_DC_HEADER  = "Double Chance"


async def pick_candidates(db) -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)
    win_start = now + timedelta(minutes=30)
    win_end   = now + timedelta(hours=20)
    cursor = db.matches.find({
        "status": "NS",
        "date": {"$gte": now.isoformat(), "$lte": win_end.isoformat()},
    })
    out: List[Dict[str, Any]] = []
    async for m in cursor:
        try:
            kt = datetime.fromisoformat(m["date"].replace("Z", "+00:00"))
        except Exception:
            continue
        if kt < win_start or kt > win_end:
            continue
        ln = ((m.get("league") or {}).get("name") or "").strip()
        cn = ((m.get("league") or {}).get("country") or "").strip()
        if not is_league_betway_eligible(ln, cn):
            continue
        out.append({
            "fixture_id": m.get("fixture_id"),
            "home_team":  (m.get("home_team") or {}).get("name"),
            "away_team":  (m.get("away_team") or {}).get("name"),
            "league": ln, "country": cn,
            "kickoff_utc": kt,
        })
    out.sort(key=lambda c: c["kickoff_utc"])
    return out


async def probe_fixture(cand: Dict[str, Any]) -> Dict[str, Any]:
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"
    sel = {
        "match_id": str(cand["fixture_id"]),
        "home_team": cand["home_team"], "away_team": cand["away_team"],
        "league": cand["league"],       "country": cand["country"],
        "market_label": "1X2", "pick": "Home", "is_live": False,
    }
    try:
        res = await asyncio.wait_for(
            run_betway_parlay(
                username=username, password=password,
                stake=1.0, selections=[sel],
                headless=True, slowmo_ms=50,
                betway_url=betway_url, action="place",
                probe_only=True,
            ),
            timeout=90,
        )
    except asyncio.TimeoutError:
        return {"error": "probe_timeout"}
    except Exception as e:
        return {"error": f"probe_crash:{e}"}
    probe = res.get("probe") or {}
    sections = probe.get("sections") or []
    headers = [s.get("header") for s in sections]
    return {
        "event_url": probe.get("event_url"),
        "headers": headers,
        "betway_teams": probe.get("betway_teams") or [],
        "has_dnb": _DNB_HEADER in headers,
        "has_dc":  _DC_HEADER  in headers,
        "stage": res.get("stage"),
    }


async def place_one(cand: Dict[str, Any], market_label: str, pick: str,
                    expected_section: str, event_url: str,
                    betway_teams: List[str]) -> Dict[str, Any]:
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"
    home, away = cand["home_team"], cand["away_team"]
    if betway_teams and len(betway_teams) == 2:
        home, away = betway_teams[0], betway_teams[1]
    sel = {
        "match_id": str(cand["fixture_id"]),
        "home_team": home, "away_team": away,
        "league": cand["league"], "country": cand["country"],
        "market_label": market_label, "pick": pick, "is_live": False,
    }
    print(f"\n>>> Placing  market={market_label}  pick={pick}")
    print(f"    fixture : {home} vs {away}")
    print(f"    league  : {cand['league']} ({cand['country']})")
    print(f"    kickoff : {cand['kickoff_utc'].isoformat()}")
    print(f"    section : {expected_section}  (strict ^exact^)")
    print(f"    event   : {event_url}")
    t0 = time.time()
    result = await run_betway_parlay(
        username=username, password=password,
        stake=1.0, selections=[sel],
        headless=True, slowmo_ms=50,
        betway_url=betway_url, action="place",
        min_odds=1.05, max_odds=15.0,
        expected_event_url=event_url,
    )
    dur = time.time() - t0
    shot = result.pop("screenshot_b64", "") or ""
    shot_path = None
    if shot:
        safe = market_label.replace(" ", "_").replace("/", "_").replace("(", "").replace(")", "")
        shot_path = OUT_DIR / f"iter240_{safe}_{int(time.time())}.png"
        shot_path.write_bytes(base64.b64decode(shot))
    slip = result.get("slip_odds") or {}
    skipped = result.get("skipped_selections") or []
    print(f"<<< done in {dur:.1f}s")
    print(f"    stage         = {result.get('stage')}")
    print(f"    success       = {result.get('success')}")
    print(f"    slip combined = {slip.get('combined_decimal')}")
    print(f"    slip legs     = {json.dumps(slip.get('legs'))}")
    print(f"    skipped       = {json.dumps(skipped)}")
    print(f"    message       = {result.get('message')}")
    print(f"    screenshot    = {shot_path}")
    return {
        "fixture": f"{home} vs {away}",
        "league": cand["league"],
        "kickoff_utc": cand["kickoff_utc"].isoformat(),
        "market_label": market_label, "pick": pick,
        "expected_section": expected_section,
        "stage": result.get("stage"),
        "success": result.get("success"),
        "slip_odds": slip,
        "skipped": skipped,
        "message": result.get("message"),
        "screenshot": str(shot_path) if shot_path else None,
    }


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    ap = await db.autopilot_config.find_one({}) or {}
    ab = await db.auto_bet_config.find_one({}) or {}
    if ap.get("enabled") or ab.get("enabled"):
        print(f"ABORT: autopilot.enabled={ap.get('enabled')}, "
              f"auto_bet.enabled={ab.get('enabled')}.")
        return

    candidates = await pick_candidates(db)
    print(f"[candidates] {len(candidates)} Betway-eligible fixtures in 30min..20h")
    if not candidates:
        print("No eligible fixtures. STOP.")
        return
    for i, c in enumerate(candidates[:20]):
        hrs = (c["kickoff_utc"] - datetime.now(timezone.utc)).total_seconds() / 3600
        print(f"  [{i:>2}] +{hrs:4.1f}h | {c['country']:<12} | {c['league']:<40} | "
              f"{c['home_team']} vs {c['away_team']}")

    best_dnb: Optional[Tuple[Dict[str, Any], str, List[str]]] = None
    best_dc:  Optional[Tuple[Dict[str, Any], str, List[str]]] = None
    probes_log: List[Dict[str, Any]] = []
    MAX = min(8, len(candidates))

    for i in range(MAX):
        cand = candidates[i]
        hrs = (cand["kickoff_utc"] - datetime.now(timezone.utc)).total_seconds() / 3600
        print(f"\n[probe {i+1}/{MAX}] +{hrs:.1f}h | {cand['league']} | "
              f"{cand['home_team']} vs {cand['away_team']}")
        probe = await probe_fixture(cand)
        probes_log.append({
            "cand": {"home": cand["home_team"], "away": cand["away_team"],
                     "league": cand["league"], "country": cand["country"],
                     "kickoff_utc": cand["kickoff_utc"].isoformat()},
            **probe,
        })
        print(f"  event_url : {probe.get('event_url')}")
        print(f"  headers   : {probe.get('headers')}")
        print(f"  has_dnb   : {probe.get('has_dnb')}")
        print(f"  has_dc    : {probe.get('has_dc')}")
        print(f"  bw_teams  : {probe.get('betway_teams')}")
        bw_teams = probe.get("betway_teams") or []
        event_url = probe.get("event_url") or ""
        if probe.get("has_dnb") and best_dnb is None:
            best_dnb = (cand, event_url, bw_teams)
        if probe.get("has_dc") and best_dc is None:
            best_dc  = (cand, event_url, bw_teams)
        if best_dnb and best_dc:
            print("[probe] both markets found — stopping probe early.")
            break

    report = {"status": "placed", "probes": probes_log, "results": []}
    if best_dnb:
        res = await place_one(best_dnb[0], "Draw No Bet (DNB)", "Home",
                              expected_section=_DNB_HEADER,
                              event_url=best_dnb[1], betway_teams=best_dnb[2])
        report["results"].append(res)
        await asyncio.sleep(5)
    else:
        print("\n[info] No candidate exposed 'Draw No Bet' — skipping that "
              "market (no fallback).")
        report["results"].append({"market": "Draw No Bet (DNB)", "status": "no_candidate"})

    if best_dc:
        res = await place_one(best_dc[0], "Double Chance", "1X",
                              expected_section=_DC_HEADER,
                              event_url=best_dc[1], betway_teams=best_dc[2])
        report["results"].append(res)
    else:
        print("\n[info] No candidate exposed 'Double Chance' — skipping that "
              "market (no fallback).")
        report["results"].append({"market": "Double Chance", "status": "no_candidate"})

    out = OUT_DIR / f"iter240_live_report_{int(time.time())}.json"
    out.write_text(json.dumps(report, indent=2, default=str))
    print(f"\n[report] {out}")


if __name__ == "__main__":
    asyncio.run(main())
