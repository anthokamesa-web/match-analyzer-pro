"""End-to-end smoke test for the rewritten _fill_stake.

Opens a Betway league hub, clicks an odds button to spawn the Quickbet
panel, then calls _fill_stake() with a sample amount.  Asserts that
the wager-field DIV's text ends up containing the typed value.

No auth required — Betway's Quickbet panel appears even for guest users
until you hit the "Place Bet" step (which we never reach in this test).
"""
import asyncio
import sys

sys.path.insert(0, "/app/backend")
from betway_automation import (  # noqa: E402
    _launch, _scrub_overlays, _fill_stake,
)


async def main():
    pw, browser, page = await _launch(headless=True, slowmo_ms=0)
    try:
        await page.goto(
            "https://betway.com/g/en-ca/sports/grp/soccer/england/premier-league",
            wait_until="domcontentloaded", timeout=25000,
        )
        await asyncio.sleep(3.5)
        await _scrub_overlays(page)
        for _ in range(4):
            try:
                await page.evaluate("window.scrollBy(0, 1200)")
            except Exception:
                pass
            await asyncio.sleep(0.4)
        await asyncio.sleep(1.5)

        clicked = await page.evaluate(
            """() => {
                const DEC = /^\\d+\\.\\d{1,3}$/;
                const AM  = /^[+-]\\d+$/;
                for (const el of document.querySelectorAll(
                    "button, [role='button'], div"
                )) {
                    const txt = (el.innerText || '').trim();
                    if (txt.length <= 7 && (DEC.test(txt) || AM.test(txt))) {
                        const pTxt = (el.parentElement?.innerText || '').trim();
                        if (pTxt === txt) continue;
                        el.scrollIntoView();
                        el.click();
                        return txt;
                    }
                }
                return null;
            }"""
        )
        if not clicked:
            print("FAIL: no odds button found")
            return 1
        print(f"Clicked odds '{clicked}'")
        await asyncio.sleep(3.0)
        await _scrub_overlays(page)

        ok = await _fill_stake(page, "2.50", timeout=8000)
        print(f"_fill_stake returned: {ok}")

        # Verify wager-field contains the typed value
        txt = ""
        try:
            wf = await page.query_selector("[data-testid='wager-field']")
            if wf:
                txt = (await wf.inner_text()) or ""
        except Exception:
            pass
        print(f"wager-field text: '{txt}'")
        if "2.5" in txt or "2.50" in txt:
            print("PASS — stake value reflected in wager-field")
            return 0
        print("FAIL — stake value NOT reflected in wager-field")
        return 1
    finally:
        try:
            await browser.close()
            await pw.stop()
        except Exception:
            pass


sys.exit(asyncio.run(main()))
