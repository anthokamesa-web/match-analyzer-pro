"""Verify-only probe for the 3-leg slip:
    Lazio-Parma  |  Samsunspor-Amed  |  CF Montreal-Nashville

Captures stdout so we can isolate the `[parlay-verify] odds` log line
and reports whether verify_only passed (stage == 'verified_pre_place').

NO BETS PLACED.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import sys
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

DATE = "2026-10-24"
USER_ID = "24d159c5-23f0-4b77-bab6-e960d5074959"

TARGETS = [
    ("lazio",       "parma"),
    ("samsunspor",  "amed"),
    ("partick",     "stenhousemuir"),
]


async def _resolve_user(db) -> Optional[Dict[str, Any]]:
    from routes.auto_bet_routes import decrypt_pair
    cfg = await db.x5_rollover_config.find_one({"user_id": USER_ID}, {"_id": 0})
    if not cfg:
        return None
    acc = await db.betway_accounts.find_one({"user_id": USER_ID})
    if not acc or not acc.get("betway_url"):
        return None
    uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
    return {"user_id": USER_ID, "username": uname, "password": pwd,
            "betway_url": acc.get("betway_url")}


def _match_pick(picks: List[Dict[str, Any]], hs: str, as_: str) -> Optional[Dict[str, Any]]:
    hs, as_ = hs.lower(), as_.lower()
    for p in picks:
        h = (p.get("home") or "").lower()
        a = (p.get("away") or "").lower()
        if hs in h and as_ in a:
            return p
    return None


def _selection(pick: Dict[str, Any]) -> Dict[str, Any]:
    return {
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


async def run() -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    sel = await _resolve_user(db)
    if not sel:
        print("✗ user lookup failed")
        return 1
    print(f"▶ user={sel['user_id'][:12]}…  date={DATE}")

    snap = await db.daily_picks_snapshots.find_one(
        {"date": DATE, "type": "x5"}, {"_id": 0, "picks": 1}
    )
    picks = (snap or {}).get("picks") or []
    print(f"▶ snapshot picks: {len(picks)}")

    selections: List[Dict[str, Any]] = []
    for hs, as_ in TARGETS:
        p = _match_pick(picks, hs, as_)
        if not p:
            print(f"✗ pick not in snapshot: {hs} vs {as_}")
            return 1
        print(f"  leg: {p.get('home')} vs {p.get('away')}  "
              f"| {p.get('market_type')} → {p.get('prediction')}  "
              f"| conf={p.get('confidence')}  ko={p.get('kickoff_iso')}")
        selections.append(_selection(p))

    from betway_automation import run_betway_parlay

    # Also capture logging so we don't miss [parlay-verify] if it goes
    # to the logger instead of stdout.
    log_buf = io.StringIO()
    log_handler = logging.StreamHandler(log_buf)
    log_handler.setLevel(logging.DEBUG)
    log_handler.setFormatter(logging.Formatter("%(message)s"))
    root_logger = logging.getLogger()
    prev_level = root_logger.level
    root_logger.setLevel(logging.DEBUG)
    root_logger.addHandler(log_handler)

    stdout_buf = io.StringIO()

    class Tee:
        def __init__(self, *streams):
            self.streams = streams

        def write(self, data):
            for s in self.streams:
                try:
                    s.write(data)
                except Exception:
                    pass

        def flush(self):
            for s in self.streams:
                try:
                    s.flush()
                except Exception:
                    pass

    tee = Tee(sys.__stdout__, stdout_buf)

    print("")
    print("▶ running verify_only on the 3-leg slip…")
    try:
        with redirect_stdout(tee):
            res = await asyncio.wait_for(
                run_betway_parlay(
                    username=sel["username"], password=sel["password"],
                    stake=1.0, selections=selections,
                    betway_url=sel["betway_url"],
                    action="verify_only",
                    require_all_legs=False,
                ),
                timeout=600,
            )
    except asyncio.TimeoutError:
        print("✗ verify_only timed out")
        return 1
    finally:
        root_logger.removeHandler(log_handler)
        root_logger.setLevel(prev_level)

    all_output = stdout_buf.getvalue() + "\n" + log_buf.getvalue()
    verify_lines: List[str] = []
    ht_lines: List[str] = []
    click_method_lines: List[str] = []
    slip_state_lines: List[str] = []
    for ln in all_output.splitlines():
        if "[parlay-verify]" in ln or "parlay-verify" in ln:
            verify_lines.append(ln.rstrip())
        if ("1st Half" in ln or "ht-subtab" in ln or "ht_subtab" in ln
                or "HT placement" in ln or "HT section" in ln):
            ht_lines.append(ln.rstrip())
        if "outcome click method" in ln:
            click_method_lines.append(ln.rstrip())
        if "slip-state" in ln or "slip_state" in ln:
            slip_state_lines.append(ln.rstrip())

    print("")
    print("─── '1st Half' / HT sub-tab lines ───")
    if ht_lines:
        for ln in ht_lines:
            print(ln)
    else:
        print("  (none)")

    print("")
    print("─── 'outcome click method' lines ───")
    if click_method_lines:
        for ln in click_method_lines:
            print(ln)
    else:
        print("  (none)")

    print("")
    print("─── 'slip-state' lines ───")
    if slip_state_lines:
        for ln in slip_state_lines:
            print(ln)
    else:
        print("  (none)")

    print("")
    print("─── [parlay-verify] odds lines ───")
    if verify_lines:
        for ln in verify_lines:
            print(ln)
    else:
        print("  (none)")

    print("")
    stage   = res.get("stage")
    placed  = res.get("placed_selections") or []
    skipped = res.get("skipped_selections") or []
    passed  = stage == "verified_pre_place" and bool(placed) and not skipped
    print("─── summary ───")
    print(f"  stage: {stage!r}")
    print(f"  placed_selections: {len(placed)}")
    print(f"  skipped_selections: {len(skipped)}")
    if placed:
        p0 = placed[-1]
        print(f"  slip_combined_american (last leg view): "
              f"{p0.get('slip_combined_american')!r}")
        for p in placed:
            print(f"    priced: {p.get('home_team')} vs {p.get('away_team')} "
                  f"| {p.get('market_label')} → {p.get('pick')} "
                  f"| slip_odds={p.get('slip_combined_american')!r}")
    if skipped:
        for sk in skipped:
            print(f"    skipped: {sk.get('home_team')} vs {sk.get('away_team')}  "
                  f"reason={sk.get('reason')!r}")

    print("")
    print(f"VERIFICATION PASSED: {passed}")
    print("── no bet placed. STOP. ──")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
