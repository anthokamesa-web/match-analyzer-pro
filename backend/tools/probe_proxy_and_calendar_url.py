"""Read-only probe: open ipapi.co/json through the configured
BETWAY_PROXY_SERVER inside the same Browserless CDP session the
scraper uses, show IP+country, then open Betway's soccer calendar
a few times and report the final URL after each load.

NO BETS.  CHANGES NOTHING.
"""
import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright


BWS = os.environ["BROWSER_WS_ENDPOINT"]
PROXY_SERVER = os.environ.get("BETWAY_PROXY_SERVER", "").strip()
PROXY_USER = os.environ.get("BETWAY_PROXY_USERNAME", "").strip()
PROXY_PASS = os.environ.get("BETWAY_PROXY_PASSWORD", "").strip()

CAL_URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"
N_ROUNDS = 5


async def main():
    print(f"BETWAY_PROXY_SERVER = {PROXY_SERVER or '(unset)'}")
    print(f"BETWAY_PROXY_USERNAME set: {bool(PROXY_USER)}")

    proxy_cfg = None
    if PROXY_SERVER:
        proxy_cfg = {"server": PROXY_SERVER}
        if PROXY_USER:
            proxy_cfg["username"] = PROXY_USER
        if PROXY_PASS:
            proxy_cfg["password"] = PROXY_PASS

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)

        # Match the scraper's context setup (UA, locale, viewport, and
        # the critical bit: proxy applied as a context kwarg on remote).
        ctx_kwargs = dict(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1920, "height": 1080},
            locale="en-CA",
            timezone_id="America/Toronto",
        )
        if proxy_cfg is not None:
            ctx_kwargs["proxy"] = proxy_cfg

        ctx = await browser.new_context(**ctx_kwargs)

        try:
            # 1. ipapi.co/json — show the egress IP + country we're
            #    hitting Betway from.
            print("\n=== ipapi.co (egress IP + country) ===")
            page = await ctx.new_page()
            try:
                r = await page.goto("https://ipapi.co/json", wait_until="domcontentloaded", timeout=25_000)
                print(f"  ipapi status : {r.status if r else None}")
                print(f"  ipapi url    : {page.url}")
                try:
                    body = await page.evaluate("() => document.body.innerText")
                except Exception as e:
                    body = ""
                    print(f"  body-read err: {e}")
                try:
                    data = json.loads(body) if body else {}
                except Exception:
                    data = {}
                if data:
                    for k in ("ip", "country", "country_name", "country_code",
                              "region", "city", "org", "asn"):
                        if k in data:
                            print(f"  {k:12} : {data[k]}")
                else:
                    print(f"  raw body (first 400 chars): {body[:400]!r}")
            except Exception as e:
                print(f"  ERROR: {e}")
            finally:
                await page.close()

            # 2. Load the Betway calendar a few times in a row and
            #    show the final URL after each load.
            print(f"\n=== Betway /sports/cat/soccer/calendar — {N_ROUNDS} rounds ===")
            for i in range(1, N_ROUNDS + 1):
                page = await ctx.new_page()
                t0 = time.monotonic()
                try:
                    r = await page.goto(CAL_URL, wait_until="domcontentloaded", timeout=30_000)
                    status = r.status if r else None
                    # Give any JS-driven redirects a moment to complete.
                    await asyncio.sleep(4)
                    final = page.url
                    print(f"  round {i}: status={status}  final_url={final}  "
                          f"(took {time.monotonic()-t0:.1f}s)")
                except Exception as e:
                    print(f"  round {i}: ERROR {e}")
                finally:
                    await page.close()
        finally:
            try:
                await ctx.close()
            except Exception:
                pass
            try:
                await browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
