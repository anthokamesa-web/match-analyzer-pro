"""Load Betway /sports/cat/soccer/all (the proper 'All' tab), capture all
getEvents responses and summarise the schedule coverage."""
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

BWS = os.environ["BROWSER_WS_ENDPOINT"]
URLS = [
    ("all", "https://betway.com/g/en-ca/sports/cat/soccer/all"),
    ("calendar", "https://betway.com/g/en-ca/sports/cat/soccer/calendar"),
]
OUT_DIR = "/tmp/betway_probe_all"
os.makedirs(OUT_DIR, exist_ok=True)


async def visit(browser, label, url):
    ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
    page = await ctx.new_page()
    saved = []

    async def on_response(resp):
        if "getEvents" not in resp.url:
            return
        try:
            body = await resp.body()
        except Exception:
            return
        if not body:
            return
        idx = len(saved)
        fn = f"{OUT_DIR}/{label}_{idx:02d}.json"
        try:
            j = json.loads(body.decode("utf-8", errors="ignore"))
            with open(fn, "w") as f:
                json.dump(j, f)
            saved.append(fn)
        except Exception:
            pass

    page.on("response", lambda r: asyncio.create_task(on_response(r)))

    print(f"\n[{label}] navigating to {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Exception as e:
        print(f"[{label}] goto failed: {e}")
        return []

    await page.wait_for_timeout(8_000)
    # Scroll aggressively to trigger pagination
    for i in range(10):
        await page.evaluate(f"window.scrollTo(0, {800*(i+1)})")
        await page.wait_for_timeout(1500)
    await page.wait_for_timeout(6_000)
    await page.close()
    return saved


def analyse(label, files):
    events = []
    for f in files:
        try:
            j = json.load(open(f))
            events.extend(j.get("Events") or [])
        except Exception:
            continue
    uniq = {}
    for e in events:
        uniq[e["Id"]] = e
    uniq = list(uniq.values())

    countries = Counter(e.get("SubCategoryName") or "?" for e in uniq)
    leagues = Counter((e.get("SubCategoryName") or "?", e.get("GroupName") or "?") for e in uniq)
    dates = Counter()
    hours_today = Counter()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for e in uniq:
        ms = e.get("Milliseconds")
        if ms:
            dt = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
            dates[dt.strftime("%Y-%m-%d")] += 1
            if dt.strftime("%Y-%m-%d") == today_utc:
                hours_today[dt.strftime("%H")] += 1

    print(f"\n==== {label} ====")
    print(f"getEvents payloads : {len(files)}")
    print(f"Raw events         : {len(events)}")
    print(f"Unique events      : {len(uniq)}")
    print(f"Unique countries   : {len(countries)}")
    print(f"Unique leagues     : {len(leagues)}")
    today_n = sum(1 for e in uniq if e.get("Milliseconds") and
                  datetime.fromtimestamp(e["Milliseconds"]/1000, tz=timezone.utc)
                      .strftime("%Y-%m-%d") == today_utc)
    print(f"Events today ({today_utc}): {today_n}")
    print(f"\nDates covered:")
    for d, n in sorted(dates.items()):
        print(f"  {d}: {n}")
    print(f"\nKickoff hours (today, UTC):")
    for h in sorted(hours_today):
        print(f"  {h}:00  {hours_today[h]}")
    print(f"\nTop 25 countries:")
    for c, n in countries.most_common(25):
        print(f"  {n:4d}  {c}")
    print(f"\nTop 40 leagues:")
    for (s, g), n in leagues.most_common(40):
        print(f"  {n:4d}  {s} / {g}")
    return uniq


async def main():
    results = {}
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)
        try:
            for label, url in URLS:
                files = await visit(browser, label, url)
                results[label] = files
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    captured = {}
    for label, files in results.items():
        captured[label] = analyse(label, files)

    # Diff coverage between 'all' and 'calendar'
    if "all" in captured and "calendar" in captured:
        all_ids = {e["Id"] for e in captured["all"]}
        cal_ids = {e["Id"] for e in captured["calendar"]}
        print("\n==== DIFF all vs calendar ====")
        print(f"only in 'all'     : {len(all_ids - cal_ids)}")
        print(f"only in 'calendar': {len(cal_ids - all_ids)}")
        print(f"intersection      : {len(all_ids & cal_ids)}")


if __name__ == "__main__":
    asyncio.run(main())
