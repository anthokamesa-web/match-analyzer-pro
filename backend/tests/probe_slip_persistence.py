"""Iter 245 — Probe why parlay mode loses legs.

Reproduces the exact flow of two sequential leg clicks and dumps the
slip-rail state after each step. Logs:

  * before any click: slip count + any text
  * after leg 1 click: slip count + selection names
  * after page.goto(leg 2 event): slip count (did navigation reset it?)
  * after leg 2 click: slip count + selection names

Stops BEFORE stake fill / Place Bet. No bet is placed.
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

from motor.motor_asyncio import AsyncIOMotorClient
from betway_automation import (
    _launch, _login, _scrub_overlays, _expand_collapsed_slip,
)
from security_utils import decrypt_pair

USER_ID = "256a8034-4f3c-4b3f-a9fe-e0e646d81456"
# Known-good event URLs from the previous iter244 test run.
LEG_A = {
    "url": "https://betway.com/g/en-ca/sports/event/17365363",
    "home": "Cruzeiro", "away": "Remo",
    "market": "Double Chance", "pick_label": "Cruzeiro or Draw",
}
LEG_B = {
    "url": "https://betway.com/g/en-ca/sports/event/17260331",
    "home": "Alaves", "away": "Malaga",
    "market": "Double Chance", "pick_label": "Alaves or Draw",
}

PROBE_SLIP_JS = r"""() => {
    // Try every known-good slip container selector.
    const selectors = [
        "[data-testid='multi-betslip-bar']",
        "[data-testid='betslip-bar']",
        "[data-testid='bet-slip-count']",
        "[data-testid*='betslip' i]",
        "[data-testid*='bet-slip' i]",
        "[data-testid='quick-bet-container']",
        "aside",
        "[role='complementary']",
    ];
    const seen = new Set();
    const bars = [];
    for (const sel of selectors) {
        for (const el of document.querySelectorAll(sel)) {
            if (seen.has(el)) continue; seen.add(el);
            const t = (el.innerText || '').trim();
            if (!t) continue;
            if (t.length > 400) continue;  // sidebars with lots of text, skip
            bars.push({
                selector: sel,
                tag: el.tagName,
                testid: el.getAttribute('data-testid'),
                visible: el.offsetParent !== null,
                text: t,
            });
        }
    }
    // Count selections via common selectors
    const selectionCountCandidates = {
        "[data-testid='selection-count']": document.querySelectorAll("[data-testid='selection-count']").length,
        "[data-testid='bet-slip-count']": document.querySelectorAll("[data-testid='bet-slip-count']").length,
        "[data-testid*='selection' i]": document.querySelectorAll("[data-testid*='selection' i]").length,
        "[data-testid='selection']": document.querySelectorAll("[data-testid='selection']").length,
        "[data-testid*='pick' i]": document.querySelectorAll("[data-testid*='pick' i]").length,
    };
    // Any text node containing a parenthesised count like "(x2)" or "2 selection"
    const countTexts = [];
    const bodyText = (document.body?.innerText || '');
    const regex1 = /Wager\s*\(x(\d+)\)/i;
    const m1 = bodyText.match(regex1);
    if (m1) countTexts.push({pattern: 'Wager (xN)', match: m1[0], n: parseInt(m1[1])});
    const regex2 = /(\d+)\s+Selection/i;
    const m2 = bodyText.match(regex2);
    if (m2) countTexts.push({pattern: 'N Selection', match: m2[0], n: parseInt(m2[1])});
    // Try reading localStorage for slip data
    let lsSlip = null;
    try {
        for (let i = 0; i < localStorage.length; i++) {
            const k = localStorage.key(i);
            if (/slip|bet|selection/i.test(k)) {
                const v = localStorage.getItem(k);
                if (v && v.length < 4000) {
                    lsSlip = lsSlip || {};
                    lsSlip[k] = v.slice(0, 800);
                }
            }
        }
    } catch(e) {}
    // Also look for quick-bet or multi-bet toggle
    const toggles = [];
    for (const btn of document.querySelectorAll('button, [role="tab"], [role="button"]')) {
        const txt = (btn.innerText || '').trim();
        if (!txt) continue;
        if (/quick\s*bet|betslip|multi\s*bet|bet\s*slip/i.test(txt) && txt.length < 40) {
            toggles.push({
                text: txt,
                testid: btn.getAttribute('data-testid'),
                aria: btn.getAttribute('aria-selected') || btn.getAttribute('aria-pressed'),
            });
        }
    }
    return {
        slip_bars: bars.slice(0, 5),
        selection_count_candidates: selectionCountCandidates,
        count_texts: countTexts,
        local_storage_slip_keys: lsSlip ? Object.keys(lsSlip) : [],
        local_storage_slip_sample: lsSlip,
        toggles: toggles.slice(0, 10),
        url: location.href,
    };
}"""


async def dump_slip(page, tag):
    try:
        info = await page.evaluate(PROBE_SLIP_JS)
    except Exception as e:
        print(f"[{tag}] slip probe failed: {e}")
        return
    print(f"\n──── SLIP STATE @ {tag} ────")
    print(f"  url: {info['url']}")
    print(f"  count-texts: {info['count_texts']}")
    print(f"  selection-count candidates: {info['selection_count_candidates']}")
    print(f"  toggles seen: {info['toggles']}")
    print(f"  local_storage slip keys: {info['local_storage_slip_keys']}")
    for k, v in (info.get('local_storage_slip_sample') or {}).items():
        print(f"    LS[{k}]: {v}")
    for i, b in enumerate(info['slip_bars']):
        print(f"  slip-bar #{i} ({b['selector']}, testid={b['testid']}, "
              f"visible={b['visible']}): {b['text']!r}")


async def click_outcome(page, leg):
    """Reuse the existing event-page logic to open the DC section and
    click the Home-or-Draw button at position 0."""
    print(f"\n>>> Clicking outcome on {leg['url']} ({leg['pick_label']})")
    await page.goto(leg["url"], wait_until="domcontentloaded", timeout=25000)
    await asyncio.sleep(2.2)
    await _scrub_overlays(page)
    for _ in range(6):
        try: await page.evaluate("window.scrollBy(0, 1000)")
        except Exception: pass
        await asyncio.sleep(0.25)
    await asyncio.sleep(1.5)
    # Find the Double Chance section and click position 0 outcome.
    clicked = await page.evaluate(r"""(args) => {
        const market = args.market;
        const pos = args.pos;
        const low = market.toLowerCase();
        const secs = document.querySelectorAll(
            "section[data-testid='market-table-section']"
        );
        let target = null;
        for (const s of secs) {
            const h = (s.querySelector("[data-testid='table-header']")?.innerText || '').trim();
            if (h.toLowerCase() === low) { target = s; break; }
        }
        if (!target) return { ok: false, reason: 'no_section' };
        const hdr = target.querySelector("[data-testid='table-header']");
        if (hdr && hdr.getAttribute('aria-expanded') !== 'true') {
            try { hdr.click(); } catch(e){}
        }
        return { ok: true, headerExpanded: hdr?.getAttribute('aria-expanded') };
    }""", {"market": leg["market"], "pos": 0})
    print(f"  section expand: {clicked}")
    await asyncio.sleep(2.0)
    # Now click outcome 0
    result = await page.evaluate(r"""(args) => {
        const market = args.market;
        const low = market.toLowerCase();
        const secs = document.querySelectorAll(
            "section[data-testid='market-table-section']"
        );
        let target = null;
        for (const s of secs) {
            const h = (s.querySelector("[data-testid='table-header']")?.innerText || '').trim();
            if (h.toLowerCase() === low) { target = s; break; }
        }
        if (!target) return { ok: false, reason: 'no_section_after_wait' };
        const outcomes = target.querySelectorAll("[data-testid='outcome']");
        if (outcomes.length === 0) return { ok: false, reason: 'no_outcomes' };
        const btn = outcomes[args.pos];
        if (!btn) return { ok: false, reason: 'pos_out_of_range', count: outcomes.length };
        try { btn.scrollIntoView({block: 'center'}); } catch(e){}
        try { btn.click(); } catch(e) { return { ok: false, reason: 'click_err', err: String(e) }; }
        return {
            ok: true,
            outcomename: btn.getAttribute('data-outcomename'),
            outcome_count: outcomes.length,
        };
    }""", {"market": leg["market"], "pos": 0})
    print(f"  click result: {result}")
    await asyncio.sleep(2.5)  # let slip hydrate


async def main():
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    acct = await db.betway_accounts.find_one({"user_id": USER_ID}, {"_id": 0})
    username, password = decrypt_pair(acct["enc_username"], acct["enc_password"])

    pw, browser, page = await _launch(True, 25)
    try:
        print("=== Logging in ===")
        await _login(page, username, password, acct.get("betway_url"))
        await asyncio.sleep(2.0)

        await dump_slip(page, "after_login_before_any_click")

        # Click leg A
        await click_outcome(page, LEG_A)
        await dump_slip(page, "after_leg_A_click")
        # Try expanding collapsed slip and re-dump
        await _expand_collapsed_slip(page)
        await asyncio.sleep(1.0)
        await dump_slip(page, "after_leg_A_click_and_slip_expand")

        # Navigate to leg B — check if slip persists
        print(f"\n>>> page.goto(leg B event) WITHOUT clicking yet…")
        await page.goto(LEG_B["url"], wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(2.5)
        await _scrub_overlays(page)
        await dump_slip(page, "after_goto_B_before_click")

        # Click leg B
        await click_outcome(page, LEG_B)
        await dump_slip(page, "after_leg_B_click")
        await _expand_collapsed_slip(page)
        await asyncio.sleep(1.0)
        await dump_slip(page, "after_leg_B_click_and_slip_expand")

        # Save a screenshot
        shot = await page.screenshot(full_page=False)
        out = Path("/tmp/iter245_slip_probe.png")
        out.write_bytes(shot)
        print(f"\nscreenshot: {out} ({out.stat().st_size} bytes)")
    finally:
        try: await browser.close()
        except Exception: pass
        try: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    asyncio.run(main())
