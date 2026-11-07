"""Second-pass DOM inspection — enumerate every reported-broken league
and count fixture rows + outrights.  Also expand the Soccer menu's
'All regions' / 'All countries' node to discover current Brazil + AU paths.
"""
import asyncio, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from playwright.async_api import async_playwright

BWS = os.environ["BROWSER_WS_ENDPOINT"]

LEAGUES = [
    ("premier-league", "/g/en-ca/sports/grp/soccer/england/premier-league"),
    ("championship", "/g/en-ca/sports/grp/soccer/england/championship"),
    ("league-one", "/g/en-ca/sports/grp/soccer/england/league-one"),
    ("league-two", "/g/en-ca/sports/grp/soccer/england/league-two"),
    ("copa-america", "/g/en-ca/sports/grp/soccer/international/copa-america"),
    ("brasileiro-serie-a-attempt", "/g/en-ca/sports/grp/soccer/brazil/brasileiro-serie-a"),
]


async def count_fixtures(page, label, path):
    url = "https://betway.com" + path
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        if resp and resp.status >= 400:
            print(f"[{label}] HTTP {resp.status} — URL dead")
            return
    except Exception as e:
        print(f"[{label}] goto failed: {e}")
        return
    await page.wait_for_timeout(10_000)
    await page.evaluate("window.scrollTo(0, 400)")
    await page.wait_for_timeout(1_500)
    data = await page.evaluate(
        """() => ({
            fixtures: document.querySelectorAll('[data-testid="event-info-wrapper"]').length,
            outrights: document.querySelectorAll('[data-testid="outright"]').length
                     + document.querySelectorAll('[data-testid="outright-selection"]').length,
            outcomes: document.querySelectorAll('[data-testid="outcome"]').length,
            has_upcoming: /Upcoming Matches/i.test(document.body.innerText),
            has_outright: /Outright Markets/i.test(document.body.innerText),
            title: document.title,
        })"""
    )
    print(f"[{label}]  fixtures={data['fixtures']:3d}  outrights={data['outrights']:3d}  "
          f"outcomes={data['outcomes']:3d}  upcoming={data['has_upcoming']}  "
          f"outright-section={data['has_outright']}  title={data['title'][:60]}")


async def discover_menu(page):
    # Open soccer landing + click/hover to fully populate the "All regions" tree
    print("\n[MENU] loading full soccer landing")
    await page.goto("https://betway.com/g/en-ca/sports/cat/soccer",
                    wait_until="domcontentloaded", timeout=30_000)
    await page.wait_for_timeout(8_000)
    # Click the "All" / "All regions" trigger if present
    try:
        btn = page.get_by_role("button", name=re.compile(r"all regions|all countries|more|countries", re.I))
        if await btn.count():
            await btn.first.click(timeout=3_000)
            await page.wait_for_timeout(2_000)
    except Exception as e:
        print(f"[MENU] no All-regions button: {e}")

    # Try the navigation drawer
    try:
        nav_btn = page.get_by_test_id("app-nav-bar-back")
        if await nav_btn.count() == 0:
            # Open hamburger if it exists
            ham = page.locator('[data-testid="menu-toggle"], [aria-label*="menu" i]').first
            if await ham.count():
                await ham.click(timeout=2_000)
                await page.wait_for_timeout(2_000)
    except Exception:
        pass

    # Scroll the whole soccer landing to lazy-load league tiles
    for y in (500, 1200, 2000, 3200, 4500):
        await page.evaluate(f"window.scrollTo(0, {y})")
        await page.wait_for_timeout(600)

    links = await page.evaluate(
        """() => {
            const anchors = Array.from(document.querySelectorAll('a[href]'));
            return anchors
              .map(a => ({href: a.getAttribute('href') || '', text: (a.textContent || '').trim()}))
              .filter(l => l.href.includes('/soccer/'));
        }"""
    )
    # De-dup
    seen = set(); uniq = []
    for l in links:
        if l['href'] in seen: continue
        seen.add(l['href']); uniq.append(l)
    print(f"[MENU] {len(uniq)} unique soccer links")
    for needle in ("brazil", "brasil", "australia", "npl", "brasileir", "serie"):
        hits = [l for l in uniq if needle in (l['href'].lower() + " " + l['text'].lower())]
        if hits:
            print(f"[MENU] '{needle}' matches ({len(hits)}):")
            for h in hits[:10]:
                print(f"    {h['href']}  — {h['text'][:60]}")

    # Fallback — probe known slugs
    print("\n[PROBE] fallback slug probes:")
    candidates = [
        "/g/en-ca/sports/grp/soccer/brazil/serie-a",
        "/g/en-ca/sports/grp/soccer/brazil/serie-b",
        "/g/en-ca/sports/grp/soccer/brazil/brasileirao",
        "/g/en-ca/sports/grp/soccer/brazil/campeonato-brasileiro-serie-a",
        "/g/en-ca/sports/grp/soccer/australia/australian-national-premier-leagues",
        "/g/en-ca/sports/grp/soccer/australia/a-league",
    ]
    for p in candidates:
        try:
            resp = await page.goto("https://betway.com" + p, wait_until="domcontentloaded", timeout=15_000)
            status = resp.status if resp else "?"
            print(f"    HTTP {status}  {p}")
        except Exception as e:
            print(f"    ERR  {p}  ({e})")


async def main():
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp(BWS)
        try:
            ctx = await browser.new_context(
                user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120 Safari/537.36",
                viewport={"width": 1366, "height": 768},
            )
            page = await ctx.new_page()
            print("── FIXTURE COUNTS ───────────────────────────────────")
            for label, path in LEAGUES:
                await count_fixtures(page, label, path)
            await discover_menu(page)
            await ctx.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
