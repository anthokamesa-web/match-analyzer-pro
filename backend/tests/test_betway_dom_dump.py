"""
Deep DOM probe of the Betway Canada match page to understand how the
1X2 / Result market is actually rendered. We dump:

  • The HTML of every <section>, [role='region'], [role='group'] block
    that contains either 'Result', 'Match', 'Winner', or odds-looking
    buttons.
  • Every button/anchor whose visible text is an odds decimal
    (pattern: ^\\d+\\.\\d+$) with its full container hierarchy.
  • Any data-testid prefixes present on odds buttons (so we can add
    them to SELECTORS).

This lets us adjust `_probe_1x2_row` / `SELECTORS` to whatever
Betway actually ships.

Run:  python -m backend.tests.test_betway_dom_dump
"""
from __future__ import annotations
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from betway_automation import SELECTORS, _safe_click  # noqa: E402

BETWAY_URL = "https://betway.com/g/en-ca/sports"
OUT = Path("/tmp/betway_e2e")
OUT.mkdir(parents=True, exist_ok=True)


async def _launch():
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    kw = dict(headless=True, slow_mo=100, args=[
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage", "--no-sandbox",
    ])
    try:
        browser = await pw.chromium.launch(channel="chromium", **kw)
    except Exception:
        browser = await pw.chromium.launch(**kw)
    ctx = await browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        viewport={"width": 1440, "height": 1000},
        locale="en-CA",
    )
    await ctx.add_init_script(
        "Object.defineProperty(navigator,'webdriver',{get:()=>undefined});"
    )
    page = await ctx.new_page()
    return pw, browser, page


DUMP_JS = r"""
() => {
  const results = {
    url: location.href,
    title: document.title,
    odds_buttons: [],
    markets_by_heading: [],
    testid_prefixes: {},
    sections_structure: [],
  };

  // 1) Every button/a that looks like an odds decimal
  const oddsRe = /^\d+\.\d+$/;
  const all = Array.from(document.querySelectorAll("button, a, [role='button']"));
  for (const el of all) {
    const txt = (el.innerText || "").trim();
    if (oddsRe.test(txt)) {
      // climb up to find the nearest section/region with a heading
      let p = el.parentElement;
      let heading = "";
      let sectionTag = "";
      let sectionTestid = "";
      let depth = 0;
      while (p && depth < 10) {
        const h = p.querySelector(":scope > h1, :scope > h2, :scope > h3, :scope > h4, :scope > button");
        if (h && !heading) heading = (h.innerText || "").trim().slice(0, 60);
        if (!sectionTag && ["SECTION","ARTICLE","ASIDE"].includes(p.tagName)) {
          sectionTag = p.tagName;
          sectionTestid = p.getAttribute("data-testid") || "";
        }
        if (!sectionTag && p.getAttribute && (p.getAttribute("role") === "region" || p.getAttribute("role") === "group")) {
          sectionTag = "[role=" + p.getAttribute("role") + "]";
          sectionTestid = p.getAttribute("data-testid") || "";
        }
        p = p.parentElement; depth++;
      }
      results.odds_buttons.push({
        text: txt,
        tag: el.tagName,
        testid: el.getAttribute("data-testid") || "",
        aria: el.getAttribute("aria-label") || "",
        cls: (el.className || "").toString().slice(0, 80),
        heading: heading,
        section_tag: sectionTag,
        section_testid: sectionTestid,
      });
      const tid = el.getAttribute("data-testid");
      if (tid) {
        const pref = tid.split(/[_-]/)[0];
        results.testid_prefixes[pref] = (results.testid_prefixes[pref] || 0) + 1;
      }
    }
  }

  // 2) Group odds by heading
  const byHead = {};
  for (const b of results.odds_buttons) {
    const k = b.heading || "(no-heading)";
    byHead[k] = byHead[k] || [];
    byHead[k].push(b.text);
  }
  results.markets_by_heading = Object.entries(byHead).map(([h, o]) => ({heading: h, odds: o})).slice(0, 25);

  // 3) Scan all headings on page (to reveal Betway's actual market labels)
  const headings = Array.from(document.querySelectorAll("h1, h2, h3, h4, [role='heading']"))
      .map(h => (h.innerText || "").trim())
      .filter(t => t.length > 0 && t.length < 80);
  results.headings = headings.slice(0, 80);

  // 4) Sections containing 'Result' or 'Winner' or 'Match'
  const keywords = ["result", "match winner", "winner", "1x2", "full time", "match odds"];
  const matches = [];
  for (const sec of document.querySelectorAll("section, article, [role='region'], [role='group']")) {
    const t = (sec.innerText || "").toLowerCase();
    if (keywords.some(k => t.includes(k))) {
      matches.push({
        tag: sec.tagName,
        testid: sec.getAttribute("data-testid") || "",
        cls: (sec.className || "").toString().slice(0, 80),
        snippet: (sec.innerText || "").trim().slice(0, 160).replace(/\s+/g, " "),
      });
    }
  }
  results.sections_structure = matches.slice(0, 10);

  return results;
}
"""


