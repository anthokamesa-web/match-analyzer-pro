"""Focused Betway probe for CF Montreal vs Nashville SC on 2026-10-24.

Opens the Betway event page, enumerates every market section + whether
each has a `1st Half` sub-tab, says explicitly whether a `1st Half`
tab exists in the Full Time (Both Teams To Score / Total Goals / etc.)
area, then runs ``verify_only`` on JUST that one HT O/U 0.5 leg so the
same code-path that classifies picks is exercised end-to-end.

Places NO bets.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

TARGET_HOME = "cf montreal"
TARGET_AWAY = "nashville sc"
TARGET_MARKET = "HT O/U 0.5"
TARGET_PICK = "Over 0.5"
DEFAULT_DATE = "2026-10-24"


async def _resolve_user(db, user_id):
    from routes.auto_bet_routes import decrypt_pair  # type: ignore

    async for cfg in db.x5_rollover_config.find({}, {"_id": 0}):
        uid = cfg.get("user_id")
        if user_id and uid != user_id:
            continue
        acc = await db.betway_accounts.find_one({"user_id": uid})
        if not acc or not acc.get("betway_url"):
            continue
        try:
            uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
        except Exception:
            continue
        return {"user_id": uid, "username": uname, "password": pwd,
                "betway_url": acc.get("betway_url")}
    return None


async def _find_pick(db, date_iso):
    """Locate CF Montreal vs Nashville SC in the day's x5 snapshot."""
    snap = await db.daily_picks_snapshots.find_one(
        {"date": date_iso, "type": "x5"}, {"_id": 0, "picks": 1}
    )
    for p in (snap or {}).get("picks") or []:
        h = (p.get("home") or "").strip().lower()
        a = (p.get("away") or "").strip().lower()
        if TARGET_HOME in h and TARGET_AWAY in a:
            if (p.get("market_type") or "").lower() == TARGET_MARKET.lower() \
                    and (p.get("prediction") or "").lower() == TARGET_PICK.lower():
                return p
    # Fallback: pick any CF Montreal / Nashville leg if the exact market
    # label drifted in the DB.
    for p in (snap or {}).get("picks") or []:
        h = (p.get("home") or "").strip().lower()
        a = (p.get("away") or "").strip().lower()
        if TARGET_HOME in h and TARGET_AWAY in a:
            return p
    return None


def _print_sections(probe):
    sections = probe.get("sections") or []
    headers = probe.get("section_headers") or []
    print("")
    print("─── Betway market sections for CF Montreal vs Nashville SC ───")
    print(f"  event_url: {probe.get('event_url')}")
    print(f"  teams displayed: {probe.get('betway_teams')}")
    print(f"  total sections visible: {len(sections)}")
    print("")
    for s in sections:
        hdr = s.get("header") or ""
        fh = "✓" if s.get("has_first_half_tab") else "✗"
        ft = "✓" if s.get("has_full_time_tab") else "✗"
        print(f"    [{fh} 1st Half] [{ft} Full Time]  {hdr}")

    # Explicit answer the user asked for.
    ft_sections = [s for s in sections if s.get("header") in {
        "Full Time Result", "Match Result", "Win/Draw/Win",
        "Both Teams To Score", "Total Goals", "Over/Under",
    }]
    any_ft_has_subtab = any(s.get("has_first_half_tab") for s in ft_sections)
    print("")
    if any_ft_has_subtab:
        print(
            "ANSWER: a `1st Half` sub-tab EXISTS inside at least one Full Time "
            "section on this event page."
        )
    else:
        print(
            "ANSWER: NO `1st Half` sub-tab is present inside any Full Time "
            "section on this event page — the HT market is not offered."
        )
    print(f"  (sections checked: "
          f"{[s.get('header') for s in ft_sections] or '[]'})")


async def run(args):
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    date_iso = args.date or DEFAULT_DATE

    print("=" * 90)
    print(f"CF Montreal vs Nashville SC — Betway probe + verify_only ({date_iso})")
    print("=" * 90)

    sel = await _resolve_user(db, args.user_id)
    if not sel:
        print("✗ no suitable user (needs x5_rollover_config + Betway account "
              "with betway_url)")
        return 1
    print(f"▶ user={sel['user_id'][:12]}…  betway_url={sel['betway_url']!r}")

    pick = await _find_pick(db, date_iso)
    if not pick:
        print(f"✗ CF Montreal vs Nashville SC not found in {date_iso} x5 snapshot")
        return 1
    print(f"▶ pick: {pick.get('home')} vs {pick.get('away')} | "
          f"{pick.get('market_type')} → {pick.get('prediction')}  "
          f"| conf={pick.get('confidence')}  ko={pick.get('kickoff_iso')}")

    selection = {
        "match_id": str(pick.get("match_id") or ""),
        "home_team": pick.get("home") or "",
        "away_team": pick.get("away") or "",
        "league": pick.get("league_name"),
        "country": pick.get("league_country"),
        "kickoff_iso": pick.get("kickoff_iso"),
        "market_label": pick.get("market_type") or "",
        "pick": pick.get("prediction") or "",
        "odds": 1.01,
        "confidence": float(pick.get("confidence") or 0.0),
        "is_live": False,
    }

    from betway_automation import run_betway_parlay  # type: ignore

    # 1) probe_only — enumerate sections + sub-tabs on the event page.
    print("")
    print("▶ Phase A: probe_only  (list sections / sub-tabs)…")
    try:
        probe_res = await asyncio.wait_for(
            run_betway_parlay(
                username=sel["username"], password=sel["password"],
                stake=1.0, selections=[selection],
                betway_url=sel["betway_url"],
                action="verify_only",
                probe_only=True,
            ),
            timeout=360,
        )
    except asyncio.TimeoutError:
        print("✗ probe_only timed out after 6 min")
        return 1

    print(f"  stage={probe_res.get('stage')!r}  success={probe_res.get('success')}")
    probe = probe_res.get("probe") or {}
    if probe.get("sections") or probe.get("event_url"):
        _print_sections(probe)
    else:
        print("  (no probe payload returned — raw response below)")
        print(json.dumps(probe_res, indent=2, default=str)[:3000])

    # 2) verify_only — exercise the real HT sub-tab click path.
    print("")
    print("▶ Phase B: verify_only on this single leg…")
    try:
        v_res = await asyncio.wait_for(
            run_betway_parlay(
                username=sel["username"], password=sel["password"],
                stake=1.0, selections=[selection],
                betway_url=sel["betway_url"],
                action="verify_only",
                require_all_legs=False,
            ),
            timeout=360,
        )
    except asyncio.TimeoutError:
        print("✗ verify_only timed out after 6 min")
        return 1

    placed = v_res.get("placed_selections") or []
    skipped = v_res.get("skipped_selections") or []
    print(f"  stage={v_res.get('stage')!r}  placed={len(placed)}  skipped={len(skipped)}")
    if placed:
        for p in placed:
            print(f"  priced leg → slip_combined_american="
                  f"{p.get('slip_combined_american')!r}")
    for sk in skipped:
        print(f"  skipped leg: {sk.get('home_team')} vs {sk.get('away_team')}  "
              f"reason={sk.get('reason')!r}")

    print("")
    print("═" * 90)
    print("── probe + verify_only complete — no stake, no bet. STOP. ──")
    return 0


def main():
    ap = argparse.ArgumentParser(description="CF Montreal vs Nashville SC Betway probe")
    ap.add_argument("--date", default=DEFAULT_DATE, help="YYYY-MM-DD (UTC)")
    ap.add_argument("--user-id", dest="user_id",
                    help="x5 config user_id with Betway account to probe with")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
