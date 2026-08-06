"""
Iter 203 — Best-effort scraper for Betway's *Upcoming events* lists.

We hit ``/sports/all/today`` and ``/sports/all/tomorrow`` on the en-ca
Betway product and pull every visible event card (home + away + kickoff
+ league).  Each event then gets cross-matched against the NDAKUBET
schedule (API-Sports primary, BetsAPI fallback) so the Coach page can
show a fully-loaded prediction card per upcoming event.

We don't try to pull odds here — the Coach page already knows the
NDAKUBET fair-value odds, and the Betway odds are surfaced from a slip
once the user actually places a bet.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from betway_automation import (
    _launch, _safe_click, SELECTORS, DEFAULT_HEADLESS, DEFAULT_SLOWMO_MS,
)
from betway_my_bets_scraper import _login as _login_modal

logger = logging.getLogger(__name__)

BETWAY_LOGIN_URL = os.environ.get("BETWAY_LOGIN_URL", "https://betway.com/g/en-ca/").strip()
# The en-ca product doesn't have separate today/tomorrow URLs — both are
# under the main Soccer category page in the "Upcoming" tab.  We scrape
# it once and filter client-side by the "Today" / "Tomorrow" prefix on
# each card's kickoff label.
BETWAY_UPCOMING_TODAY_URL = os.environ.get(
    "BETWAY_UPCOMING_TODAY_URL",
    "https://betway.com/g/en-ca/sports/cat/soccer",
).strip()
BETWAY_UPCOMING_TOMORROW_URL = os.environ.get(
    "BETWAY_UPCOMING_TOMORROW_URL",
    "https://betway.com/g/en-ca/sports/cat/soccer",
).strip()


async def _scrape_event_list(page, day_filter: str = "today") -> List[Dict[str, Any]]:
    """
    Pull every visible soccer event on the Betway category page,
    filtered to the requested day (``today`` | ``tomorrow``).

    Uses the discovered en-ca selectors:
      [data-testid="event-info-wrapper"]              — one wrapper per match
      [data-testid="event-table-time-period"]         — kickoff text ("Today 7:10 PM")
      [data-testid="outcome-price-value"]             — American odds (3 per 1X2 row)
      [data-testid="table-subheader-title"]           — league header for the
                                                        surrounding event-table section
    """
    js = """
    (dayFilter) => {
      // Each event card uses `event-info-wrapper` for the kickoff label
      // + market count, but the team names live in the *parent* row
      // alongside the 1X2 outcomes.  Walk up one level to get the full
      // row.
      const wrappers = Array.from(document.querySelectorAll('[data-testid="event-info-wrapper"]'));
      const rows = wrappers.map(w => w.parentElement).filter(Boolean);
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
      const out = [];
      const seen = new Set();
      rows.forEach(row => {
        const text = (row.innerText || '').replace(/\\u00a0/g, ' ');
        const tEl = row.querySelector('[data-testid="event-table-time-period"]');
        const kickoff_text = (tEl ? tEl.innerText : '').trim();
        if (!kickoff_text) return;
        const isToday = /^today\\b/i.test(kickoff_text);
        const isTomorrow = /^tomorrow\\b/i.test(kickoff_text);
        if (dayFilter === 'today' && !isToday) return;
        if (dayFilter === 'tomorrow' && !isTomorrow) return;

        // The row's innerText is line-separated: "Home\\nAway\\n-750\\n+800\\n+1600\\nToday H:MM PM\\nMore Bets"
        const lines = text.split(/\\n+/).map(s => s.trim()).filter(Boolean);
        // First two non-numeric lines are team names.
        const teams = lines.filter(l => !/^[+\\-]?\\d+(?:\\.\\d+)?$/.test(l)
                                    && !/^(today|tomorrow|more bets|opt in)/i.test(l));
        if (teams.length < 2) return;
        const home = teams[0];
        const away = teams[1];
        if (!home || !away || home === away) return;
        const k = home + '|' + away + '|' + kickoff_text;
        if (seen.has(k)) return;
        seen.add(k);
        // American odds — first 3 numeric lines.
        const numLines = lines.filter(l => /^[+\\-]?\\d+(?:\\.\\d+)?$/.test(l)).slice(0, 3);
        const decimalOdds = numLines.map(amToDec);
        // League — walk up to the surrounding section subheader.
        let league = null;
        let p = row;
        for (let i = 0; i < 10 && p; i++) {
          const hdr = p.querySelector ? p.querySelector('[data-testid="table-subheader-title"], [data-testid="table-header-title"]') : null;
          if (hdr && (hdr.innerText||'').trim()) { league = hdr.innerText.trim(); break; }
          p = p.parentElement;
        }
        out.push({
          home_team: home, away_team: away,
          kickoff_text: kickoff_text, league: league,
          odds_1x2: decimalOdds.length === 3 ? decimalOdds.map(v => v ? Math.round(v*100)/100 : null) : null,
        });
      });
      return out;
    }
    """
    try:
        events = await page.evaluate(js, day_filter)
    except Exception as e:
        logger.warning(f"Upcoming events scrape errored: {e}")
        return []
    return events


async def fetch_upcoming(day: str = "today", *, headless: Optional[bool] = None,
                        slowmo_ms: Optional[int] = None) -> Dict[str, Any]:
    """
    Returns ``{"ok": bool, "day": "today"|"tomorrow", "events": [...]}``.
    Each event has home_team, away_team, kickoff_text, league, odds_1x2.
    """
    res: Dict[str, Any] = {
        "ok": False, "day": day, "events": [],
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "message": "",
    }
    target = BETWAY_UPCOMING_TODAY_URL if day == "today" else BETWAY_UPCOMING_TOMORROW_URL
    username = os.environ.get("BETWAY_USERNAME", "").strip()
    password = os.environ.get("BETWAY_PASSWORD", "").strip()

    h = DEFAULT_HEADLESS if headless is None else headless
    s = DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms

    pw = browser = page = None
    try:
        pw, browser, page = await _launch(h, s)
        await page.goto(BETWAY_LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(2)
        await _safe_click(page, SELECTORS["cookie_accept"], timeout=2000)
        # Login is optional for upcoming pages — but it keeps the user's
        # localised odds / market preferences correct.
        if username and password:
            try:
                await _login_modal(page, username, password)
                await asyncio.sleep(5)
            except Exception:
                pass

        await page.goto(target, wait_until="domcontentloaded", timeout=60000)
        await asyncio.sleep(6)
        # Scroll the full page to trigger lazy-load.
        try:
            for _ in range(3):
                await page.evaluate("window.scrollBy(0, window.innerHeight)")
                await asyncio.sleep(1.2)
            await page.evaluate("window.scrollTo(0, 0)")
            await asyncio.sleep(1)
        except Exception:
            pass

        events = await _scrape_event_list(page, day_filter=day)
        res["events"] = events
        res["ok"] = True
        res["message"] = f"Fetched {len(events)} upcoming events."
    except Exception as e:
        logger.warning(f"fetch_upcoming({day}) failed: {e}")
        res["message"] = f"Scraper error: {e}"
    finally:
        try:
            if browser:
                await browser.close()
            if pw:
                await pw.stop()
        except Exception:
            pass
    return res
