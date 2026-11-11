"""Read-only comparison: open /calendar through the configured proxy,
find & click the 'All' tab, capture getUpcoming + getEvents, compare
event/country/league count to the current league-by-league cache.

Place NO bets.  Change NOTHING.
"""
import asyncio
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright
from motor.motor_asyncio import AsyncIOMotorClient

BWS = os.environ["BROWSER_WS_ENDPOINT"]
PROXY_SERVER = os.environ.get("BETWAY_PROXY_SERVER", "").strip()
PROXY_USER = os.environ.get("BETWAY_PROXY_USERNAME", "").strip()
PROXY_PASS = os.environ.get("BETWAY_PROXY_PASSWORD", "").strip()
CAL_URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"


def _proxy_cfg():
    if not PROXY_SERVER:
        return None
    cfg = {"server": PROXY_SERVER}
    if PROXY_USER:
        cfg["username"] = PROXY_USER
    if PROXY_PASS:
        cfg["password"] = PROXY_PASS
    return cfg


async def main():
    print(f"Proxy server: {PROXY_SERVER or '(unset)'}")
    print(f"Target URL  : {CAL_URL}\n")

    upcoming: list = []
    tables: dict = {}
    events_detail: dict = {}
    all_clicked = None
    final_url = None
    page_text_sample = ""

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)
        ctx_kwargs = dict(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1920, "height": 1080},
            locale="en-CA",
            timezone_id="America/Toronto",
        )
        px = _proxy_cfg()
        if px is not None:
            ctx_kwargs["proxy"] = px
        ctx = await browser.new_context(**ctx_kwargs)
        try:
            page = await ctx.new_page()

            async def on_resp(r):
                u = r.url
                if "/api/sports/content/" not in u:
                    return
                m = re.search(r"content/(\w+)", u)
                if not m:
                    return
                name = m.group(1)
                if name not in ("getUpcoming", "getEvents"):
                    return
                try:
                    body = await r.body()
                except Exception:
                    return
                if not body:
                    return
                try:
                    j = json.loads(body.decode("utf-8", errors="ignore"))
                except Exception:
                    return
                if name == "getUpcoming":
                    for s in (j.get("EventSummaries") or []):
                        if not s.get("IsOutright"):
                            upcoming.append(s)
                    for t in (j.get("EventTables") or []):
                        k = t.get("Key")
                        if k:
                            tables[k] = t
                else:  # getEvents
                    for ev in (j.get("Events") or []):
                        events_detail[int(ev["Id"])] = ev

            page.on("response", lambda r: asyncio.create_task(on_resp(r)))

            await page.goto(CAL_URL, wait_until="domcontentloaded", timeout=30_000)
            await asyncio.sleep(8)
            final_url = page.url

            # Look for the 'All' tab, in all common shapes.
            candidates = []
            # 1. Elements whose text is exactly "All"
            try:
                loc = page.locator("text=/^\\s*All\\s*$/")
                n = await loc.count()
                for i in range(min(n, 30)):
                    el = loc.nth(i)
                    try:
                        tag = (await el.evaluate("e => e.tagName")) or ""
                        testid = await el.get_attribute("data-testid")
                        role = await el.get_attribute("role")
                        href = await el.get_attribute("href")
                        visible = await el.is_visible()
                        candidates.append({
                            "idx": i, "tag": tag, "testid": testid,
                            "role": role, "href": href, "visible": visible,
                        })
                    except Exception:
                        pass
            except Exception:
                pass

            print(f"'All' candidates found on /calendar:")
            for c in candidates:
                print(f"  {c}")

            # Try to click the most tab-like candidate.
            all_clicked = False
            # Prefer buttons / tabs inside the main content, visible,
            # not the sidebar link (which has testid=all-link and href).
            for c in candidates:
                if not c.get("visible"):
                    continue
                if c.get("tag", "").upper() in ("BUTTON",) or c.get("role") in ("tab", "button"):
                    try:
                        await page.locator("text=/^\\s*All\\s*$/").nth(c["idx"]).click(timeout=3000)
                        print(f"Clicked candidate: {c}")
                        all_clicked = True
                        break
                    except Exception as e:
                        print(f"  click failed on {c}: {e}")
            if not all_clicked:
                # Fallback: click first visible candidate even if link
                for c in candidates:
                    if not c.get("visible"):
                        continue
                    try:
                        await page.locator("text=/^\\s*All\\s*$/").nth(c["idx"]).click(timeout=3000)
                        print(f"Clicked fallback: {c}")
                        all_clicked = True
                        break
                    except Exception as e:
                        print(f"  fallback click failed: {e}")

            await asyncio.sleep(10)
            # scroll to trigger pagination / lazy loads
            for i in range(10):
                try:
                    await page.evaluate(f"window.scrollTo(0, {900*(i+1)})")
                except Exception:
                    break
                await asyncio.sleep(1.2)
            await asyncio.sleep(5)
            final_url = page.url

            # Snapshot some on-page text so we can see WHAT Betway is showing
            try:
                page_text_sample = (await page.inner_text("body"))[:800]
            except Exception:
                page_text_sample = ""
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

    # --------- Report ---------
    # Deduplicate upcoming
    by_id = {}
    for s in upcoming:
        by_id[int(s.get("EventId") or 0)] = s
    uniq = list(by_id.values())

    countries = Counter()
    leagues = Counter()
    dates = Counter()
    hours_today = Counter()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for s in uniq:
        k = s.get("EventTableKey")
        t = tables.get(k) or {}
        countries[t.get("Header") or "?"] += 1
        leagues[(t.get("Header") or "?", t.get("SubHeader") or "?")] += 1
        st = s.get("StartTime") or ""
        if "T" in st:
            dates[st[:10]] += 1
            if st[:10] == today_utc:
                hours_today[st[11:13]] += 1

    print(f"\n==== CALENDAR 'All' CAPTURE ====")
    print(f"final URL              : {final_url}")
    print(f"'All' tab clicked      : {all_clicked}")
    print(f"getUpcoming EventSummaries : {len(upcoming)}")
    print(f"Unique events (by Id)      : {len(uniq)}")
    print(f"Unique countries           : {len(countries)}")
    print(f"Unique leagues             : {len(leagues)}")
    today_n = sum(1 for s in uniq if (s.get('StartTime') or '')[:10] == today_utc)
    print(f"Events today ({today_utc}) : {today_n}")
    if dates:
        print(f"\nDate span: {min(dates)} .. {max(dates)}")
        for d in sorted(dates):
            print(f"  {d}: {dates[d]}")
    if hours_today:
        print(f"\nKickoff hours today (UTC):")
        for h in sorted(hours_today):
            print(f"  {h}:00  {hours_today[h]}")
    print(f"\nTop 20 leagues:")
    for (s, g), n in leagues.most_common(20):
        print(f"  {n:4d}  {s} / {g}")

    if page_text_sample:
        print(f"\nPage text sample (first 400 chars):")
        print(f"  {page_text_sample[:400]!r}")

    # Pull the current scraper cache snapshot
    client = AsyncIOMotorClient(os.environ['MONGO_URL'])
    db = client[os.environ['DB_NAME']]
    doc = await db.betway_availability_cache.find_one({"_id": "latest"}) or {}
    cache_leagues = doc.get("leagues") or {}
    cache_fixtures = sum(len(v) for v in cache_leagues.values())
    print(f"\n==== CURRENT per-league scraper cache (betway_availability_cache) ====")
    print(f"total cached fixtures : {cache_fixtures}")
    print(f"unique league keys    : {len(cache_leagues)}")
    print("Top 20 cached leagues (fixture count):")
    for k, v in sorted(cache_leagues.items(), key=lambda x: -len(x[1]))[:20]:
        print(f"  {len(v):4d}  {k}")

    print(f"\n==== DELTA ====")
    print(f"Calendar unique events   : {len(uniq)}")
    print(f"Scraper cache fixtures   : {cache_fixtures}")
    print(f"Calendar unique leagues  : {len(leagues)}")
    print(f"Scraper cache league keys: {len(cache_leagues)}")

    # Leagues in scraper but NOT in calendar (by normalised name match)
    def _nk(s): return re.sub(r"[^a-z0-9]+", "", (s or "").lower())
    cal_league_keys = {_nk(g) for (_, g) in leagues}
    scraper_only = sorted(k for k in cache_leagues if _nk(k) not in cal_league_keys and len(cache_leagues[k]) > 0)
    cal_only = sorted(f"{s}/{g}" for (s, g) in leagues if _nk(g) not in {_nk(k) for k in cache_leagues})
    print(f"\nLeagues in scraper cache BUT NOT in Calendar capture ({len(scraper_only)}):")
    for k in scraper_only[:30]:
        print(f"  {k}  ({len(cache_leagues[k])} fx)")
    print(f"\nLeagues in Calendar capture BUT NOT in scraper cache ({len(cal_only)}):")
    for k in cal_only[:30]:
        print(f"  {k}")


if __name__ == "__main__":
    asyncio.run(main())
