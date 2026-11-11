"""Visit Betway /sports/cat/soccer/all and dump every JSON endpoint it
calls, saving the three biggest payloads for inspection."""
import asyncio
import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

BWS = os.environ["BROWSER_WS_ENDPOINT"]
URL = "https://betway.com/g/en-ca/sports/cat/soccer/all"
OUT = "/tmp/betway_probe_allpage"
os.makedirs(OUT, exist_ok=True)


async def main():
    hits = []
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)
        try:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()

            async def on_response(resp):
                u = resp.url
                if "/api/sports/content/" not in u:
                    return
                try:
                    body = await resp.body()
                except Exception:
                    return
                if not body:
                    return
                hits.append({"url": u, "status": resp.status, "bytes": len(body),
                             "ct": (resp.headers or {}).get("content-type", "")})
                # Save all getUpcoming / getEvents / anything large to disk
                name = re.search(r"content/(\w+)", u).group(1) if re.search(r"content/(\w+)", u) else "misc"
                idx = sum(1 for h in hits if name in h["url"])
                fn = f"{OUT}/{name}_{idx:02d}.json"
                try:
                    j = json.loads(body.decode("utf-8", errors="ignore"))
                    with open(fn, "w") as f:
                        json.dump(j, f)
                except Exception:
                    pass

            page.on("response", lambda r: asyncio.create_task(on_response(r)))

            print(f"[probe] navigating to {URL}")
            await page.goto(URL, wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(12_000)
            for i in range(12):
                await page.evaluate(f"window.scrollTo(0, {900*(i+1)})")
                await page.wait_for_timeout(1200)
            await page.wait_for_timeout(5_000)
            await page.close()
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    print(f"\nTotal /api/sports/content hits: {len(hits)}")
    by_endpoint = Counter()
    bytes_by = Counter()
    for h in hits:
        key = re.sub(r"\?.*$", "", h["url"])
        by_endpoint[key] += 1
        bytes_by[key] += h["bytes"]
    for ep, n in by_endpoint.most_common():
        print(f"  x{n:3d}  {bytes_by[ep]/1024:8.1f} KB  {ep}")

    print(f"\nFiles under {OUT}:")
    for f in sorted(os.listdir(OUT)):
        p = os.path.join(OUT, f)
        print(f"  {os.path.getsize(p)/1024:8.1f} KB  {f}")


if __name__ == "__main__":
    asyncio.run(main())
