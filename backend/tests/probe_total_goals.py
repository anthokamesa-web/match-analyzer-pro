"""Probe the Betway Total Goals outcome button structure."""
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

        for _ in range(5):
            await page.evaluate("window.scrollBy(0, 1000)")
            await asyncio.sleep(0.3)
        await page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(1)

        # Find the Total Goals section outer HTML (truncated)
        tg_html = await page.evaluate("""() => {
            const sections = document.querySelectorAll('section[data-testid="market-table-section"]');
            for (const s of sections) {
                const title = s.querySelector('[data-testid="table-header-title"]');
                if (title && title.textContent && title.textContent.trim() === 'Total Goals') {
                    return s.outerHTML.slice(0, 12000);
                }
            }
            return null;
        }""")
        print("=== Total Goals section outerHTML (12k) ===")
        print(tg_html)

        # Enumerate every outcome inside that section with text+aria
        rows = await page.evaluate("""() => {
            const sections = document.querySelectorAll('section[data-testid="market-table-section"]');
            for (const s of sections) {
                const title = s.querySelector('[data-testid="table-header-title"]');
                if (title && title.textContent && title.textContent.trim() === 'Total Goals') {
                    const outcomes = s.querySelectorAll('[data-testid="outcome"]');
                    return Array.from(outcomes).map(o => ({
                        text: (o.innerText || o.textContent || '').trim(),
                        aria: o.getAttribute('aria-label'),
                        testid: o.getAttribute('data-testid'),
                        cls: o.className && o.className.slice(0, 100),
                    }));
                }
            }
            return [];
        }""")
        print("=== Total Goals outcome buttons ===")
        for i, r in enumerate(rows):
            print(f"  [{i}] text={r['text']!r} aria={r['aria']!r}")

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
