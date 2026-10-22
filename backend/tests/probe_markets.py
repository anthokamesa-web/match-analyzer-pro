"""Probe what market section headers exist on the Betway event page."""
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _scrub_overlays, _dismiss_promo_dialogs  # noqa: E402
import betway_session  # noqa: E402


async def main():
    username = os.environ["BETWAY_USERNAME"]
    state = betway_session.load_state(username)
    pw, browser, page = await _launch(True, 50, storage_state=state)
    try:
        await page.goto("https://betway.com/g/en-ca/sports/event/17358813",
                        wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3)
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)

        # Scroll to bottom to force lazy-load all market sections
        for i in range(10):
            await page.evaluate("window.scrollBy(0, 1200)")
            await asyncio.sleep(0.4)
        await page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(1)

        # Enumerate headers (every clickable accordion section header)
        headers = await page.evaluate("""() => {
            const out = [];
            const sels = [
                'h2', 'h3',
                '[data-testid*="header" i]',
                '[data-testid*="market" i]',
                '[class*="MarketTitle" i]',
                '[class*="market-title" i]',
                '[class*="MarketHeader" i]',
                '[class*="market-header" i]',
                '[class*="Accordion" i] [role="button"]',
                '[role="tab"]',
                'button[class*="Market" i]',
            ];
            const seen = new Set();
            for (const sel of sels) {
                document.querySelectorAll(sel).forEach(el => {
                    const txt = (el.innerText || el.textContent || '').trim();
                    if (!txt || txt.length > 80) return;
                    const key = sel + ':' + txt;
                    if (seen.has(key)) return;
                    seen.add(key);
                    out.push({ sel, text: txt });
                });
            }
            return out.slice(0, 150);
        }""")
        print("=== Headers / sections found on event page ===")
        for h in headers:
            print(f"  [{h['sel']}] {h['text']!r}")

        # Also enumerate tabs
        tabs = await page.evaluate("""() => {
            const out = [];
            document.querySelectorAll('[role="tab"], [data-testid*="tab" i]').forEach(el => {
                out.push({ text: (el.innerText||'').trim(), selected: el.getAttribute('aria-selected'), testid: el.getAttribute('data-testid') });
            });
            return out.slice(0, 30);
        }""")
        print("=== Tabs ===")
        for t in tabs:
            print(f"  {t}")

        await page.screenshot(path="/app/test_reports/probe_markets.png")
    finally:
        try:
            await browser.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


asyncio.run(main())
