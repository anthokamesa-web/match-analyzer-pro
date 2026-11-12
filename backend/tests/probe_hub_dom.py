"""
Diagnostic probe — logs into Betway, opens the Soccer A-Z hub, scrolls
through it fully, and dumps:
  * every top-level section header / accordion label seen
  * every a[href*='/grp/soccer/'] link found, with its text and href

Used to find out why UEFA Nations League ("World") isn't resolving in
_navigate_via_intl_menu.

No bets are placed; no clicks on event cards.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

BACKEND = Path(__file__).resolve().parents[1]
load_dotenv(BACKEND / ".env")
sys.path.insert(0, str(BACKEND))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch, _login, _open_soccer_hub  # noqa: E402
import distributed_lock  # noqa: E402
from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402


OUT_DIR = Path("/app/test_reports")
OUT_DIR.mkdir(exist_ok=True)


async def main():
    username = os.environ["BETWAY_USERNAME"]
    password = os.environ["BETWAY_PASSWORD"]
    betway_url = os.environ.get("BETWAY_LOGIN_URL") or "https://betway.com/g/en-ca/"

    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    distributed_lock.attach_db(db)

    browser, context, page = await _launch(headless=True, slowmo_ms=50)
    try:
        await _login(page, username, password, betway_url)
        ok = await _open_soccer_hub(page, betway_url)
        print(f"[probe-hub] hub loaded: {ok}")

        # Extract every element with short text that could be a header,
        # and every a[href*='/grp/soccer/'] link.
        dump = await page.evaluate(
            r"""() => {
                const out = { headers: [], links: [] };
                const seenH = new Set();
                for (const sel of ['h1','h2','h3','h4','button','[role="button"]','[aria-expanded]']) {
                    for (const el of document.querySelectorAll(sel)) {
                        const t = (el.textContent || '').trim();
                        if (!t || t.length > 80) continue;
                        const ae = el.getAttribute('aria-expanded');
                        const key = sel + '::' + t;
                        if (seenH.has(key)) continue;
                        seenH.add(key);
                        out.headers.push({
                            tag: el.tagName.toLowerCase(),
                            sel,
                            text: t,
                            aria_expanded: ae,
                            dtid: el.getAttribute('data-testid') || null,
                        });
                    }
                }
                for (const a of document.querySelectorAll("a[href*='/grp/soccer/']")) {
                    out.links.push({
                        href: a.getAttribute('href') || '',
                        text: (a.innerText || '').trim(),
                    });
                }
                return out;
            }"""
        )

        # Also scan for nested "International" or confederation headers
        # that may need expansion even deeper.
        world_accordion = await page.evaluate(
            r"""() => {
                const matches = [];
                const want = ['international','world','uefa','europe'];
                for (const el of document.querySelectorAll('*')) {
                    const t = (el.textContent || '').trim();
                    if (!t || t.length > 40) continue;
                    const lc = t.toLowerCase();
                    if (!want.some(w => lc === w || lc.startsWith(w + ' '))) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width < 1 || rect.height < 1) continue;
                    matches.push({
                        tag: el.tagName.toLowerCase(),
                        text: t,
                        dtid: el.getAttribute('data-testid') || null,
                        aria_expanded: el.getAttribute('aria-expanded'),
                        role: el.getAttribute('role'),
                        clickable: el.tagName === 'BUTTON' || el.tagName === 'A'
                                   || el.getAttribute('role') === 'button'
                                   || el.hasAttribute('aria-expanded'),
                        parent_tag: el.parentElement ? el.parentElement.tagName.toLowerCase() : null,
                    });
                    if (matches.length > 60) break;
                }
                return matches;
            }"""
        )

        print(f"\n[probe-hub] total headers seen: {len(dump.get('headers') or [])}")
        print(f"[probe-hub] total /grp/soccer/ links: {len(dump.get('links') or [])}")
        # Interesting header rows:
        interesting = [
            h for h in (dump.get("headers") or [])
            if any(w in h["text"].lower() for w in ("internat", "world", "uefa", "europe",
                                                     "nations", "qualif", "confed"))
        ]
        print("\n== INTERESTING HEADER / BUTTON rows ==")
        print(json.dumps(interesting, indent=2))
        print("\n== WORLD/INTL/UEFA candidate elements ==")
        print(json.dumps(world_accordion, indent=2))

        # Look for 'nations league' or 'european qualifier' links
        hit_links = [
            l for l in (dump.get("links") or [])
            if any(w in (l["text"] or "").lower()
                   for w in ("nations", "qualif", "euro"))
        ]
        print("\n== LINKS containing nations/qualif/euro ==")
        print(json.dumps(hit_links, indent=2))

        # Try clicking "World" row and re-scan
        clicked = await page.evaluate(
            r"""(want) => {
                const w = want.toLowerCase();
                for (const sel of ['button','[role="button"]','[aria-expanded]','a','div','span','h3','h4']) {
                    for (const el of document.querySelectorAll(sel)) {
                        const t = (el.textContent || '').trim();
                        if (!t || t.length > 40) continue;
                        const lc = t.toLowerCase();
                        if (lc === w || lc.startsWith(w + ' ')) {
                            try { el.scrollIntoView({block:'center'}); el.click(); return sel+'::'+t; } catch(e) {}
                        }
                    }
                }
                return null;
            }""",
            "World",
        )
        print(f"\n[probe-hub] clicked 'World': {clicked}")
        await asyncio.sleep(2.0)

        # Try scrolling then rescan links
        for _ in range(12):
            await page.evaluate("window.scrollBy(0, 900)")
            await asyncio.sleep(0.2)

        links2 = await page.evaluate(
            r"""() => Array.from(document.querySelectorAll("a[href*='/grp/soccer/']"))
                .map(a => ({ href: a.getAttribute('href')||'', text: (a.innerText||'').trim() }))"""
        )
        hit_links2 = [
            l for l in links2
            if any(w in (l["text"] or "").lower()
                   for w in ("nations", "qualif", "euro"))
        ]
        print(f"\n== AFTER clicking 'World' — nations/qualif/euro links ({len(hit_links2)}) ==")
        print(json.dumps(hit_links2[:30], indent=2))

        # Also widen: every link whose href-segment-3 starts with a conf token
        hit_links3 = [
            l for l in links2
            if any(tok in (l.get("href") or "").lower()
                   for tok in ("/uefa", "/europe", "/international", "/world"))
        ]
        print(f"\n== AFTER clicking 'World' — links with uefa/europe/international/world in href ({len(hit_links3)}) ==")
        print(json.dumps(hit_links3[:30], indent=2))

        out_path = OUT_DIR / f"probe_hub_dom_{int(time.time())}.json"
        out_path.write_text(json.dumps({
            "headers": dump.get("headers") or [],
            "links": dump.get("links") or [],
            "world_accordion": world_accordion,
            "after_click_world_links": links2,
        }, indent=2))
        print(f"\n[probe-hub] full dump -> {out_path}")

    finally:
        try:
            await context.close()
        except Exception:
            pass
        try:
            await browser.close()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
