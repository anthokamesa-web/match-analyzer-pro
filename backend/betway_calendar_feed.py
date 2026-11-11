"""Betway Calendar + /all tab network-feed capture.

Two read-only sources that supplement the per-league DOM scraper:

* ``capture_calendar_feed`` — opens the public soccer calendar, lets the
  SPA fire its ``getUpcoming`` and ``getEvents`` XHRs, then stitches the
  responses into (home, away, kickoff, odds) rows.  Rows whose
  ``(SubCategoryName, GroupName)`` does not match the
  ``betway_supported_leagues`` whitelist (via its country + aliases)
  are dropped so we never auto-add new leagues.  Covers the next ~24h.

* ``capture_all_tab_feed`` — loads the soccer "All" page and parses the
  ``getCategoryDetails`` response.  Returns the set of whitelisted
  (country, league) pairs whose ``FixturesCount > 0`` so the per-league
  scraper can trust the signal.  Also returns the raw count table for
  diagnostics.

Both helpers run inside an existing Playwright *context* (the same
browser the scraper spins up) and apply a short soft budget.  They
never raise — every error is caught and returned on the result dict so
callers can log + fall back cleanly.

NO BETS PLACED.  Read-only.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from playwright.async_api import BrowserContext

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public URLs & budgets
# ---------------------------------------------------------------------------
CALENDAR_URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"
ALL_URL = "https://betway.com/g/en-ca/sports/cat/soccer/all"

# Soft timers — do NOT block the scraper if Betway is slow.
_GOTO_TIMEOUT_MS = 30_000
_IDLE_WAIT_S = 16
_SCROLL_STEPS = 6
_SCROLL_WAIT_S = 1.5
_SETTLE_S = 5

# Matches the normalisation `betway_supported_leagues._key` uses so our
# whitelist lookups line up without having to import it here.
_WS_RE = re.compile(r"[^a-z0-9]+")


def _norm_key(value: Optional[str]) -> str:
    if not value:
        return ""
    return _WS_RE.sub("", value.lower())


def _match_whitelist(
    country: Optional[str],
    league: Optional[str],
    whitelist: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Return the whitelist row for (country, league) matching either
    the Betway name or any app alias.  International competitions
    ignore the country dimension.  Returns ``None`` when no match.
    """
    if not league:
        return None
    nk = _norm_key(league)
    if not nk:
        return None
    intl = whitelist.get("intl") or {}
    if nk in intl:
        return intl[nk]
    ck = _norm_key(country)
    if ck:
        by_country = whitelist.get("by_country") or {}
        row = by_country.get((ck, nk))
        if row is not None:
            return row
        # Country-key fuzziness — the whitelist normalises e.g. "USA"
        # vs "United States" to the same bucket, which we can't replay
        # without pulling the full helper.  Accept "international club"
        # as a soft match on intl competitions.
        if ck in ("internationalclub", "international") and nk in intl:
            return intl[nk]
    return None


# ---------------------------------------------------------------------------
# Odds formatting helpers (produce the same card shape the DOM scraper emits)

async def _fresh_context_like(context: BrowserContext) -> BrowserContext:
    """Open a fresh BrowserContext on the same Browser as ``context``,
    carrying the critical kwargs (proxy, UA, locale, timezone) so our
    captures run with the scraper's identity but a clean cookie jar.
    """
    browser = context.browser
    if browser is None:
        return context
    ctx_kwargs: Dict[str, Any] = dict(
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1920, "height": 1080},
        locale="en-CA",
        timezone_id="America/Toronto",
    )
    srv = os.environ.get("BETWAY_PROXY_SERVER", "").strip()
    if srv:
        proxy_cfg: Dict[str, Any] = {"server": srv}
        pu = os.environ.get("BETWAY_PROXY_USERNAME", "").strip()
        pp = os.environ.get("BETWAY_PROXY_PASSWORD", "").strip()
        if pu:
            proxy_cfg["username"] = pu
        if pp:
            proxy_cfg["password"] = pp
        ctx_kwargs["proxy"] = proxy_cfg
    return await browser.new_context(**ctx_kwargs)


