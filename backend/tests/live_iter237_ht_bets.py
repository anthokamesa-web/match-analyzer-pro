"""Iter 237 live validation — one $1 CAD bet per new HT market.

Autopilot stays OFF.  This script places ONE real bet via the
Playwright worker (`run_betway_parlay`) and reports:
  * stage reached
  * market section matched (header | subtab | None)
  * slip odds parsed from the Betway rail (decimal + raw)
  * screenshot path
If placement fails or odds reject, no retry — the script stops and
dumps the full trace for the operator to inspect.

Run:
  BET_MARKET=HT_BTTS      python3 tests/live_iter237_ht_bets.py
  BET_MARKET=HT_OU_GOALS  python3 tests/live_iter237_ht_bets.py
"""
import asyncio
import base64
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout, force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import run_betway_parlay  # noqa: E402

OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)


# Keep ONE eligible match here; operator can edit before running.
# Picked a mid-tier UEL fixture: both clubs are definitely on Betway,
# kickoff in ~1h.
BASE_SELECTION = {
    "match_id": "1636235",
    "home_team": "Bournemouth",
    "away_team": "AC Milan",
    "league": "UEFA Europa League",
    "country": "World",
    "is_live": False,
}

MARKETS = {
    "HT_BTTS":     {"market_label": "HT BTTS",   "pick": "Yes"},
    "HT_OU_GOALS": {"market_label": "HT O/U 0.5", "pick": "Over"},
}


async def place_one(market_key: str) -> dict:
    cfg = MARKETS[market_key]
    sel = dict(BASE_SELECTION)
    sel.update(cfg)

    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    print(f"\n=== LIVE {market_key} ===")
    print(f"selection = {json.dumps(sel, indent=2)}")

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
        # Wide band so the odds check runs but does not reject;
        # keeping the gate alive proves the slip-odds reader was
        # exercised live.
        min_odds=1.05,
        max_odds=10.0,
    )
    dur = time.time() - t0

    shot = result.pop("screenshot_b64", "") or ""
    shot_path = None
    if shot:
        shot_path = OUT_DIR / f"iter237_{market_key.lower()}_{int(time.time())}.png"
        shot_path.write_bytes(base64.b64decode(shot))

    slip = result.get("slip_odds") or {}
    skipped = result.get("skipped_selections") or []
    ht_reason = next(
        (s.get("reason") for s in skipped if s.get("ht_section_not_found")),
        None,
    )

    print(f"[{market_key}] duration={dur:.1f}s")
    print(f"[{market_key}] stage        = {result.get('stage')}")
    print(f"[{market_key}] success      = {result.get('success')}")
    print(f"[{market_key}] ht_skip      = {ht_reason}")
    print(f"[{market_key}] slip combined= {slip.get('combined_decimal')}")
    print(f"[{market_key}] slip legs    = {json.dumps(slip.get('legs'), indent=2)}")
    print(f"[{market_key}] message      = {result.get('message')}")
    print(f"[{market_key}] screenshot   = {shot_path}")

    return {
        "market": market_key,
        "stage": result.get("stage"),
        "success": result.get("success"),
        "slip_odds": slip,
        "ht_skip_reason": ht_reason,
        "screenshot": str(shot_path) if shot_path else None,
        "message": result.get("message"),
    }


async def main():
    only = os.environ.get("BET_MARKET")
    report = []
    for m in MARKETS:
        if only and m != only:
            continue
        try:
            res = await place_one(m)
        except Exception as e:
            res = {"market": m, "stage": "crash", "error": str(e)}
            print(f"[{m}] CRASH: {e}")
        report.append(res)
        # Space the runs to avoid Betway rate-limiting.
        await asyncio.sleep(5)

    out_path = OUT_DIR / f"iter237_live_report_{int(time.time())}.json"
    out_path.write_text(json.dumps(report, indent=2, default=str))
    print(f"\nREPORT => {out_path}")


if __name__ == "__main__":
    asyncio.run(main())
