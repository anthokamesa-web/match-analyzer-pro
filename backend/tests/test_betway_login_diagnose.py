"""Diagnose WHY Betway Canada login is failing silently.

Reuses the saved account's creds (decrypted from Fernet), replays the
EXACT login step from betway_automation._run, and captures:
  • URL before and after submit
  • HTML snippet around the login form
  • Any error message text (regex for 'invalid', 'incorrect', 'wrong', etc.)
  • Screenshot at T+5s after submit
  • Final header: are Sign Up / Log In buttons still visible?

Never prints plaintext creds.
"""
from __future__ import annotations
import asyncio
import base64
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dotenv import load_dotenv  # type: ignore  # noqa: E402
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402

from betway_automation import (  # noqa: E402
    SELECTORS, _find_first, _safe_fill, _safe_click, _find_first_attached, _launch
)

OUT = Path("/tmp/betway_e2e"); OUT.mkdir(parents=True, exist_ok=True)


async def main() -> int:
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    acct = (await db.betway_accounts.find({}, {"_id": 0})
            .sort("updated_at", -1).limit(1).to_list(1))[0]
    f = Fernet(os.environ["FERNET_KEY"])
    u = f.decrypt(acct["enc_username"].encode()).decode()
    p = f.decrypt(acct["enc_password"].encode()).decode()
    target = acct.get("betway_url", "https://www.betway.com").rstrip("/")
    print(f"Using saved creds for user_id={acct['user_id']}, url={target}")
    print(f"Username masked: {u[:2]}***{u[-2:]} (len={len(u)})")

    pw = browser = page = None
    try:
        pw, browser, page = await _launch(True, 200)

        # 1. Navigate
        await page.goto(target, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(3)
        for _ in range(3):
            await _safe_click(page, SELECTORS["cookie_accept"], timeout=2000)
            await asyncio.sleep(1)
        # Nuke residual OneTrust dark-filter overlay
        try:
            await page.evaluate(
                """() => {
                    for (const s of ['.onetrust-pc-dark-filter','#onetrust-consent-sdk','#onetrust-banner-sdk','.ot-fade-in']) {
                        document.querySelectorAll(s).forEach(e => e.remove());
                    }
                    document.body.style.overflow = '';
                }"""
            )
        except Exception:
            pass

        print(f"\nAfter landing:  url={page.url}")
        open(OUT / "diag_login_01_landing.jpg", "wb").write(
            await page.screenshot(full_page=False, type="jpeg", quality=55)
        )

        # 2. Open login modal
        needs_open = not await _find_first(page, SELECTORS["username_input"], timeout=1500)
        if needs_open:
            print("Login form NOT inline; clicking Log In button …")
            opened = await _safe_click(page, SELECTORS["login_btn"], timeout=8000)
            if not opened:
                attached = await _find_first_attached(page, SELECTORS["login_btn"], timeout=3000)
                if attached:
                    try:
                        await page.locator(attached).first.click(timeout=4000, force=True)
                        opened = True
                    except Exception:
                        pass
            print(f"Login button clicked: {opened}")
            await asyncio.sleep(2.5)
        open(OUT / "diag_login_02_modal.jpg", "wb").write(
            await page.screenshot(full_page=False, type="jpeg", quality=55)
        )

        # 3. Fill & submit
        ok_u = await _safe_fill(page, SELECTORS["username_input"], u, timeout=8000)
        ok_p = await _safe_fill(page, SELECTORS["password_input"], p, timeout=8000)
        print(f"Fill username ok={ok_u}, password ok={ok_p}")

        pre_url = page.url
        # Press Enter
        pw_sel = await _find_first(page, SELECTORS["password_input"], timeout=2000)
        if pw_sel:
            try:
                await page.locator(pw_sel).first.press("Enter", timeout=3000)
                print("Submitted via Enter key")
            except Exception as e:
                print(f"Enter-press failed: {e}")
        else:
            ok = await _safe_click(page, SELECTORS["submit_login"], timeout=5000)
            print(f"Submit click: {ok}")

        # 4. Wait and capture
        for i in range(8):
            await asyncio.sleep(1)
            if page.url != pre_url:
                print(f"URL changed after {i+1}s: {page.url}")
                break
        else:
            print(f"URL did NOT change after 8s (still {page.url})")

        open(OUT / "diag_login_03_post_submit.jpg", "wb").write(
            await page.screenshot(full_page=False, type="jpeg", quality=55)
        )

        # 5. Analyze post-submit page
        content = (await page.content()).lower()
        # Search for error keywords in the whole page, but also try to
        # narrow to visible error text via JS
        visible_errors = await page.evaluate("""
            () => {
              const keywords = ['invalid', 'incorrect', 'wrong', 'doesn\\'t match', 'not registered', 'locked', 'suspended', 'verify', 'unable', 'error'];
              const hits = [];
              const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
              let n;
              while (n = walker.nextNode()) {
                const t = (n.textContent || '').trim();
                if (!t || t.length > 200 || t.length < 3) continue;
                const lt = t.toLowerCase();
                if (keywords.some(k => lt.includes(k))) {
                  hits.push(t.slice(0, 160));
                  if (hits.length >= 10) break;
                }
              }
              return hits;
            }
        """)
        print(f"\nVisible error/alert text on page after submit:")
        for v in visible_errors[:10]:
            print(f"  - {v!r}")

        # 6. Check login-status indicators
        status = await page.evaluate("""
            () => ({
              signup_btn: !!document.querySelector("[data-testid='sign-up-button']"),
              login_btn:  !!document.querySelector("[data-testid='login-button']"),
              my_account: !!document.querySelector("[data-testid*='account' i], [aria-label*='my account' i]"),
              balance:    !!document.querySelector("[data-testid*='balance' i], [class*='balance' i]"),
              logout:     !!document.querySelector("[data-testid*='logout' i], [aria-label*='logout' i]"),
            })
        """)
        print(f"\nPost-login DOM state:")
        print(f"  signup_btn visible: {status['signup_btn']}  (True = still logged OUT)")
        print(f"  login_btn visible : {status['login_btn']}   (True = still logged OUT)")
        print(f"  my_account link   : {status['my_account']}  (True = logged IN)")
        print(f"  balance widget    : {status['balance']}     (True = logged IN)")
        print(f"  logout link       : {status['logout']}      (True = logged IN)")

        logged_in = (status['my_account'] or status['balance'] or status['logout']) \
            and not (status['signup_btn'] and status['login_btn'])
        print(f"\n=== VERDICT: logged_in = {logged_in} ===")

        print(f"\nScreenshots saved to {OUT}:")
        for f2 in sorted(OUT.glob("diag_login_*.jpg")):
            print(f"  - {f2.name}  ({f2.stat().st_size//1024} KB)")

        return 0 if logged_in else 1
    finally:
        try:
            if browser: await browser.close()
        except Exception: pass
        try:
            if pw: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
