"""Save raw getEvents payloads from the Betway calendar page for analysis."""
import asyncio
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

BWS = os.environ["BROWSER_WS_ENDPOINT"]
URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"
OUT_DIR = "/tmp/betway_probe"
os.makedirs(OUT_DIR, exist_ok=True)


async def main():
    saved = []
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)
        try:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()

            async def on_response(resp):
                u = resp.url
                if "getEvents" not in u:
                    return
                try:
                    body = await resp.body()
                except Exception:
                    return
                if not body:
                    return
                idx = len(saved)
                fn = f"{OUT_DIR}/getEvents_{idx:02d}.json"
                try:
                    j = json.loads(body.decode("utf-8", errors="ignore"))
                    with open(fn, "w") as f:
                        json.dump(j, f, indent=2)
                except Exception as e:
                    with open(fn + ".raw", "wb") as f:
                        f.write(body)
                saved.append((u, len(body), fn))

            page.on("response", lambda r: asyncio.create_task(on_response(r)))

            await page.goto(URL, wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(8_000)
            # Try clicking 'All' tab again — search within the page body
            all_candidates = await page.locator("button, [role=tab], a").all()
            for el in all_candidates[:120]:
                try:
                    txt = (await el.inner_text(timeout=1000)).strip()
                except Exception:
                    continue
                if txt.lower() == "all":
                    try:
                        await el.click(timeout=3000)
                        print(f"[probe] clicked 'All' element with text: {txt!r}")
                        break
                    except Exception:
                        pass
            await page.wait_for_timeout(15_000)
            for i in range(5):
                await page.evaluate(f"window.scrollTo(0, {700*(i+1)})")
                await page.wait_for_timeout(1500)
            await page.wait_for_timeout(5_000)
            await page.close()
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    print(f"\nSaved {len(saved)} getEvents payloads to {OUT_DIR}")
    for u, b, fn in saved:
        print(f"  {b/1024:7.1f} KB  {fn}  {u[:120]}")


if __name__ == "__main__":
    asyncio.run(main())
