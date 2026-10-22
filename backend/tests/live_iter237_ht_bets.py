"""Iter 237 live validation — one $1 CAD bet per new HT market.

Flow:
  1. Query MongoDB `matches` for status=NS fixtures whose kickoff is
     30 min to 20 h from now.  Priority order: top-5 European leagues +
     UEFA club competitions + MLS + big-league Championships.
  2. For each candidate (budgeted), call `run_betway_parlay(probe_only=True)`
     — this reuses the automation's robust fixture-finder (league hub +
     Betway search + direct event URL cache) and returns the list of
     market-section headers on the event page.
  3. Classify each header against our HT_BTTS / HT_OU_GOALS regex
     patterns.  Print kickoff + headers for every candidate probed.
  4. The first candidate whose event page exposes a native 1st Half
     BTTS section wins HT_BTTS; same for HT Over/Under.
  5. If NO candidate qualifies for either market, STOP and tell the
     user.  No full-time fallback.
  6. Place one $1 CAD bet per qualifying market via run_betway_parlay
     with min_odds/max_odds set wide so the gate runs but doesn't
     reject.  Report kickoff, matched section header, slip odds,
     screenshot.

Autopilot MUST be OFF before running (the script aborts if not).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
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
logger = logging.getLogger("iter237_live")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from betway_automation import run_betway_parlay  # noqa: E402

OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)


# TIER 1: leagues Betway CA reliably covers with HT markets.  Keyed
# by (country, league_name).  Country is tolerated flexibly — the
# critical signal is league name uniqueness.  "Serie A" / "Premier
# League" clash across countries, so we scope them to the right one.
_TIER1_FIXTURES = {
    ("england", "premier league"),
    ("england", "championship"),
    ("spain", "la liga"),
    ("italy", "serie a"),
    ("germany", "bundesliga"),
    ("france", "ligue 1"),
    ("portugal", "primeira liga"),
    ("netherlands", "eredivisie"),
    ("belgium", "jupiler pro league"),
    ("belgium", "pro league"),
    ("scotland", "premiership"),
    ("turkey", "super lig"),
    ("turkey", "süper lig"),
    ("switzerland", "super league"),
    ("austria", "bundesliga"),
    ("usa", "major league soccer"),
    ("usa", "mls"),
    ("mexico", "liga mx"),
    ("argentina", "liga profesional argentina"),
    ("argentina", "primera división"),
    ("brazil", "serie a"),
    ("ukraine", "premier league"),
    ("serbia", "super liga"),
    ("saudi-arabia", "pro league"),
    ("saudi arabia", "pro league"),
    ("world", "uefa champions league"),
    ("world", "uefa europa league"),
    ("world", "uefa europa conference league"),
    ("world", "uefa conference league"),
    ("world", "copa libertadores"),
    ("world", "copa sudamericana"),
    ("world", "conmebol libertadores"),
}
# Fast lookup form
_TIER1_LOOKUP = {(c.lower(), l.lower()) for c, l in _TIER1_FIXTURES}


# Betway CA has no separate 1st Half section — HT markets live as a
# "1st Half" sub-tab inside the FULL-TIME section.  So we probe for the
# FT section header exactly, and additionally confirm that a tab with
# text EXACTLY "1st Half" is present inside that section.
_HT_BTTS_FT_HEADER = "Both Teams To Score"
_HT_OU_FT_HEADER   = "Total Goals"
_HT_SUBTAB_LABEL   = "1st Half"


# ─────────────────────────────────────────────────────────────
# DB candidates
# ─────────────────────────────────────────────────────────────
async def pick_candidates(db) -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc)
    win_start = now + timedelta(minutes=30)
    win_end = now + timedelta(hours=20)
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
        ll, cl = ln.lower(), cn.lower()
        if (cl, ll) not in _TIER1_LOOKUP:
            continue
        out.append({
            "fixture_id": m.get("fixture_id"),
            "home_team": (m.get("home_team") or {}).get("name"),
            "away_team": (m.get("away_team") or {}).get("name"),
            "league": ln,
            "country": cn,
            "kickoff_utc": kt,
        })
    out.sort(key=lambda c: c["kickoff_utc"])  # sooner first
    return out


# ─────────────────────────────────────────────────────────────
# Probe wrapper — delegates to the automation's robust finder
# ─────────────────────────────────────────────────────────────
async def probe_fixture(cand: Dict[str, Any]) -> Dict[str, Any]:
    """Return {event_url, headers, has_ht_btts, has_ht_ou, ht_btts_header,
    ht_ou_header} for a candidate, or an error dict."""
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"
    sel = {
        "match_id": str(cand["fixture_id"]),
        "home_team": cand["home_team"],
        "away_team": cand["away_team"],
        "league": cand["league"],
        "country": cand["country"],
        "market_label": "1X2",  # unused in probe_only, must be a known key
        "pick": "Home",
        "is_live": False,
    }
    try:
        res = await asyncio.wait_for(
            run_betway_parlay(
                username=username,
                password=password,
                stake=1.0,
                selections=[sel],
                headless=True,
                slowmo_ms=50,
                betway_url=betway_url,
                action="place",      # ignored by probe_only
                probe_only=True,
            ),
            timeout=90,
        )
    except asyncio.TimeoutError:
        return {"error": "probe_timeout", "headers": []}
    except Exception as e:
        return {"error": f"probe_crash:{e}", "headers": []}
    probe = res.get("probe") or {}
    headers = probe.get("section_headers") or []
    sections = probe.get("sections") or []
    # Match EXACTLY the FT section header, AND require the "1st Half"
    # sub-tab to be present inside it (per Betway CA's layout).
    def _match_section(target_header: str) -> Optional[str]:
        for s in sections:
            if (s.get("header") or "").strip() == target_header and s.get("has_first_half_tab"):
                return s["header"]
        return None
    ht_btts_header = _match_section(_HT_BTTS_FT_HEADER)
    ht_ou_header   = _match_section(_HT_OU_FT_HEADER)
    return {
        "event_url": probe.get("event_url"),
        "headers": headers,
        "sections": sections,
        "betway_teams": probe.get("betway_teams") or [],
        "ht_btts_header": ht_btts_header,
        "ht_ou_header": ht_ou_header,
        "stage": res.get("stage"),
        "skipped_selections": res.get("skipped_selections"),
    }


# ─────────────────────────────────────────────────────────────
# Placement
# ─────────────────────────────────────────────────────────────
async def place_one(cand: Dict[str, Any], market_label: str, pick: str,
                    matched_header: str,
                    betway_teams: Optional[List[str]] = None,
                    event_url: Optional[str] = None) -> Dict[str, Any]:
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"
    # Prefer the Betway-side team names captured during probe so our
    # strict placement path doesn't trip on suffix drift between our
    # DB label ("Estudiantes L.P.") and Betway's own display name
    # ("Estudiantes de La Plata").
    home = cand["home_team"]
    away = cand["away_team"]
    if betway_teams and len(betway_teams) == 2:
        home, away = betway_teams[0], betway_teams[1]
    sel = {
        "match_id": str(cand["fixture_id"]),
        "home_team": home,
        "away_team": away,
        "league": cand["league"],
        "country": cand["country"],
        "market_label": market_label,
        "pick": pick,
        "is_live": False,
    }
    print(f"\n>>> Placing  market={market_label}  pick={pick}")
    print(f"    fixture : {home} vs {away}  (DB: {cand['home_team']} vs {cand['away_team']})")
    print(f"    league  : {cand['league']} ({cand['country']})")
    print(f"    kickoff : {cand['kickoff_utc'].isoformat()}")
    print(f"    section : {matched_header}")
    print(f"    event   : {event_url}")
    t0 = time.time()
    result = await run_betway_parlay(
        username=username,
        password=password,
        stake=1.0,
        selections=[sel],
        headless=True,
        slowmo_ms=50,
        betway_url=betway_url,
        action="place",
        min_odds=1.05,
        max_odds=15.0,
        expected_event_url=event_url,
    )
    dur = time.time() - t0
    shot = result.pop("screenshot_b64", "") or ""
    shot_path = None
    if shot:
        safe = market_label.replace(" ", "_").replace("/", "")
        shot_path = OUT_DIR / f"iter237_{safe}_{int(time.time())}.png"
        shot_path.write_bytes(base64.b64decode(shot))
    slip = result.get("slip_odds") or {}
    print(f"<<< done in {dur:.1f}s")
    print(f"    stage        = {result.get('stage')}")
    print(f"    success      = {result.get('success')}")
    print(f"    slip combined= {slip.get('combined_decimal')}")
    print(f"    slip legs    = {json.dumps(slip.get('legs'))}")
    print(f"    message      = {result.get('message')}")
    print(f"    screenshot   = {shot_path}")
    return {
        "fixture": f"{cand['home_team']} vs {cand['away_team']}",
        "league": cand["league"],
        "kickoff_utc": cand["kickoff_utc"].isoformat(),
        "market_label": market_label,
        "pick": pick,
        "section_matched": matched_header,
        "stage": result.get("stage"),
        "success": result.get("success"),
        "slip_odds": slip,
        "message": result.get("message"),
        "screenshot": str(shot_path) if shot_path else None,
    }


# ─────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────
async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    ap_cfg = await db.autopilot_config.find_one({}) or {}
    ab_cfg = await db.auto_bet_config.find_one({}) or {}
    if ap_cfg.get("enabled") or ab_cfg.get("enabled"):
        print(f"ABORT: autopilot.enabled={ap_cfg.get('enabled')}, "
              f"auto_bet.enabled={ab_cfg.get('enabled')}.  Disable both.")
        return

    candidates = await pick_candidates(db)
    print(f"[candidates] {len(candidates)} tier-1 fixtures in 30min..20h window")
    for i, c in enumerate(candidates[:30]):
        hrs = (c["kickoff_utc"] - datetime.now(timezone.utc)).total_seconds() / 3600
        print(f"  [{i:>2}] +{hrs:4.1f}h | {c['country']:<12} | {c['league']:<32} | "
              f"{c['home_team']} vs {c['away_team']}")
    if not candidates:
        print("No eligible tier-1 fixtures. STOP (no fallback as instructed).")
        return

    best_btts: Optional[Tuple[Dict[str, Any], str, List[str], str]] = None
    best_ou:   Optional[Tuple[Dict[str, Any], str, List[str], str]] = None
    probes_log: List[Dict[str, Any]] = []
    MAX_PROBES = min(8, len(candidates))

    for i in range(MAX_PROBES):
        cand = candidates[i]
        hrs = (cand["kickoff_utc"] - datetime.now(timezone.utc)).total_seconds() / 3600
        print(f"\n[probe {i+1}/{MAX_PROBES}] +{hrs:.1f}h | {cand['league']} | "
              f"{cand['home_team']} vs {cand['away_team']}")
        probe = await probe_fixture(cand)
        probes_log.append({
            "cand": {
                "home_team": cand["home_team"], "away_team": cand["away_team"],
                "league": cand["league"], "country": cand["country"],
                "kickoff_utc": cand["kickoff_utc"].isoformat(),
            },
            **probe,
        })
        print(f"  kickoff      : {cand['kickoff_utc'].isoformat()}")
        print(f"  event_url    : {probe.get('event_url')}")
        print(f"  stage        : {probe.get('stage')}")
        print(f"  #headers     : {len(probe.get('headers') or [])}")
        print(f"  HT_BTTS hdr  : {probe.get('ht_btts_header')!r}")
        print(f"  HT_OU   hdr  : {probe.get('ht_ou_header')!r}")
        if probe.get("ht_btts_header") and best_btts is None:
            best_btts = (cand, probe["ht_btts_header"], probe.get("betway_teams") or [], probe.get("event_url") or "")
        if probe.get("ht_ou_header") and best_ou is None:
            best_ou = (cand, probe["ht_ou_header"], probe.get("betway_teams") or [], probe.get("event_url") or "")
        if best_btts and best_ou:
            print("[probe] both markets found — stopping probe round early")
            break

    if not best_btts and not best_ou:
        print("\n═══ RESULT ═══")
        print("No tier-1 fixture in the 30min..20h window exposes a native "
              "1st Half BTTS or Half Time Total Goals section on Betway CA. "
              "STOPPING without a fallback as instructed.")
        out = OUT_DIR / f"iter237_probes_{int(time.time())}.json"
        out.write_text(json.dumps({"status": "no_qualifying_fixture",
                                    "probes": probes_log}, indent=2))
        print(f"[report] {out}")
        return

    report: Dict[str, Any] = {"status": "placed", "probes": probes_log,
                               "results": []}
    if best_btts:
        res = await place_one(best_btts[0], "HT BTTS", "Yes", best_btts[1],
                              betway_teams=best_btts[2], event_url=best_btts[3])
        report["results"].append(res)
        await asyncio.sleep(5)
    else:
        print("\n[info] No candidate exposed HT_BTTS — skipping that market "
              "(no fallback).")
        report["results"].append({"market": "HT BTTS", "status": "no_candidate"})
    if best_ou:
        res = await place_one(best_ou[0], "HT O/U 0.5", "Over 0.5", best_ou[1],
                              betway_teams=best_ou[2], event_url=best_ou[3])
        report["results"].append(res)
    else:
        print("\n[info] No candidate exposed HT_OU_GOALS — skipping that "
              "market (no fallback).")
        report["results"].append({"market": "HT O/U 0.5", "status": "no_candidate"})

    out = OUT_DIR / f"iter237_live_report_{int(time.time())}.json"
    out.write_text(json.dumps(report, indent=2, default=str))
    print(f"\n[report] {out}")


if __name__ == "__main__":
    asyncio.run(main())
