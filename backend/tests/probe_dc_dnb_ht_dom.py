"""Iter 244 — Dump the exact DOM of the Double Chance, Draw No Bet,
Both Teams To Score (1st Half) and Total Goals (1st Half) sections on
a real Betway event page. Autopilot stays OFF, no bets placed.

Approach:
  1) Load the EPL league page (we know it has near-term fixtures with
     odds — the availability probe showed 5 wrappers).
  2) Pick the first event card, SPA-click into its event page.
  3) Enumerate every market section header + each outcome button
     within (text, data-testid, data-outcomename, aria-label, selector
     path). Save raw DOM dumps for the main agent to update the
     scraper against.
"""
import asyncio, logging, sys, json
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s",
                    stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _scrub_overlays

LEAGUE_URL = "https://betway.com/g/en-ca/sports/grp/soccer/england/premier-league"

MARKETS_OF_INTEREST = [
    "Double Chance",
    "Draw No Bet",
    "Both Teams To Score",
    "Total Goals",
]


async def main():
    pw, browser, page = await _launch(True, 25)
    try:
        print(f"=== Loading league page: {LEAGUE_URL}")
        await page.goto(LEAGUE_URL, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(2.5)
        await _scrub_overlays(page)
        for _ in range(5):
            try: await page.evaluate("window.scrollBy(0, 1200)")
            except Exception: pass
            await asyncio.sleep(0.3)

        # Click "More Bets" on the first eventBaseCard to SPA-navigate.
        clicked = await page.evaluate(r"""() => {
            const cards = document.querySelectorAll('[class*="eventBaseCard"]');
            for (const c of cards) {
                const link = c.querySelector("[data-testid='event-table-market-link']");
                if (link) {
                    const info = (c.innerText || '').slice(0, 300);
                    try { link.click(); } catch(e) { return null; }
                    return info;
                }
            }
            return null;
        }""")
        print(f"Clicked card innerText[:300]: {clicked!r}")
        if not clicked:
            print("No eventBaseCard with More Bets link found — aborting.")
            return
        for _ in range(25):
            await asyncio.sleep(0.4)
            if "/sports/event/" in (page.url or ""):
                break
        print(f"Event page URL: {page.url}")
        await asyncio.sleep(2.5)
        await _scrub_overlays(page)
        for _ in range(10):
            try: await page.evaluate("window.scrollBy(0, 1200)")
            except Exception: pass
            await asyncio.sleep(0.25)
        try: await page.evaluate("window.scrollTo(0, 0)")
        except Exception: pass
        await asyncio.sleep(1.0)

        # ─── Enumerate all market sections. ───────────────────
        sections = await page.evaluate(r"""() => {
            const out = [];
            const secs = document.querySelectorAll(
                "section[data-testid='market-table-section'], " +
                "[data-testid='market-table-section'], " +
                "[data-testid*='market' i]"
            );
            const seen = new Set();
            for (const s of secs) {
                if (seen.has(s)) continue; seen.add(s);
                const headerEl = s.querySelector("[data-testid='table-header']") ||
                                 s.querySelector('header') ||
                                 s.querySelector('h2, h3');
                const header = (headerEl?.innerText || '').trim();
                if (!header) continue;
                out.push({
                    header: header,
                    testid: s.getAttribute('data-testid'),
                    tag: s.tagName,
                    outerHtmlSnippet: s.outerHTML.slice(0, 1500),
                });
            }
            return out;
        }""")
        print(f"\n=== All market sections found: {len(sections)}")
        for s in sections:
            print(f"  - {s['header']!r}  (testid={s['testid']!r} tag={s['tag']})")

        # ─── For each market of interest, expand it (if collapsed) and
        #     dump every outcome button underneath.
        for market in MARKETS_OF_INTEREST:
            print(f"\n\n╔══════════════════════════════════════════════════════════")
            print(f"║  MARKET: {market!r}")
            print(f"╚══════════════════════════════════════════════════════════")
            # 1. Scroll the matching section into view and click the header.
            info = await page.evaluate(r"""(market) => {
                const low = (market || '').toLowerCase().trim();
                const secs = document.querySelectorAll(
                    "section[data-testid='market-table-section']"
                );
                let target = null;
                let targetIdx = -1;
                for (let i = 0; i < secs.length; i++) {
                    const s = secs[i];
                    const h = (s.querySelector("[data-testid='table-header']")?.innerText || '').trim();
                    if (h.toLowerCase() === low) { target = s; targetIdx = i; break; }
                }
                if (!target) {
                    // Fallback: starts-with
                    for (let i = 0; i < secs.length; i++) {
                        const s = secs[i];
                        const h = (s.querySelector("[data-testid='table-header']")?.innerText || '').trim();
                        if (h.toLowerCase().startsWith(low)) { target = s; targetIdx = i; break; }
                    }
                }
                if (!target) return { found: false, headers: Array.from(secs).map(s => (s.querySelector("[data-testid='table-header']")?.innerText || '').trim()) };
                try { target.scrollIntoView({block: 'center'}); } catch(e){}
                const hdr = target.querySelector("[data-testid='table-header']");
                if (hdr) {
                    try { hdr.click(); } catch(e){}
                }
                return {
                    found: true,
                    idx: targetIdx,
                    headerExpanded: hdr ? hdr.getAttribute('aria-expanded') : null,
                    marketId: target.querySelector('table')?.getAttribute('data-marketid'),
                };
            }""", market)
            print(f"  section lookup: {info}")
            if not info.get("found"):
                continue
            # Wait for lazy-loaded content to hydrate
            await asyncio.sleep(2.5)

            # Enumerate every outcome-like element inside THIS section
            # using an explicit index so we don't drift.
            dump = await page.evaluate(r"""(idx) => {
                const secs = document.querySelectorAll(
                    "section[data-testid='market-table-section']"
                );
                const target = secs[idx];
                if (!target) return { error: 'section_gone' };
                // Enumerate every potentially-clickable thing inside.
                const items = [];
                const seen = new Set();
                const push = (el, kind) => {
                    if (seen.has(el)) return; seen.add(el);
                    items.push({
                        kind: kind,
                        tag: el.tagName,
                        testid: el.getAttribute('data-testid'),
                        outcomename: el.getAttribute('data-outcomename'),
                        outcomeid: el.getAttribute('data-outcomeid'),
                        ariaLabel: el.getAttribute('aria-label'),
                        ariaPressed: el.getAttribute('aria-pressed'),
                        text: (el.innerText || el.textContent || '').trim().slice(0, 80),
                        role: el.getAttribute('role'),
                    });
                };
                for (const el of target.querySelectorAll("[data-testid='outcome']")) push(el, 'testid-outcome');
                // Also tabs within the section (1st Half / Full Time)
                const tabs = [];
                for (const t of target.querySelectorAll("[role='tab'], [data-testid*='tab' i], button[aria-selected]")) {
                    tabs.push({
                        tag: t.tagName,
                        text: (t.innerText || '').trim(),
                        aria: t.getAttribute('aria-selected'),
                        testid: t.getAttribute('data-testid'),
                    });
                }
                // Also enumerate column headers (team name / outcome labels)
                const colHeaders = [];
                for (const h of target.querySelectorAll('th, [data-testid="column-header"], [class*="columnHeader" i]')) {
                    colHeaders.push((h.innerText || '').trim());
                }
                // Also market id
                const mid = target.querySelector('table')?.getAttribute('data-marketid');
                const mnm = target.querySelector('[data-testid="market-name"]')?.innerText;
                return { items, tabs, colHeaders, marketId: mid, marketName: mnm };
            }""", info["idx"])
            print(f"  marketId: {dump.get('marketId')}")
            print(f"  column headers: {dump.get('colHeaders')}")
            print(f"  TABS found: {len(dump.get('tabs') or [])}")
            for t in dump.get('tabs') or []:
                print(f"    tab: {t}")
            items = dump.get('items') or []
            print(f"  OUTCOME elements: {len(items)}")
            for i, it in enumerate(items[:12]):
                print(f"    [{i}] tag={it['tag']} "
                      f"testid={it['testid']!r} outcomename={it['outcomename']!r} "
                      f"outcomeid={it['outcomeid']!r} "
                      f"aria={it['ariaLabel']!r} text={it['text']!r}")
    finally:
        try: await browser.close()
        except Exception: pass
        try: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    asyncio.run(main())
