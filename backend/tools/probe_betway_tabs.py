"""Dump visible tab / button labels on the Betway soccer calendar page so
we can see what 'All' actually looks like in the DOM."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

BWS = os.environ["BROWSER_WS_ENDPOINT"]
URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"


async def main():
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)
        try:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            await page.goto(URL, wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(10_000)

            # Dump clickables
            for role in ("tab", "button", "link"):
                nodes = await page.get_by_role(role).all()
                print(f"\n--- role={role} count={len(nodes)} ---")
                for n in nodes[:80]:
                    try:
                        t = (await n.inner_text(timeout=700)).strip().replace("\n", " ")
                        ti = await n.get_attribute("data-testid")
                        ariaselected = await n.get_attribute("aria-selected")
                        if t and len(t) < 60:
                            print(f"  [{role}] text={t!r:40} testid={ti!r} selected={ariaselected}")
                    except Exception:
                        pass

            # Find elements containing 'All'
            all_candidates = page.locator("text=/\\bAll\\b/")
            print(f"\n--- text '/\\bAll\\b/' matches: {await all_candidates.count()} ---")
            for i in range(min(15, await all_candidates.count())):
                el = all_candidates.nth(i)
                try:
                    txt = (await el.inner_text(timeout=700)).strip().replace("\n", " ")
                    tag = await el.evaluate("e => e.tagName")
                    testid = await el.get_attribute("data-testid")
                    role = await el.get_attribute("role")
                    print(f"  #{i} <{tag}> role={role} testid={testid}  text={txt!r:60}")
                except Exception as e:
                    print(f"  #{i} err={e}")

            await page.close()
        finally:
            try:
                await browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
