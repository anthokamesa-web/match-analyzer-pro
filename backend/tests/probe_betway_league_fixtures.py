"""Iter 243 — Betway league page diagnostic.

Loads ONE Betway league page through the configured proxy and reports:
    * HTTP status
    * Page title (first 160 chars)
    * Bot-check / Cloudflare / captcha detection
    * Blocked-region banner detection
    * Count of `a[href*='/event/']` links (what the scraper looks for)
    * Count of event-like cards via alternative selectors
    * HTML dump of the first likely-fixture node (if any)
    * Screenshot to `/tmp/iter243_betway_league_probe.png`

Autopilot stays OFF — no bets placed, read-only.

Usage:
    python /app/backend/tests/probe_betway_league_fixtures.py
"""
import asyncio
import base64
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _scrub_overlays, _screenshot_b64

LEAGUE_URLS = [
    # Pick a few popular leagues to cross-check: if ONE loads fixtures
    # and another doesn't, the issue is Betway-side (geo / league removed).
    # If NONE do, we have a scraper or proxy problem.
    "https://betway.com/g/en-ca/sports/grp/soccer/england/premier-league",
    "https://betway.com/g/en-ca/sports/grp/soccer/spain/la-liga",
    "https://betway.com/g/en-ca/sports/grp/soccer/italy/serie-a",
]


BOT_PATTERNS = [
    "cloudflare", "attention required", "just a moment",
    "please enable cookies", "captcha", "distil", "akamai",
    "access denied", "bot detected", "security check",
    "verify you are human",
]
GEO_PATTERNS = [
    "not available in your region", "country is restricted",
    "country not supported", "region not supported",
    "unavailable in your country",
]


async def probe(page, url: str) -> dict:
    out = {"url": url}
    try:
        resp = await page.goto(url, wait_until="domcontentloaded", timeout=25000)
        out["http_status"] = resp.status if resp else None
        out["final_url"] = page.url
    except Exception as e:
        out["goto_error"] = str(e)
        return out
    await asyncio.sleep(3.0)
    try:
        await _scrub_overlays(page)
    except Exception:
        pass
    for _ in range(5):
        try:
            await page.evaluate("window.scrollBy(0, 1200)")
        except Exception:
            pass
        await asyncio.sleep(0.4)
    await asyncio.sleep(1.5)

    out["title"] = (await page.title()) or ""
    body = await page.evaluate(
        """() => ({
            textLen: document.body ? document.body.innerText.length : 0,
            textHead: (document.body?.innerText || '').slice(0, 2000),
            htmlLen: document.documentElement.outerHTML.length,
            eventLinks: document.querySelectorAll("a[href*='/event/']").length,
            marketLinks: document.querySelectorAll("a[href*='/market/']").length,
            allLinks: document.querySelectorAll('a[href]').length,
            testidEventCards: document.querySelectorAll("[data-testid*='event' i]").length,
            testidPriceBtns: document.querySelectorAll("[data-testid*='price' i], [data-testid*='odds' i]").length,
            buttonCount: document.querySelectorAll('button').length,
            spaRoot: !!document.querySelector("[data-testid='sports']") || !!document.querySelector('[id*=root]'),
            firstCardOuterHTML: (() => {
                const a = document.querySelector("a[href*='/event/']");
                if (!a) return null;
                let p = a;
                for (let i = 0; i < 6; i++) {
                    if (!p.parentElement) break;
                    p = p.parentElement;
                }
                return p.outerHTML.slice(0, 2000);
            })(),
            sampleEventHrefs: Array.from(document.querySelectorAll("a[href*='/event/']"))
                .slice(0, 5).map(a => a.getAttribute('href')),
            hasMainContent: !!document.querySelector('main, [role=main]'),
            bodySnippetBottom: (document.body?.innerText || '').slice(-800),
        })"""
    )
    out.update(body)

    low = (body.get("textHead") or "").lower()
    out["bot_check_hit"] = [p for p in BOT_PATTERNS if p in low] or None
    out["geo_block_hit"] = [p for p in GEO_PATTERNS if p in low] or None

    # Screenshot (first league only to save proxy bandwidth)
    b64 = await _screenshot_b64(page)
    out["screenshot_b64_len"] = len(b64 or "")
    return out, b64


async def main():
    pw, browser, page = await _launch(True, 25)
    first_shot_saved = False
    try:
        for i, url in enumerate(LEAGUE_URLS):
            print(f"\n===== LEAGUE {i+1}/{len(LEAGUE_URLS)}: {url}")
            r, b64 = await probe(page, url)
            # Save first successful screenshot
            if b64 and not first_shot_saved:
                out = Path("/tmp/iter243_betway_league_probe.png")
                out.write_bytes(base64.b64decode(b64))
                print(f"  screenshot_saved: {out} ({out.stat().st_size} bytes)")
                first_shot_saved = True
            print(f"  http_status:        {r.get('http_status')}")
            print(f"  final_url:          {r.get('final_url')}")
            print(f"  title:              {(r.get('title') or '')[:160]!r}")
            print(f"  body text length:   {r.get('textLen')}  (html len {r.get('htmlLen')})")
            print(f"  all <a> links:      {r.get('allLinks')}")
            print(f"  event-link count:   {r.get('eventLinks')}")
            print(f"  market-link count:  {r.get('marketLinks')}")
            print(f"  testid event cards: {r.get('testidEventCards')}")
            print(f"  testid price btns:  {r.get('testidPriceBtns')}")
            print(f"  button count:       {r.get('buttonCount')}")
            print(f"  bot-check hit:      {r.get('bot_check_hit')}")
            print(f"  geo-block hit:      {r.get('geo_block_hit')}")
            print(f"  sample event hrefs: {r.get('sampleEventHrefs')}")
            if r.get("firstCardOuterHTML"):
                print(f"  --- first-card HTML (first 2000 chars) ---")
                print(r["firstCardOuterHTML"])
                print(f"  --- end ---")
            if (r.get("textLen") or 0) < 500:
                print(f"  WARNING: body text very short — bot-check or empty page?")
                print(f"  text head: {(r.get('textHead') or '')!r}")
            # Snippet of body text to visually inspect
            txt_head = (r.get('textHead') or '')[:600]
            print(f"  textHead[:600]: {txt_head!r}")
    finally:
        try:
            await browser.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
