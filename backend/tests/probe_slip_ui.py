"""Iter 245 — Probe Betway's slip rail / Quick Bet UI after one outcome
click. Dumps every mode toggle, Add-to-Betslip button, and current
state so we can figure out how to switch to multi-selection mode.

NO BETS placed. Autopilot stays OFF.
"""
import asyncio, logging, os, sys, base64
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s: %(message)s",
                    stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from motor.motor_asyncio import AsyncIOMotorClient
from betway_automation import _launch, _scrub_overlays
from security_utils import decrypt_pair

USER_ID = "256a8034-4f3c-4b3f-a9fe-e0e646d81456"
LEG_A_URL = "https://betway.com/g/en-ca/sports/event/17365363"


async def dump(page, tag):
    info = await page.evaluate(r"""() => {
        const dump = { url: location.href };
        // All testids that look slip/bet related
        const testIdCounts = {};
        for (const el of document.querySelectorAll('[data-testid]')) {
            const t = el.getAttribute('data-testid');
            if (/slip|bet|quick|selection|multi|single|parlay|wager/i.test(t)) {
                testIdCounts[t] = (testIdCounts[t] || 0) + 1;
            }
        }
        dump.testIdCounts = testIdCounts;
        // Buttons
        const btns = [];
        for (const b of document.querySelectorAll('button, [role="button"], [role="tab"]')) {
            const t = (b.innerText || '').trim();
            if (!t || t.length > 50) continue;
            if (/betslip|bet\s*slip|quick|multi|parlay|place\s*bet|add\s*to|single|accum/i.test(t)) {
                btns.push({
                    text: t,
                    testid: b.getAttribute('data-testid'),
                    aria_sel: b.getAttribute('aria-selected'),
                    aria_pre: b.getAttribute('aria-pressed'),
                    visible: b.offsetParent !== null,
                });
            }
        }
        dump.betButtons = btns.slice(0, 25);
        // Slip rail dump
        const slipRoot = document.querySelector(
            "[data-testid='betslip'], [data-testid='bet-slip'], " +
            "[data-testid='multi-betslip'], [data-testid='quick-bet-container'], " +
            "[data-testid='quick-bet']"
        );
        if (slipRoot) {
            dump.slip = {
                testid: slipRoot.getAttribute('data-testid'),
                visible: slipRoot.offsetParent !== null,
                text: (slipRoot.innerText || '').slice(0, 800),
                childTestIds: Array.from(slipRoot.querySelectorAll('[data-testid]'))
                    .map(e => e.getAttribute('data-testid')).slice(0, 30),
            };
        }
        return dump;
    }""")
    print(f"\n──── {tag} ────")
    print(f"  url: {info['url']}")
    print(f"  slip/bet testids:")
    for k, v in sorted(info['testIdCounts'].items()):
        print(f"    {v:>3}  {k}")
    print(f"  bet-related buttons ({len(info['betButtons'])}):")
    for b in info['betButtons']:
        print(f"    text={b['text']!r:30}  testid={b['testid']!r}  "
              f"aria_sel={b['aria_sel']!r}  visible={b['visible']}")
    if info.get('slip'):
        s = info['slip']
        print(f"  SLIP ROOT: testid={s['testid']!r} visible={s['visible']}")
        print(f"  slip text[:800]: {s['text']!r}")
        print(f"  slip child testids: {s['childTestIds']}")
    else:
        print(f"  SLIP ROOT: not found")


async def main():
    c = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = c[os.environ["DB_NAME"]]
    acct = await db.betway_accounts.find_one({"user_id": USER_ID}, {"_id": 0})
    username, password = decrypt_pair(acct["enc_username"], acct["enc_password"])

    # Reuse storage state like production.
    import betway_session
    storage = betway_session.load_state(username)
    print(f"Loaded storage state ({len(storage.get('cookies') or []) if storage else 0} cookies)")

    pw, browser, page = await _launch(True, 25, storage_state=storage)
    try:
        print("\n=== Opening Betway event (bypass login via storage) ===")
        await page.goto(LEG_A_URL, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(2.5)
        await _scrub_overlays(page)
        await dump(page, "AFTER_PAGE_LOAD_BEFORE_CLICK")

        # Expand Double Chance & click position 0.
        await page.evaluate(r"""() => {
            const secs = document.querySelectorAll("section[data-testid='market-table-section']");
            for (const s of secs) {
                const h = (s.querySelector("[data-testid='table-header']")?.innerText || '').trim();
                if (h.toLowerCase() === 'double chance') {
                    const hdr = s.querySelector("[data-testid='table-header']");
                    if (hdr && hdr.getAttribute('aria-expanded') !== 'true') hdr.click();
                    return;
                }
            }
        }""")
        await asyncio.sleep(2.0)
        # Click outcome 0
        print("\n=== CLICKING outcome 0 of Double Chance ===")
        result = await page.evaluate(r"""() => {
            const secs = document.querySelectorAll("section[data-testid='market-table-section']");
            for (const s of secs) {
                const h = (s.querySelector("[data-testid='table-header']")?.innerText || '').trim();
                if (h.toLowerCase() === 'double chance') {
                    const outs = s.querySelectorAll("[data-testid='outcome']");
                    if (!outs.length) return { ok: false };
                    outs[0].click();
                    return { ok: true, name: outs[0].getAttribute('data-outcomename') };
                }
            }
            return { ok: false, reason: 'no_dc' };
        }""")
        print(f"  click result: {result}")
        # Immediately dump WITHOUT any overlay scrubbing — we want to see
        # Betway's native post-click UI.
        await asyncio.sleep(2.0)
        await dump(page, "IMMEDIATELY_AFTER_CLICK_NO_SCRUB")

        shot = await page.screenshot(full_page=True)
        p = Path("/tmp/iter245_after_click_fullpage.png")
        p.write_bytes(shot)
        print(f"\nscreenshot: {p} ({p.stat().st_size} bytes)")
    finally:
        try: await browser.close()
        except Exception: pass
        try: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    asyncio.run(main())
