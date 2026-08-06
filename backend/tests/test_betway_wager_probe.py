"""Probe the Wager input structure on a live Betway.ca slip."""
from __future__ import annotations
import asyncio, json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
from motor.motor_asyncio import AsyncIOMotorClient
from cryptography.fernet import Fernet
from betway_automation import _launch, SELECTORS, _safe_click, _find_first, _safe_fill, _find_first_attached


async def main():
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    acct = (await db.betway_accounts.find({}).sort("updated_at", -1).limit(1).to_list(1))[0]
    f = Fernet(os.environ["FERNET_KEY"])
    u = f.decrypt(acct["enc_username"].encode()).decode()
    p = f.decrypt(acct["enc_password"].encode()).decode()
    target = acct["betway_url"].rstrip("/")

    pw, browser, page = await _launch(True, 200)
    try:
        # Land + cookies
        await page.goto(target, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(3)
        for _ in range(3):
            await _safe_click(page, SELECTORS["cookie_accept"], timeout=2000)
            await asyncio.sleep(1)
        await page.evaluate("""
            () => { for (const s of ['.onetrust-pc-dark-filter','#onetrust-consent-sdk','#onetrust-banner-sdk','.ot-fade-in']) { document.querySelectorAll(s).forEach(e=>e.remove()); } }
        """)

        # Login
        if not await _find_first(page, SELECTORS["username_input"], timeout=1500):
            attached = await _find_first_attached(page, SELECTORS["login_btn"], timeout=3000)
            if attached:
                await page.locator(attached).first.click(force=True, timeout=5000)
                await asyncio.sleep(2)
        await _safe_fill(page, SELECTORS["username_input"], u, timeout=8000)
        await _safe_fill(page, SELECTORS["password_input"], p, timeout=8000)
        pw_sel = await _find_first(page, SELECTORS["password_input"], timeout=2000)
        await page.locator(pw_sel).first.press("Enter", timeout=3000)
        await asyncio.sleep(5)
        print("Logged in:", page.url)

        # Go to soccer, click first event
        await page.goto(f"{target}/cat/soccer", wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(4)
        link = page.locator("a[href*='/sports/event/']").first
        if await link.count() == 0:
            print("no event"); return
        await link.click(timeout=6000)
        await asyncio.sleep(5)
        print("Match:", await page.title())

        # Click first outcome to populate slip
        loc = page.locator("section[data-testid='market-table-section'] [data-testid='outcome']").first
        await loc.click(timeout=5000)
        await asyncio.sleep(3)

        # Now enumerate inputs AND any element that looks like a stake/wager field
        data = await page.evaluate(r"""
            () => {
              const slip = document.querySelector("[data-testid='quickbet']") || document.body;
              const out = { slip_html: slip.outerHTML.slice(0, 4500), editable: [], divs_with_text: [] };
              // Any contenteditable / role=textbox / [data-testid*='wager'] in the slip
              for (const el of slip.querySelectorAll("[contenteditable], [role='textbox'], [data-testid*='wager' i], [data-testid*='stake' i], [data-testid*='amount' i], [data-testid*='input' i]")) {
                out.editable.push({
                  tag: el.tagName,
                  role: el.getAttribute('role'),
                  testid: el.getAttribute('data-testid'),
                  contenteditable: el.getAttribute('contenteditable'),
                  inputmode: el.getAttribute('inputmode'),
                  aria: el.getAttribute('aria-label'),
                  text: (el.innerText || el.textContent || '').trim().slice(0, 40),
                  cls: (el.className||'').toString().slice(0, 80),
                });
              }
              // Any element inside the slip containing "$0" style text
              for (const el of slip.querySelectorAll("*")) {
                const t = (el.innerText||'').trim();
                if (/^\$?\s*0\.?\d*\s*$/.test(t) && t.length < 8 && el.children.length === 0) {
                  out.divs_with_text.push({
                    tag: el.tagName,
                    testid: el.getAttribute('data-testid'),
                    role: el.getAttribute('role'),
                    text: t,
                    cls: (el.className||'').toString().slice(0, 80),
                    editable: el.isContentEditable,
                  });
                }
              }
              return out;
            }
        """)
        print("\nSlip HTML (first 4500 chars):")
        print(data['slip_html'])
        print(f"\n\nContenteditable / role=textbox / *testid* matches inside slip: {len(data['editable'])}")
        for e in data['editable']:
            print(" ", e)
        print(f"\nLeaf elements displaying $0-ish values in slip: {len(data['divs_with_text'])}")
        for d in data['divs_with_text'][:10]:
            print(" ", d)
    finally:
        await browser.close()
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())