# ---------------------------------------------------------------------------
def _decimal_to_american(d: Optional[float]) -> str:
    try:
        d = float(d)
    except Exception:
        return ""
    if d <= 1.0:
        return ""
    if d >= 2.0:
        return f"+{int(round((d - 1) * 100))}"
    return f"-{int(round(100 / (d - 1)))}"


def _build_card(home: str, away: str,
                h_dec: Optional[float], d_dec: Optional[float],
                a_dec: Optional[float], kickoff_iso: Optional[str],
                event_id: Optional[int]) -> Dict[str, Any]:
    h_am = _decimal_to_american(h_dec)
    d_am = _decimal_to_american(d_dec)
    a_am = _decimal_to_american(a_dec)
    raw = f"{home} | {away} | {h_am} | {d_am} | {a_am}"
    norm = _WS_RE.sub(" ", f"{home} {away} {h_am} {d_am}".lower()).strip()
    return {
        "href": "",
        "raw": raw,
        "norm": norm,
        "home": home,
        "away": away,
        "home_odds_decimal": float(h_dec or 0) or None,
        "draw_odds_decimal": float(d_dec or 0) or None,
        "away_odds_decimal": float(a_dec or 0) or None,
        "home_odds_american": h_am,
        "draw_odds_american": d_am,
        "away_odds_american": a_am,
        "kickoff_iso": kickoff_iso or "",
        "betway_event_id": event_id,
        "source": "calendar_feed",
    }


