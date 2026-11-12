"""
Probe Betway URL patterns to discover where UEFA Nations League / WC-qualifier
style competitions live. Attempts a list of candidate URLs, reports which
return a non-redirect, content-bearing page.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

BACKEND = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND / ".env")
sys.path.insert(0, str(BACKEND))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch  # noqa: E402
import distributed_lock  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402


CANDIDATES = [
    # UEFA Nations League guesses
    "/g/en-ca/sports/grp/soccer/international/uefa-nations-league",
    "/g/en-ca/sports/grp/soccer/international/nations-league",
    "/g/en-ca/sports/grp/soccer/uefa-club-competitions/uefa-nations-league",
    "/g/en-ca/sports/grp/soccer/uefa-club-competitions/nations-league",
    "/g/en-ca/sports/grp/soccer/europe/nations-league",
    "/g/en-ca/sports/grp/soccer/europe/uefa-nations-league",
    # WC / Euro qualifiers (actual probable tourney for Nov 2026)
    "/g/en-ca/sports/grp/soccer/international/european-qualifiers",
    "/g/en-ca/sports/grp/soccer/international/world-cup-qualifiers-europe",
    "/g/en-ca/sports/grp/soccer/international/world-cup-qualifiers",
    "/g/en-ca/sports/grp/soccer/international/wc-qualifiers",
    "/g/en-ca/sports/grp/soccer/international/wc-qualifiers-europe",
    "/g/en-ca/sports/grp/soccer/international/euro-qualifiers",
    "/g/en-ca/sports/grp/soccer/international/uefa-world-cup-qualifiers",
    # Known-working sanity check
    "/g/en-ca/sports/grp/soccer/uefa-club-competitions/champions-league",
]


async def main():
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    distributed_lock.attach_db(db)

    browser, context, page = await _launch(headless=True, slowmo_ms=50)
    try:
        # Warm up: hit the homepage once so cookies/consent settle.
        try:
            await page.goto(betway_url, wait_until="domcontentloaded", timeout=25000)
            await asyncio.sleep(1.2)
        except Exception as e:
            print("[warm] home nav failed:", e)

        for slug in CANDIDATES:
            full = "https://betway.com" + slug
            try:
                resp = await page.goto(full, wait_until="domcontentloaded", timeout=25000)
                status = getattr(resp, "status", None) if resp else None
                await asyncio.sleep(1.2)
                final_url = page.url
                title = await page.title()
                body_len = await page.evaluate("document.body ? (document.body.innerText || '').length : 0")
                # Look for event anchors
                events = await page.evaluate(r"""() => {
                    const sel = ["a[href*='/event/']", "[data-testid*='event']", "[data-testid*='match']"];
                    let n = 0;
                    for (const s of sel) n += document.querySelectorAll(s).length;
                    return n;
                }""")
                redirected = final_url.rstrip("/") != full.rstrip("/")
                print(f"\n[probe] {slug}")
                print(f"   status={status} body_len={body_len} events={events}")
                print(f"   final_url={final_url}")
                print(f"   title={title[:80]!r}")
                print(f"   redirected={redirected}")
            except Exception as e:
                print(f"\n[probe] {slug} -> EXC {e}")
    finally:
        try:
            await context.close()
        except Exception:
            pass
        try:
            await browser.close()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
