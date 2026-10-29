"""
Iter 202b — Best-effort scraper for *My Open Bets* on Betway.

Reuses the Playwright launch + selector helpers from ``betway_automation``
so we don't fork the cookie-accept / login flow.  Then navigates to
``/my-bets/open`` and extracts whatever bet slips are visible.

This is *best-effort* — Betway runs aggressive bot-detection and rotates
their DOM frequently.  When scraping fails for any reason (CAPTCHA, IP
block, layout change, missing creds), the caller falls back to the
manual-entry flow on the same coach page.

Returns
-------
::

    {
        "ok": True | False,
        "fetched_at": iso8601,
        "slips": [
            {
                "external_ref": str?,         # Betway slip ID if visible
                "placed_at": iso8601?,        # if we can parse it
                "stake": float?,
                "stake_currency": str?,
                "potential_payout": float?,
                "cashout_offered": float?,
                "legs": [
                    {"home_team": str, "away_team": str,
                     "market": str, "selection": str, "odds": float}
                ]
            }, ...
        ],
        "message": str,
        "screenshot_b64": str?,               # only if debug=True or on failure
    }
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from betway_automation import (
    _launch_classic_desktop as _launch,
    _safe_click, _safe_fill, _find_first, _screenshot_b64,
    SELECTORS, DEFAULT_HEADLESS, DEFAULT_SLOWMO_MS,
)
# Bet Coach is pinned to the classic desktop Chrome 138 profile.
# See `_launch_classic_desktop` in betway_automation.py for the rationale.

logger = logging.getLogger(__name__)


BETWAY_LOGIN_URL = os.environ.get("BETWAY_LOGIN_URL", "https://betway.com/g/en-ca/").strip()
BETWAY_MY_BETS_URL = os.environ.get(
    "BETWAY_MY_BETS_URL",
    "https://betway.com/g/en-ca/sports/my-bets/active"
).strip()


async def _login(page, username: str, password: str) -> bool:
    """Open the en-ca login modal and fill the form.  Returns True on success."""
    # Dismiss cookie banner if present.
    await _safe_click(page, SELECTORS["cookie_accept"], timeout=2000)
    await asyncio.sleep(0.4)

    # The en-ca site exposes the login button as `[data-testid="login-button"]`.
    # Click it to mount the login modal (a React portal under <body>).
    clicked = False
    for sel in ('[data-testid="login-button"]', 'button:has-text("Log In")',
                'a:has-text("Log In")'):
        try:
            await page.locator(sel).first.click(timeout=4000)
            clicked = True
            break
        except Exception:
            continue
    if not clicked:
        return False

    # Wait for the modal inputs to mount.
    try:
        await page.locator('[data-testid="username"]').wait_for(state="visible", timeout=10000)
    except Exception:
        return False

    try:
        await page.locator('[data-testid="username"]').fill(username, timeout=4000)
        await page.locator('[data-testid="password"]').fill(password, timeout=4000)
    except Exception:
        return False

    # Submit by pressing Enter; the modal's submit button doesn't have a
    # stable test id but Enter on the password field reliably triggers it.
    try:
        await page.locator('[data-testid="password"]').press("Enter", timeout=3000)
    except Exception:
        pass
    # Fall-through: hunt for a visible "Log In" button inside the modal.
    try:
        await page.locator('[role="dialog"] button:has-text("Log In")').first.click(timeout=3000)
    except Exception:
        pass

    await asyncio.sleep(4)
    return True


async def _scrape_visible_slips(page) -> List[Dict[str, Any]]:
    """
    Parse Betway en-ca My Bets active page using the discovered testids:

      [data-testid="my-bets-item-header"]                        — card root
      [data-testid="my-bets-item-header-accumulator-name"]       — slip title
      [data-testid="my-bets-common-odds"]                        — American odds
      [data-testid^="my-bets-item-body-event-block-"]            — per event
        [data-testid="my-bets-item-body-event-name"]             — "Home - Away"
        [data-testid="my-bets-item-body-event-time"]             — kickoff
        [data-testid^="my-bets-item-body-event-leg-"]            — per leg
          [data-testid="my-bets-common-outcome-name"]            — selection
          [data-testid="my-bets-common-market-name"]             — market
    """
    js = """
    () => {
      // American odds → decimal.
      function amToDec(s) {
        if (!s) return null;
        const m = String(s).match(/([+\\-]?\\d+)/);
        if (!m) return null;
        const n = parseInt(m[1], 10);
        if (!Number.isFinite(n)) return null;
        if (n > 0) return 1 + n / 100;
        if (n < 0) return 1 + 100 / Math.abs(n);
        return 1;
      }
      function parseMoneyText(t) {
        if (!t) return null;
        const m = t.match(/([A-Z]{2,4}|\\$|€|£)?\\s*([0-9][0-9,]*(?:\\.[0-9]{1,2})?)/);
        if (!m) return null;
        const val = parseFloat(m[2].replace(/,/g, ''));
        return Number.isFinite(val) ? val : null;
      }

      // Iter 229 — Betway changed the card wrapper away from
      // `class*="relative"` to a unique per-card testid like
      // `my-bets-item-1PTA-L1GW-JA2M-EQ7D`.  Traverse up to the nearest
      // such ancestor (excluding the header / body / footer sub-testids)
      // and fall back to the legacy "relative" class for older builds.
      const headers = Array.from(document.querySelectorAll('[data-testid="my-bets-item-header"]'));
      const cards = headers.map(h => {
        let p = h;
        for (let i = 0; i < 10; i++) {
          p = p.parentElement;
          if (!p) break;
          const t = p.getAttribute('data-testid') || '';
          if (/^my-bets-item-[A-Z0-9]+-[A-Z0-9]+/.test(t)) return p;
        }
        return h.closest('[class*="relative"]') || h.parentElement;
      });

      return cards.map(card => {
        const text = card.innerText || '';
        const titleEl = card.querySelector('[data-testid="my-bets-item-header-accumulator-name"]');
        const oddsEl = card.querySelector('[data-testid="my-bets-common-odds"]');
        const accumulatorName = titleEl ? titleEl.innerText.trim() : '';
        const totalOddsDecimal = oddsEl ? amToDec(oddsEl.innerText) : null;

        // Pull stake + return.  Prefer the dedicated testids that
        // Betway exposes now (`my-bets-item-footer-stake` /
        // `-payout`); fall back to text-regex for older builds.
        let stake = null, payout = null, cashout = null;
        const stakeTestid = card.querySelector('[data-testid="my-bets-item-footer-stake"]');
        const payoutTestid = card.querySelector('[data-testid="my-bets-item-footer-payout"]');
        const stakeMatch = stakeTestid
            ? stakeTestid.innerText.match(/\\$?([0-9][0-9,]*(?:\\.[0-9]{1,2})?)/)
            : text.match(/Stake\\s*\\$?([0-9][0-9,]*(?:\\.[0-9]{1,2})?)/i);
        const returnMatch = payoutTestid
            ? payoutTestid.innerText.match(/\\$?([0-9][0-9,]*(?:\\.[0-9]{1,2})?)/)
            : text.match(/Return\\s*\\$?([0-9][0-9,]*(?:\\.[0-9]{1,2})?)/i);
        const cashoutMatch = text.match(/Cash\\s*Out\\s*\\$?([0-9][0-9,]*(?:\\.[0-9]{1,2})?)/i);
        if (stakeMatch) stake = parseFloat(stakeMatch[1].replace(/,/g, ''));
        if (returnMatch) payout = parseFloat(returnMatch[1].replace(/,/g, ''));
        if (cashoutMatch) cashout = parseFloat(cashoutMatch[1].replace(/,/g, ''));

        // Walk each event block.
        const eventBlocks = card.querySelectorAll('[data-testid^="my-bets-item-body-event-block-"]');
        const legs = [];
        eventBlocks.forEach(eb => {
          const evName = (eb.querySelector('[data-testid="my-bets-item-body-event-name"]')?.innerText || '').trim();
          const evTime = (eb.querySelector('[data-testid="my-bets-item-body-event-time"]')?.innerText || '').trim();
          let homeTeam = null, awayTeam = null;
          // Format: "Home - Away" or "Home v Away"
          const m = evName.match(/^(.+?)\\s*[-–v]\\s*(.+)$/);
          if (m) { homeTeam = m[1].trim(); awayTeam = m[2].trim(); }
          const legRows = eb.querySelectorAll('[data-testid^="my-bets-item-body-event-leg-"]');
          legRows.forEach(lr => {
            const selection = (lr.querySelector('[data-testid="my-bets-common-outcome-name"]')?.innerText || '').replace(/:\\s*$/, '').trim();
            const market = (lr.querySelector('[data-testid="my-bets-common-market-name"]')?.innerText || '').trim();
            legs.push({
              home_team: homeTeam,
              away_team: awayTeam,
              market: market,
              selection: selection,
              kickoff_text: evTime,
            });
          });
        });

        return {
          accumulator_name: accumulatorName,
          total_decimal_odds: totalOddsDecimal,
          stake: stake,
          potential_payout: payout,
          cashout_offered: cashout,
          legs: legs,
        };
      }).filter(s => s.legs.length > 0);
    }
    """
    try:
        cards = await page.evaluate(js)
    except Exception as e:
        logger.warning(f"My Bets scrape JS errored: {e}")
        return []

    out: List[Dict[str, Any]] = []
    for c in cards:
        legs = []
        n_legs = max(1, len(c.get("legs") or []))
        # Per-leg odds aren't shown directly on the card — we approximate
        # them as the n-th root of the total decimal odds (equal-weighted
        # per leg).  This is a coarse approximation but lets the engine
        # compute implied probabilities; users can adjust manually.
        total_dec = c.get("total_decimal_odds") or 1.0
        per_leg = total_dec ** (1.0 / n_legs) if total_dec > 1 else 1.85
        for lg in c.get("legs") or []:
            if not (lg.get("home_team") and lg.get("away_team")):
                continue
            legs.append({
                "home_team": lg["home_team"],
                "away_team": lg["away_team"],
                "market": lg.get("market") or "Unknown",
                "selection": lg.get("selection") or "?",
                "odds": round(per_leg, 2),
            })
        if not legs:
            continue
        out.append({
            "external_ref": c.get("accumulator_name"),
            "stake": c.get("stake"),
            "stake_currency": "CAD",            # en-ca region
            "potential_payout": c.get("potential_payout"),
            "cashout_offered": c.get("cashout_offered"),
            "legs": legs,
        })
    return out


def _split_market_selection(raw: str) -> tuple:
    if not raw:
        return None, None
    # Patterns: "Match Result: Home", "BTTS - Yes", "Over 2.5 — Over"
    for sep in [":", " - ", " — ", " — ", "|"]:
        if sep in raw:
            parts = raw.split(sep, 1)
            return parts[0].strip(), parts[1].strip()
    # No separator — assume single word
    return raw.strip(), raw.strip()


async def fetch_my_open_bets(
    *, headless: Optional[bool] = None, slowmo_ms: Optional[int] = None,
    debug: bool = False, username: Optional[str] = None,
    password: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Best-effort scrape of the user's open Betway bet slips.

    ``username`` / ``password`` default to BETWAY_USERNAME / BETWAY_PASSWORD.

    Returns ``{"ok": False, "message": "..."}`` on any failure.
    """
    result: Dict[str, Any] = {
        "ok": False,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "slips": [],
        "message": "",
    }
    username = (username or os.environ.get("BETWAY_USERNAME", "")).strip()
    password = (password or os.environ.get("BETWAY_PASSWORD", "")).strip()
    my_bets_url = BETWAY_MY_BETS_URL or BETWAY_LOGIN_URL.rstrip("/") + "/my-bets/open"
    if not (username and password):
        result["message"] = "BETWAY_USERNAME/BETWAY_PASSWORD not configured in backend/.env."
        return result

    h = DEFAULT_HEADLESS if headless is None else headless
    s = DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms

    pw = browser = page = None
    try:
        pw, browser, page = await _launch(h, s)

        await page.goto(BETWAY_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(2)

        # CAPTCHA / Cloudflare?
        if await _find_first(page, SELECTORS["captcha_iframe"], timeout=1200):
            result["message"] = "Betway served a CAPTCHA — automated scraping blocked."
            if debug:
                result["screenshot_b64"] = await _screenshot_b64(page)
            return result

        ok = await _login(page, username, password)
        if not ok:
            result["message"] = "Could not fill the Betway login form."
            if debug:
                result["screenshot_b64"] = await _screenshot_b64(page)
            return result

        # Wait for nav post-login (3-8 s typical with their SPA).
        await asyncio.sleep(6)
        await page.goto(my_bets_url, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(8)
        # Scroll to trigger any lazy-loaded cards.
        try:
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(2)
            await page.evaluate("window.scrollTo(0, 0)")
            await asyncio.sleep(1)
        except Exception:
            pass

        # Best-effort wait for at least one card header to mount.
        try:
            await page.locator('[data-testid="my-bets-item-header"]').first.wait_for(
                state="visible", timeout=15000
            )
        except Exception:
            pass

        slips = await _scrape_visible_slips(page)
        result["slips"] = slips
        result["ok"] = True
        result["message"] = f"Fetched {len(slips)} open slip(s)."
        if debug:
            result["screenshot_b64"] = await _screenshot_b64(page)
    except Exception as e:
        logger.warning(f"fetch_my_open_bets failed: {e}")
        result["message"] = f"Scraper error: {e}"
        if page and debug:
            try:
                result["screenshot_b64"] = await _screenshot_b64(page)
            except Exception:
                pass
    finally:
        try:
            if browser:
                await browser.close()
            if pw:
                await pw.stop()
        except Exception:
            pass
    return result
