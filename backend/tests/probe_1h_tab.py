"""Probe the exact DOM of the 1st Half sub-tab inside Total Goals."""
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _scrub_overlays, _dismiss_promo_dialogs  # noqa: E402
import betway_session  # noqa: E402


async def main():
    username = os.environ["BETWAY_USERNAME"]
    state = betway_session.load_state(username)
    pw, browser, page = await _launch(True, 50, storage_state=state)
    try:
        await page.goto("https://betway.com/g/en-ca/sports/event/17359216",
                        wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2.5)
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)
        for _ in range(8):
            await page.evaluate("window.scrollBy(0, 1200)")
            await asyncio.sleep(0.25)
        await page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(0.4)

        # Expand Total Goals section
        hdr = page.locator("section[data-testid='market-table-section']").filter(
            has=page.locator("[data-testid='table-header-title']").filter(has_text="Total Goals")
        ).first
        hdr_cnt = await hdr.count()
        print(f"Total Goals section count: {hdr_cnt}")
        if hdr_cnt:
            try:
                await hdr.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            # Dump the top portion of the section HTML (including any tab bar)
            raw = await hdr.evaluate("(el) => el.outerHTML.slice(0, 12000)")
            print("--- SECTION HTML (first 12k) ---")
            print(raw)
            # Enumerate every text='1st Half' element inside
            tabs = await hdr.evaluate(
                """(el) => {
                    const out = [];
                    el.querySelectorAll('*').forEach(n => {
                        const t = (n.innerText || n.textContent || '').trim();
                        if (t === '1st Half') {
                            out.push({
                                tag: n.tagName,
                                cls: (n.className || '').slice(0,200),
                                aria_selected: n.getAttribute('aria-selected'),
                                role: n.getAttribute('role'),
                                testid: n.getAttribute('data-testid'),
                                parent_tag: n.parentElement && n.parentElement.tagName,
                                parent_cls: n.parentElement && (n.parentElement.className||'').slice(0,200),
                            });
                        }
                    });
                    return out;
                }"""
            )
            print("--- '1st Half' candidates ---")
            print(json.dumps(tabs, indent=2))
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