# ---------------------------------------------------------------------------
# Source A — Calendar
# ---------------------------------------------------------------------------
async def capture_calendar_feed(
    context: BrowserContext,
    whitelist: Dict[str, Any],
) -> Dict[str, Any]:
    """Visit the soccer /calendar page, capture getUpcoming + getEvents,
    stitch them, whitelist-filter and group by the whitelist row's
    ``betway_name`` (lower-case).

    Opens a FRESH BrowserContext on the same browser (inheriting the
    proxy + UA kwargs) so cookies / state from the scraper's shared
    session can't suppress Betway's Upcoming API.
    """
    stats: Dict[str, Any] = {
        "events_by_league": {},    # betway_name_lower -> [card, ...]
        "raw_event_count": 0,
        "whitelisted_event_count": 0,
        "filtered_out_event_count": 0,
        "league_count": 0,
        "country_count": 0,
        "took_s": 0.0,
        "error": None,
        "endpoints_seen": [],
        "covered_pairs": set(),   # (country_norm, league_norm) with kickoff<24h
    }
    t0 = time.monotonic()
    upcoming: List[Dict[str, Any]] = []
    tables: Dict[str, Dict[str, Any]] = {}
    events_detail: Dict[int, Dict[str, Any]] = {}
    outcomes_by_market: Dict[int, List[Dict[str, Any]]] = {}
    markets_by_event: Dict[int, List[Dict[str, Any]]] = {}

    fresh_ctx = None
    page = None
    try:
        # Build a fresh context on the same browser so the warm-up /
        # discovery cookies on `context` don't skew Betway's response.
        fresh_ctx = await _fresh_context_like(context)
        page = await fresh_ctx.new_page()

        async def on_response(resp):
            u = resp.url
            if "/api/sports/content/" not in u:
                return
            name_m = re.search(r"content/(\w+)", u)
            if not name_m:
                return
            name = name_m.group(1)
            if name not in ("getUpcoming", "getEvents"):
                return
            try:
                body = await resp.body()
            except Exception:
                return
            if not body:
                return
            try:
                j = json.loads(body.decode("utf-8", errors="ignore"))
            except Exception:
                return
            stats["endpoints_seen"].append(name)
            if name == "getUpcoming":
                for summary in (j.get("EventSummaries") or []):
                    if summary.get("IsOutright"):
                        continue
                    upcoming.append(summary)
                for t in (j.get("EventTables") or []):
                    k = t.get("Key")
                    if k:
                        tables[k] = t
            elif name == "getEvents":
                for ev in (j.get("Events") or []):
                    events_detail[int(ev["Id"])] = ev
                for m in (j.get("Markets") or []):
                    eid = int(m.get("EventId") or 0)
                    if eid:
                        markets_by_event.setdefault(eid, []).append(m)
                for oc in (j.get("Outcomes") or []):
                    mid = int(oc.get("MarketId") or 0)
                    if mid:
                        outcomes_by_market.setdefault(mid, []).append(oc)

        page.on("response", lambda r: asyncio.create_task(on_response(r)))

        try:
            await page.goto(CALENDAR_URL, wait_until="domcontentloaded",
                            timeout=_GOTO_TIMEOUT_MS)
        except Exception as e:
            stats["error"] = f"goto failed: {e}"
            return stats
        await asyncio.sleep(_IDLE_WAIT_S)
        for i in range(_SCROLL_STEPS):
            try:
                await page.evaluate(f"window.scrollTo(0, {700*(i+1)})")
            except Exception:
                break
            await asyncio.sleep(_SCROLL_WAIT_S)
        await asyncio.sleep(_SETTLE_S)
    except Exception as e:
        stats["error"] = f"capture crashed: {e}"
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        if fresh_ctx is not None and fresh_ctx is not context:
            try:
                await fresh_ctx.close()
            except Exception:
                pass

    stats["raw_event_count"] = len(upcoming)

    # Stitch: EventSummary + EventTable -> country/league + odds
    now = time.time()
    cutoff_24h = now + 24 * 3600
    for summary in upcoming:
        eid = int(summary.get("EventId") or 0)
        key = summary.get("EventTableKey")
        tbl = tables.get(key) or {}
        country = tbl.get("Header") or ""
        league = tbl.get("SubHeader") or ""
        row = _match_whitelist(country, league, whitelist)
        if row is None:
            stats["filtered_out_event_count"] += 1
            continue
        detail = events_detail.get(eid) or {}
        home = detail.get("HomeTeamName") or ""
        away = detail.get("AwayTeamName") or ""
        if not home or not away:
            # No getEvents payload for this ID (odds fetch didn't fire).
            # Still record the fixture with teams best-effort from event name.
            name = detail.get("EventName") or ""
            if " - " in name:
                home, _, away = name.partition(" - ")
            if not (home and away):
                stats["filtered_out_event_count"] += 1
                continue
        # Resolve 1X2 odds from Win/Draw/Win market, if captured.
        h_dec = d_dec = a_dec = None
        for m in markets_by_event.get(eid, []):
            if (m.get("Title") or "").lower() in ("win/draw/win", "win-draw-win"):
                groups = m.get("OutcomeGroups") or {}
                # Each group maps "home"|"draw"|"away" -> {OutcomeIds: [id]}
                outcomes = outcomes_by_market.get(int(m.get("Id") or 0), [])
                by_id = {int(o.get("Id") or 0): o for o in outcomes}
                def _pick(g: str) -> Optional[float]:
                    grp = groups.get(g) or {}
                    for oid in (grp.get("OutcomeIds") or []):
                        oc = by_id.get(int(oid))
                        if oc:
                            return oc.get("OddsDecimal")
                    return None
                h_dec = _pick("home")
                d_dec = _pick("draw")
                a_dec = _pick("away")
                break

        kickoff = summary.get("StartTime") or detail.get("Date")
        card = _build_card(home.strip(), away.strip(), h_dec, d_dec, a_dec,
                           kickoff, eid)

        bw_name = (row.get("betway_name") or league or "").strip().lower()
        if not bw_name:
            continue
        stats["events_by_league"].setdefault(bw_name, []).append(card)
        stats["whitelisted_event_count"] += 1
        # Track pairs with kickoff within the next 24h (used downstream
        # to decide if per-league scraper still needs to open the page).
        try:
            if isinstance(kickoff, str) and len(kickoff) >= 16:
                # ISO "2026-11-11T18:30:00" — add Z/UTC implicit
                from datetime import datetime
                ko = datetime.fromisoformat(kickoff.replace("Z", "")).timestamp()
                if ko < cutoff_24h:
                    stats["covered_pairs"].add(
                        (_norm_key(row.get("country")), _norm_key(bw_name))
                    )
        except Exception:
            pass

    stats["league_count"] = len(stats["events_by_league"])
    stats["country_count"] = len({
        _norm_key(row.get("country"))
        for bw_name in stats["events_by_league"]
        for row in [_match_whitelist(None, bw_name, whitelist)] if row
    })
    stats["took_s"] = time.monotonic() - t0
    return stats


