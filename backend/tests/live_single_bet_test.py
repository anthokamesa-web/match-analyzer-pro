"""
Live single-bet validation test.

GOAL: Place ONE real $1 CAD bet on Betway using the Playwright automation
to validate the full placement flow end-to-end.

- Autopilot is OFF (verified via API before running).
- Match: Bournemouth vs AC Milan, UEFA Europa League, 2026-10-22 19:00 UTC.
- Market: Total Goals / Over 2.5.
- Stake: 1 CAD.
- Action: place (real money).

Reports:
- stage, bet_id, booking_code, screenshot path, log tail on failure.
"""
import asyncio
import base64
import json
import logging
import os
import sys
import time
from pathlib import Path

# Load env
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Enable DEBUG logging to see the full navigation + card-finder trace
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
# Playwright itself is noisy — keep that at WARNING
logging.getLogger("playwright").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)

from betway_automation import run_betway_parlay  # noqa: E402

OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)


async def main():
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    selection = {
        "match_id": "1636235",
        "home_team": "Bournemouth",
        "away_team": "AC Milan",
        "market_label": "Over/Under 2.5 Goals",
        "pick": "Over 2.5",
        "league": "UEFA Europa League",
        "country": "World",
        "is_live": False,
    }

    print(f"[test] starting live single-bet placement at {time.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    print(f"[test] betway_url={betway_url}")
    print(f"[test] username={username[:2]}***{username[-1:]}")
    print(f"[test] selection={json.dumps(selection, indent=2)}")

    t0 = time.time()
    result = await run_betway_parlay(
        username=username,
        password=password,
        stake=1.0,
        selections=[selection],
        headless=True,
        slowmo_ms=50,
        betway_url=betway_url,
        action="place",
    )
    dur = time.time() - t0
    print(f"[test] run complete in {dur:.1f}s")

    # Save screenshot
    shot = result.pop("screenshot_b64", "") or ""
    shot_path = None
    if shot:
        shot_path = OUT_DIR / f"live_single_bet_{int(time.time())}.png"
        shot_path.write_bytes(base64.b64decode(shot))
        print(f"[test] screenshot saved -> {shot_path}")

    print("[test] result:")
    print(json.dumps(result, indent=2, default=str))

    # Minimal summary
    print("\n=== SUMMARY ===")
    print(f"success     : {result.get('success')}")
    print(f"stage       : {result.get('stage')}")
    print(f"bet_id      : {result.get('bet_id')}")
    print(f"booking_code: {result.get('booking_code')}")
    print(f"message     : {result.get('message')}")
    print(f"skipped     : {result.get('skipped_selections')}")
    print(f"screenshot  : {shot_path}")
    return result


if __name__ == "__main__":
    asyncio.run(main())
