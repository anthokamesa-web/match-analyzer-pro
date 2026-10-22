"""Isolate: does REAL page.keyboard.press after wager-field click update the value?"""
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
        await page.goto("https://betway.com/g/en-ca/sports/event/17358813", wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(3)
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)
        await page.locator("[data-testid='outcome']").first.click(timeout=5000)
        print("[probe] clicked outcome")
        await asyncio.sleep(3)
        await _scrub_overlays(page)

        # Attach a global diagnostic — log every keydown
        await page.evaluate("""() => {
            window.__kbdLog = [];
            document.addEventListener('keydown', (e) => {
                window.__kbdLog.push({
                    key: e.key, keyCode: e.keyCode, target: e.target.tagName + ':' + (e.target.getAttribute && e.target.getAttribute('data-testid')),
                    isTrusted: e.isTrusted, defaultPrevented: e.defaultPrevented,
                });
            }, true);
        }""")

        # Click wager-field by first removing the Quick Bet overlay backdrop
        await page.evaluate("""() => {
            document.querySelectorAll('[class*="backdrop-blur"]').forEach(e => {
                try { e.remove(); } catch (_) {}
            });
            document.querySelectorAll('[class*="OverlayHeader"]').forEach(e => {
                try { e.style.pointerEvents='none'; } catch (_) {}
            });
        }""")
        try:
            await page.locator("[data-testid='wager-field']").click(timeout=3000)
            print("[probe] clicked wager-field (post-backdrop-strip)")
        except Exception as e:
            print(f"[probe] wager click failed: {e}")

        # Press real keys
        print("[probe] pressing real keys 1 . 0 0")
        for ch in "1.00":
            await page.keyboard.press(ch)
            await asyncio.sleep(0.25)
            cur = await page.evaluate("""() => {
                const outer = document.querySelector('[data-testid="wager-field"]');
                const spanVal = outer.querySelector('.input__Value-sc-d9c8d142-3');
                return {
                    domSpan: spanVal ? spanVal.textContent : null,
                    activeTestid: document.activeElement && document.activeElement.getAttribute('data-testid'),
                };
            }""")
            print(f"  after '{ch}': {cur}")

        kbd_log = await page.evaluate("() => window.__kbdLog")
        print("=== kbd log (first 20) ===")
        for ev in kbd_log[:20]:
            print(f"  {ev}")

        await page.screenshot(path="/app/test_reports/kbd_test.png")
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