# ---------------------------------------------------------------------------
# Source B — /all tab (getCategoryDetails)
# ---------------------------------------------------------------------------
async def capture_all_tab_feed(
    context: BrowserContext,
    whitelist: Dict[str, Any],
) -> Dict[str, Any]:
    """Visit the soccer /all page, parse getCategoryDetails, return the
    whitelisted (country, league) pairs with ``FixturesCount > 0``."""
    stats: Dict[str, Any] = {
        "seen_pairs": set(),                  # (country_norm, bw_name_lower)
        "seen_bw_names": set(),               # just the betway_name_lower
        "seen_league_count": 0,
        "filtered_out_league_count": 0,       # groups with Fx>0 not whitelisted
        "total_leagues_in_feed": 0,
        "took_s": 0.0,
        "error": None,
        "fixture_counts_by_league": {},       # (country, bw_name_lower) -> fx
    }
    t0 = time.monotonic()
    details: Optional[Dict[str, Any]] = None

    fresh_ctx = None
    page = None
    try:
        fresh_ctx = await _fresh_context_like(context)
        page = await fresh_ctx.new_page()

        async def on_response(resp):
            if "getCategoryDetails" not in resp.url:
                return
            try:
                body = await resp.body()
            except Exception:
                return
            if not body:
                return
            try:
                j = json.loads(body.decode("utf-8", errors="ignore"))
            except Exception:
                return
            nonlocal_ptr["payload"] = j

        nonlocal_ptr: Dict[str, Any] = {"payload": None}
        page.on("response", lambda r: asyncio.create_task(on_response(r)))

        try:
            await page.goto(ALL_URL, wait_until="domcontentloaded",
                            timeout=_GOTO_TIMEOUT_MS)
        except Exception as e:
            stats["error"] = f"goto failed: {e}"
            return stats
        await asyncio.sleep(10)
        details = nonlocal_ptr.get("payload")
    except Exception as e:
        stats["error"] = f"capture crashed: {e}"
    finally:
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        if fresh_ctx is not None and fresh_ctx is not context:
            try:
                await fresh_ctx.close()
            except Exception:
                pass

    if not details or not isinstance(details, dict):
        if stats["error"] is None:
            stats["error"] = "no getCategoryDetails payload captured"
        stats["took_s"] = time.monotonic() - t0
        return stats

    for sub in (details.get("SubCategories") or []):
        country = sub.get("SubCategoryName") or ""
        for group in (sub.get("Groups") or []):
            fx = int(group.get("FixturesCount") or 0)
            if fx <= 0:
                continue
            stats["total_leagues_in_feed"] += 1
            league = group.get("GroupName") or ""
            row = _match_whitelist(country, league, whitelist)
            if row is None:
                stats["filtered_out_league_count"] += 1
                continue
            bw = (row.get("betway_name") or league).strip().lower()
            ck = _norm_key(row.get("country"))
            stats["seen_pairs"].add((ck, bw))
            stats["seen_bw_names"].add(bw)
            stats["fixture_counts_by_league"][(ck, bw)] = fx
    stats["seen_league_count"] = len(stats["seen_pairs"])
    stats["took_s"] = time.monotonic() - t0
    return stats
