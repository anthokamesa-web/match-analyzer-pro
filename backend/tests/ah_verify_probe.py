"""Betway Asian Handicap probe — ticket #AH-verify.

Reports:
  (a) The current placement code already handles Asian Handicap:
      • Market-label map at betway_automation.py L2565  →
        {"Asian Handicap": ["Asian Handicap", "Handicap"]}
      • Button-label generator at betway_automation.py L2723-2731 →
        emits ["<Team> +X.X", "Home +X.X" / "Away +X.X", "+X.X"].

  (b) Opens ONE listed Betway match (Fiorentina vs Atalanta — Serie A)
      and runs TWO phases:

        1. ``probe_only``   → enumerate every market section + sub-tab.
        2. ``verify_only``  → one call per AH line (Home +1.5, Away +1.5,
                              Home -1.5, Away -1.5).  Each call:
                              • Opens the AH section
                              • Clicks the Betway button that corresponds
                                to the pick
                              • Reads the live slip odds via
                                ``_read_slip_odds``
                              • STOPS before Place Bet.
                              Browser is torn down between calls so the
                              slip is clear for the next line.

Safety:
  • ``action='verify_only'`` → no stake field is touched, no Place Bet
    button is pressed.
  • Autopilot + both rollovers remain OFF for the user we probe with.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

# Match to probe.  Fiorentina vs Atalanta is a top-5 Serie A fixture
# that Betway almost always lists with the Asian Handicap market.
FIXTURE_ID = 1550169
PROBE_USER_ID = "401ad45c-786e-4125-9755-396c7d23610b"  # admin — autopilot OFF

# Four AH lines to verify, mirroring the format our picks ship in.
AH_LINES = [
    ("Home +1.5", "Asian Handicap"),
    ("Away +1.5", "Asian Handicap"),
    ("Home -1.5", "Asian Handicap"),
    ("Away -1.5", "Asian Handicap"),
]


async def _resolve_creds(db, user_id: str) -> Optional[Dict[str, Any]]:
    from routes.auto_bet_routes import decrypt_pair  # type: ignore
    acc = await db.betway_accounts.find_one({"user_id": user_id})
    if not acc or not acc.get("betway_url"):
        return None
    try:
        uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
    except Exception as e:
        print(f"✗ decrypt_pair failed: {e}")
        return None
    return {"username": uname, "password": pwd, "betway_url": acc["betway_url"]}


async def _resolve_fixture(db, fixture_id: int) -> Dict[str, Any]:
    m = await db.matches.find_one({"fixture_id": fixture_id}, {"_id": 0})
    if not m:
        raise RuntimeError(f"fixture {fixture_id} not in db.matches")
    lg = m.get("league") or {}
    return {
        "match_id": str(m.get("id") or ""),
        "home_team": (m.get("home_team") or {}).get("name"),
        "away_team": (m.get("away_team") or {}).get("name"),
        "league": lg.get("name"),
        "country": lg.get("country"),
        "kickoff_iso": m.get("date"),
    }


def _make_selection(fx: Dict[str, Any], pick: str, market: str) -> Dict[str, Any]:
    return {
        "match_id": fx["match_id"],
        "home_team": fx["home_team"],
        "away_team": fx["away_team"],
        "league": fx["league"],
        "country": fx["country"],
        "kickoff_iso": fx["kickoff_iso"],
        "market_label": market,
        "pick": pick,
        "odds": 1.01,
        "confidence": 1.0,
        "is_live": False,
    }


async def run():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    print("=" * 100)
    print("Betway Asian Handicap probe — verify-only, no stake, no bet.")
    print("=" * 100)
    print()
    print("── Part 1: static code audit ──")
    print("  • betway_automation.py L2565 — BETWAY_MARKET_LABELS")
    print('      "Asian Handicap": ["Asian Handicap", "Handicap"]')
    print("  • betway_automation.py L2723-2731 — _pick_variants(is_asian)")
    print("      → emits ['<Team> +X.X', '<Home|Away> +X.X', '+X.X']")
    print("  Verdict: placement code DOES handle Asian Handicap today.")
    print()

    creds = await _resolve_creds(db, PROBE_USER_ID)
    if not creds:
        print(f"✗ no Betway credentials for user {PROBE_USER_ID[:12]}")
        return 1
    print(f"▶ probing with user={PROBE_USER_ID[:12]}  betway_url={creds['betway_url']!r}")

    fx = await _resolve_fixture(db, FIXTURE_ID)
    print(f"▶ match: {fx['home_team']} vs {fx['away_team']}  |  "
          f"{fx['country']} / {fx['league']}  |  kickoff={fx['kickoff_iso']}")
    print()

    from betway_automation import run_betway_parlay  # type: ignore

    # ── Phase A: probe_only — enumerate market sections ─────────────
    print("── Part 2a: probe_only — enumerating market sections on the event page ──")
    probe_sel = _make_selection(fx, "Home +1.5", "Asian Handicap")
    probe_res = await asyncio.wait_for(
        run_betway_parlay(
            username=creds["username"], password=creds["password"],
            stake=1.0, selections=[probe_sel],
            betway_url=creds["betway_url"],
            action="verify_only", probe_only=True,
        ),
        timeout=360,
    )
    probe = probe_res.get("probe") or {}
    print(f"  stage={probe_res.get('stage')!r}  success={probe_res.get('success')}")
    print(f"  event_url={probe.get('event_url')!r}")
    headers = probe.get("section_headers") or []
    print(f"  Betway rendered {len(headers)} market sections:")
    for h in headers:
        print(f"    • {h!r}")
    ah_hits = [h for h in headers if "handicap" in h.lower() or "asian" in h.lower()]
    print()
    print(f"  Sections matching 'handicap' / 'asian': {ah_hits or '— none —'}")
    print()

    # ── Phase B: verify_only per line ──────────────────────────────
    print("── Part 2b: verify_only — one slip per AH line, read odds, tear down ──")
    results: List[Dict[str, Any]] = []
    for pick, market in AH_LINES:
        print(f"\n  ▶ Line: {pick}  ({market})")
        sel = _make_selection(fx, pick, market)
        try:
            v = await asyncio.wait_for(
                run_betway_parlay(
                    username=creds["username"], password=creds["password"],
                    stake=1.0, selections=[sel],
                    betway_url=creds["betway_url"],
                    action="verify_only", require_all_legs=False,
                ),
                timeout=360,
            )
        except asyncio.TimeoutError:
            print("    ✗ timed out after 6 min")
            results.append({"pick": pick, "status": "timeout"})
            continue

        placed = v.get("placed_selections") or []
        skipped = v.get("skipped_selections") or []
        stage = v.get("stage")
        msg = v.get("message")
        slip = v.get("slip_odds") or {}
        legs = slip.get("legs") or []
        combined = slip.get("combined_decimal")

        print(f"    stage={stage!r}  placed={len(placed)}  skipped={len(skipped)}  "
              f"combined_decimal={combined}")
        for lg in legs:
            print(f"      slip-leg: text={lg.get('text')!r}  odds_raw={lg.get('odds_raw')}  "
                  f"→ {lg.get('odds_decimal')}")
        for sk in skipped:
            print(f"    skipped: {sk.get('reason')!r}  "
                  f"candidates_on_page={len(sk.get('candidate_games') or [])}")
        if not placed and not legs:
            print(f"    (no priced leg — message: {msg!r})")

        results.append({
            "pick": pick, "market": market,
            "stage": stage,
            "placed_count": len(placed),
            "skipped_count": len(skipped),
            "slip_combined_decimal": combined,
            "slip_legs": legs,
            "skipped_reasons": [s.get("reason") for s in skipped],
            "message": msg,
        })

    # ── Summary table ──────────────────────────────────────────────
    print()
    print("=" * 100)
    print("Summary")
    print("=" * 100)
    print(f"{'Pick':<14} | {'Section':<16} | {'Stage':<22} | {'Slip odds':<14} | {'Note'}")
    print("-" * 100)
    for r in results:
        section = "Asian Handicap" if ah_hits else "— not found —"
        slip = r.get("slip_combined_decimal")
        slip_s = f"{slip:.3f}" if isinstance(slip, (int, float)) else "—"
        note = ""
        if r.get("skipped_reasons"):
            note = r["skipped_reasons"][0] or ""
        elif r.get("placed_count"):
            note = "priced OK"
        else:
            note = (r.get("message") or "")[:50]
        print(f"{r['pick']:<14} | {section:<16} | {str(r.get('stage'))[:22]:<22} | "
              f"{slip_s:<14} | {note}")

    print()
    print("─ probe complete. No stake. No Place Bet pressed. STOP. ─")

    out_path = Path("/tmp/ah_probe_result.json")
    out_path.write_text(json.dumps({
        "fixture": fx,
        "section_headers": headers,
        "ah_sections_found": ah_hits,
        "lines": results,
    }, indent=2, default=str))
    print(f"\nFull JSON: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