async def main() -> int:
    print("=" * 78)
    print("Betway DOM deep probe")
    print("=" * 78)

    pw = browser = page = None
    try:
        pw, browser, page = await _launch()
        await page.goto(BETWAY_URL, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(3)

        for _ in range(2):
            await _safe_click(page, SELECTORS["cookie_accept"], timeout=2000)
            await asyncio.sleep(0.8)

        # Jump straight to the first event we can find
        await page.goto("https://betway.com/g/en/sports/cat/soccer",
                        wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(5)
        # Click first event link
        try:
            link = page.locator("a[href*='/sports/event/']").first
            if await link.count() > 0:
                href = await link.get_attribute("href")
                print(f"Opening event: {href}")
                await link.click(timeout=8000)
                await asyncio.sleep(6)
        except Exception as e:
            print(f"event click failed: {e}")

        print(f"Final URL: {page.url}")
        print(f"Title:     {await page.title()}\n")

        # Full-page screenshot of market area
        try:
            shot = await page.screenshot(full_page=True, type="jpeg", quality=55)
            p = OUT / "match_fullpage.jpg"
            p.write_bytes(shot)
            print(f"full-page screenshot -> {p} ({len(shot)//1024} KB)\n")
        except Exception as e:
            print(f"full-page screenshot failed: {e}")

        data = await page.evaluate(DUMP_JS)
        print(f"Headings found on page: {len(data.get('headings', []))}")
        for h in data.get("headings", [])[:40]:
            print(f"  · {h}")
        print()
        print(f"Odds-decimal buttons found: {len(data.get('odds_buttons', []))}")
        for b in data.get("odds_buttons", [])[:12]:
            print(f"  · {b['text']:>6}  head={b['heading'][:45]!r:<47}  "
                  f"sectag={b['section_tag']:<20} testid={b['testid']}")
        print()
        print("Markets grouped by heading (odds per heading):")
        for m in data.get("markets_by_heading", [])[:15]:
            print(f"  · {m['heading'][:55]!r} → {m['odds'][:6]}")
        print()
        print(f"data-testid prefixes on odds buttons: {data.get('testid_prefixes')}")
        print()
        print(f"Sections matching Result/Match/Winner: {len(data.get('sections_structure', []))}")
        for s in data.get("sections_structure", []):
            print(f"  · tag={s['tag']} testid={s['testid']!r} cls={s['cls'][:40]}")
            print(f"    snippet: {s['snippet']}")

        (OUT / "dom_dump.json").write_text(json.dumps(data, indent=2))
        print(f"\nFull JSON → {OUT}/dom_dump.json")
        return 0
    finally:
        try:
            if browser: await browser.close()
        except Exception: pass
        try:
            if pw: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    t0 = time.time()
    rc = asyncio.run(main())
    print(f"\nTotal: {time.time()-t0:.1f}s  rc={rc}")
    sys.exit(rc)
