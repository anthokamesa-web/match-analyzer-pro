"""One-shot — connect to Browserless, open Betway Championship + Brazil +
Australia menu entries, and dump what the DOM actually looks like after
hydration.  Prints:
  * fixture-row candidates (testids containing 'event', 'fixture', 'match')
  * team-name selectors
  * kickoff-time selectors
  * Brazil / Australia sub-league links discovered from the Soccer menu

NO BETS PLACED.  Read-only inspection.
"""
import asyncio
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright


BWS = os.environ.get("BROWSER_WS_ENDPOINT")
assert BWS, "BROWSER_WS_ENDPOINT not set"


async def dump_url(page, label, url, wait_ms=12_000):
    print(f"\n{'='*70}\n[{label}] navigating to {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as e:
        print(f"[{label}] goto failed: {e}")
        return {}

    # Let the SPA fetch and render
    await page.wait_for_timeout(wait_ms)

    # Scroll to force lazy-load
    await page.evaluate("window.scrollTo(0, 400)")
    await page.wait_for_timeout(2_000)

    # Count testids
    testids = await page.evaluate(
        """() => {
            const nodes = document.querySelectorAll('[data-testid]');
            const counts = {};
            for (const n of nodes) {
                const id = n.getAttribute('data-testid');
                counts[id] = (counts[id] || 0) + 1;
            }
            return counts;
        }"""
    )
    interesting = {
        k: v for k, v in testids.items()
        if any(w in k.lower() for w in (
            "event", "fixture", "match", "market", "outcome",
            "team", "kickoff", "time", "price", "odds", "card",
        ))
    }
    print(f"[{label}] interesting testids:")
    for k, v in sorted(interesting.items(), key=lambda x: -x[1])[:30]:
        print(f"    {v:5d}  {k}")

    # Discover likely fixture-row selectors
    rows = await page.evaluate(
        """() => {
            // find elements that contain two team names AND a time-like string
            const nodes = document.querySelectorAll(
                '[data-testid]'
            );
            const seen = new Set();
            const result = [];
            for (const n of nodes) {
                const t = (n.textContent || '').trim();
                if (t.length < 10 || t.length > 200) continue;
                if (!/\\d{1,2}:\\d{2}/.test(t) && !/^(Today|Tomorrow)/i.test(t)) continue;
                const id = n.getAttribute('data-testid');
                if (seen.has(id)) continue;
                seen.add(id);
                result.push({id: id, text: t.slice(0, 120), tag: n.tagName,
                             role: n.getAttribute('role')});
                if (result.length >= 15) break;
            }
            return result;
        }"""
    )
    print(f"[{label}] candidate fixture-row testids:")
    for r in rows[:15]:
        print(f"    tid={r['id']:<40}  {r['text']}")

    # Also dump short sample of body text for sanity
    body_snippet = await page.evaluate("document.body.innerText.slice(0, 500)")
    print(f"[{label}] body preview: {body_snippet[:300]}")

    return {"testids": testids, "rows": rows}


async def dump_soccer_menu(page):
    url = "https://betway.com/g/en-ca/sports/cat/soccer"
    print(f"\n{'='*70}\n[MENU] navigating to {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
    except Exception as e:
        print(f"[MENU] goto failed: {e}")
        return
    await page.wait_for_timeout(10_000)
    # Dump all soccer league links
    links = await page.evaluate(
        """() => {
            const anchors = document.querySelectorAll('a[href*="/soccer/"]');
            const out = [];
            const seen = new Set();
            for (const a of anchors) {
                const href = a.getAttribute('href') || '';
                if (seen.has(href)) continue;
                seen.add(href);
                const text = (a.textContent || '').trim();
                out.push({href, text});
            }
            return out;
        }"""
    )
    br = [l for l in links if 'brazil' in l['href'].lower() or 'brasil' in l['href'].lower()]
    au = [l for l in links if 'australia' in l['href'].lower() or 'aussie' in l['text'].lower()]
    print(f"[MENU] Brazil-matching links ({len(br)}):")
    for l in br[:15]:
        print(f"    {l['href']}  — {l['text'][:60]}")
    print(f"[MENU] Australia-matching links ({len(au)}):")
    for l in au[:15]:
        print(f"    {l['href']}  — {l['text'][:60]}")

    # Also look for any league path containing brasileirao / serie / npl
    rx = [l for l in links if re.search(r'brasileir|serie|npl', l['href'] + l['text'], re.I)]
    print(f"[MENU] regex-matching brasileirao|serie|npl ({len(rx)}):")
    for l in rx[:20]:
        print(f"    {l['href']}  — {l['text'][:60]}")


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

            # Target 1 — Championship (URL alive, DOM allegedly changed)
            await dump_url(page, "CHAMPIONSHIP",
                           "https://betway.com/g/en-ca/sports/grp/soccer/england/championship")

            # Target 2 — Premier League (healthy baseline for comparison)
            await dump_url(page, "PREMIER-LEAGUE",
                           "https://betway.com/g/en-ca/sports/grp/soccer/england/premier-league")

            # Target 3 — Soccer menu to discover new Brazil/Australia links
            await dump_soccer_menu(page)

            await ctx.close()
        finally:
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
