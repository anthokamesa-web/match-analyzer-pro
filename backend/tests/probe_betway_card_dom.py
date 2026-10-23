"""Iter 243 — Dump the DOM of a single event card so we can rewrite the
availability scraper against the current Betway layout.
"""
import asyncio, logging, sys
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s",
                    stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)
from betway_automation import _launch, _scrub_overlays

URL = "https://betway.com/g/en-ca/sports/grp/soccer/england/premier-league"


async def main():
    pw, browser, page = await _launch(True, 25)
    try:
        await page.goto(URL, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(3.0)
        await _scrub_overlays(page)
        for _ in range(5):
            try: await page.evaluate("window.scrollBy(0, 1200)")
            except Exception: pass
            await asyncio.sleep(0.35)
        await asyncio.sleep(1.5)

        info = await page.evaluate(r"""() => {
            const out = {testIds: {}, cardSamples: [], anchorHrefs: {}};
            // 1. Enumerate every unique data-testid value under event-ish nodes.
            const all = Array.from(document.querySelectorAll('[data-testid]'));
            for (const el of all) {
                const t = el.getAttribute('data-testid') || '';
                if (/event|game|fixture|card|match/i.test(t)) {
                    out.testIds[t] = (out.testIds[t] || 0) + 1;
                }
            }
            // 2. Sample the first 3 event cards' outerHTML (truncated).
            const cards = Array.from(document.querySelectorAll(
                "[data-testid*='event' i]"
            ));
            for (let i = 0; i < Math.min(3, cards.length); i++) {
                const c = cards[i];
                out.cardSamples.push({
                    testid: c.getAttribute('data-testid'),
                    tag: c.tagName,
                    innerText: (c.innerText || '').trim().slice(0, 300),
                    html: c.outerHTML.slice(0, 2500),
                    innerAnchors: Array.from(c.querySelectorAll('a[href]'))
                        .map(a => a.getAttribute('href')).slice(0, 10),
                    innerButtons: Array.from(c.querySelectorAll('button'))
                        .slice(0, 10).map(b => ({
                            testid: b.getAttribute('data-testid'),
                            txt: (b.innerText || '').trim().slice(0, 40),
                        })),
                });
            }
            // 3. Count all anchor hrefs by first path segment to see what
            //    URL patterns the new SPA uses in place of /event/.
            for (const a of document.querySelectorAll('a[href]')) {
                const h = a.getAttribute('href') || '';
                const m = h.match(/^(https?:\/\/[^/]+)?(\/[^?#]+)/);
                if (!m) continue;
                const p = m[2];
                // Collapse to first 3 path segments
                const parts = p.split('/').filter(Boolean).slice(0, 3);
                const key = '/' + parts.join('/');
                out.anchorHrefs[key] = (out.anchorHrefs[key] || 0) + 1;
            }
            return out;
        }""")
        print("=== testid counts matching event|game|fixture|card|match ===")
        for k, v in sorted(info["testIds"].items(), key=lambda kv: -kv[1])[:20]:
            print(f"  {v:>3}  {k}")
        print("\n=== anchor href prefix buckets ===")
        for k, v in sorted(info["anchorHrefs"].items(), key=lambda kv: -kv[1])[:20]:
            print(f"  {v:>3}  {k}")
        print("\n=== sample event cards ===")
        for i, c in enumerate(info["cardSamples"], 1):
            print(f"\n--- CARD {i} ({c['testid']}, tag={c['tag']}) ---")
            print(f"  innerText: {c['innerText']!r}")
            print(f"  innerAnchors: {c['innerAnchors']}")
            print(f"  innerButtons: {c['innerButtons']}")
            print(f"  outerHTML (first 2500):")
            print(c['html'])
    finally:
        try: await browser.close()
        except Exception: pass
        try: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    asyncio.run(main())
