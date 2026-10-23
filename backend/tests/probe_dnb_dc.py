"""Probe DNB and Double Chance outcome DOM for Brisbane Roar v Perth Glory."""
import asyncio, json, logging, os, sys
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)
from betway_automation import _launch, _scrub_overlays, _dismiss_promo_dialogs
import betway_session

async def main():
    username = os.environ["BETWAY_USERNAME"]
    state = betway_session.load_state(username)
    pw, browser, page = await _launch(True, 50, storage_state=state)
    try:
        await page.goto("https://betway.com/g/en-ca/sports/event/17360913",
                        wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(2.5)
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)
        for _ in range(8):
            await page.evaluate("window.scrollBy(0, 1200)")
            await asyncio.sleep(0.25)
        await page.evaluate("window.scrollTo(0, 0)")
        await asyncio.sleep(0.4)

        for sec_name in ("Draw No Bet", "Double Chance"):
            sec = page.locator("section[data-testid='market-table-section']").filter(
                has=page.locator("[data-testid='table-header-title']").filter(has_text=sec_name)
            ).first
            cnt = await sec.count()
            print(f"\n=== {sec_name!r} count={cnt}")
            if not cnt:
                continue
            try:
                hdr = sec.locator("[data-testid='table-header']").first
                aria = await hdr.get_attribute("aria-expanded")
                print(f"  aria-expanded={aria}")
                try:
                    await hdr.scroll_into_view_if_needed(timeout=1000)
                except Exception:
                    pass
                # Try multiple click strategies — the SVG chevron child
                # may be eating the click.
                try:
                    await hdr.evaluate("(el) => el.click()")
                    await asyncio.sleep(0.6)
                except Exception as e:
                    print(f"  evaluate-click err: {e}")
                try:
                    await hdr.click(timeout=2000, force=True)
                except Exception as e:
                    print(f"  playwright-click err: {e}")
                await asyncio.sleep(1.2)
            except Exception as e:
                print(f"  expand err: {e}")
            # Enumerate outcomes
            raw = await sec.evaluate("(el) => el.outerHTML.slice(0, 3000)")
            print(f"  HTML head: {raw[:1500]}")
            outs = await sec.evaluate(
                """(el) => {
                    const out = [];
                    el.querySelectorAll("[data-testid='outcome']").forEach(n => {
                        const text = (n.innerText || '').replace(/\\n/g, ' | ').slice(0, 120);
                        const attrs = {};
                        for (const a of n.attributes) {
                            if (a.name.startsWith('data-') || a.name === 'aria-label') {
                                attrs[a.name] = a.value;
                            }
                        }
                        out.push({ text, attrs });
                    });
                    return out;
                }"""
            )
            print(f"  outcomes ({len(outs)}):")
            for o in outs:
                print(f"    text={o['text']!r} attrs={o['attrs']}")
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
