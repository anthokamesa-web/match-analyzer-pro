"""NDAKUBET Local Session Bridge — backend-side runner.

2026-12-19.  Bridge-mode companion entrypoint.  Autopilot, Bet Slip,
Autonomous Bets, the Progressive Strategy and both the X5 / T20
rollover schedulers all enter via ``betway_automation.run_betway_parlay``,
which dispatches here as soon as ``companion_mode(user_id) == "bridge"``.

This runner uses the **same selectors and the same placement-check
helpers as the CDP path** (``betway_automation.SELECTORS`` and
``check_odds_band`` / ``check_require_all_legs``).  Only the transport
changes: every DOM read/write flows through ``bridge.exec`` in the
extension's ISOLATED world instead of a Playwright ``Page``.

Hard safety invariants:

  * **No real money moves in the test suite.**  Unit tests patch
    ``_bridge_rpc`` with a fake companion that counts every
    ``place-bets-button`` click; the only clicks that ever fire land
    on a static mock HTML button that writes to its own DOM.
  * **No verification is bypassed.**  If the extension reports
    ``bridge.paused`` (Cloudflare Turnstile, CAPTCHA, MFA or Betway
    verification) the runner stops with stage ``needs_review`` and
    Autopilot pauses so the user can finish the check manually in
    their own Chrome tab — we never click, submit, solve or hide any
    challenge.
  * **No cookies, tokens, local storage or browser identity leave
    Chrome.**  The extension runs in the ISOLATED world and the
    original Chrome tab remains the authentication authority.
  * **The CDP companion-window path and the Browserless fallback in
    ``betway_automation.py`` are byte-identical.**  The only addition
    there is a ~20-line dispatcher that branches on companion mode,
    plus the shared check helpers both runners now call.

Result-shape contract (identical to the CDP runner):

    {"success": bool, "stage": str, "message": str,
     "booking_code": str|None, "bet_id": str|None,
     "screenshot_b64": str, "skipped_selections": list[dict],
     "slip_odds": float|None, "slip_count": int|None}
"""
from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

# Share both the selector lists and the placement-check helpers with
# the CDP runner.  Importing lazily would break the mock tests (they
# need SELECTORS at module load); it's safe because betway_automation
# is already loaded in every entry point that reaches this file.
from betway_automation import (
    SEARCH_INPUT_SELECTORS,
    SELECTORS,
    _betway_market_labels,
    _league_url_path,
    _pick_variants,
    _positional_index,
    _strip_accents_lc,
    build_event_side_payload,
    build_outcome_locators,
    check_odds_band,
    check_require_all_legs,
    stored_leg_product,
)

logger = logging.getLogger("betway.bridge")

# Retry cadence for clicks / event lookup after a navigation.
RETRY_INTERVAL_S = 0.5
PAGE_RELOAD_TRIES = 3
PAGE_RELOAD_WAIT_S = 1.5
# A same-game-parlay + singles slip can list more legs than fit on screen;
# scroll the panel and re-read until every wanted leg shows, or give up.
SLIP_SCROLL_MAX_TRIES = 6
CLICK_RETRY_TIMEOUT_S = 15.0
EVENT_FIND_TIMEOUT_S = 8.0
# After opening a match, wait this long for the tab to show an /event/
# page before trusting it (a search-result click can leave the tab on
# the home page).
EVENT_PAGE_TIMEOUT_S = 10.0
# Soccer hubs scanned when there is no league page and search finds
# nothing (same fallback run_betway_parlay uses in Browserless mode).
HUB_PATHS = ("/sports/cat/soccer/calendar", "/sports/cat/soccer")
HUB_MAX_SCROLLS = 24
# Stake entry (Browserless parity): click the wager field, wait for
# Betway's on-screen keypad, tap the digits; type only if no keypad.
STAKE_FIND_TIMEOUT_S = 5.0
KEYPAD_WAIT_S = 3.0
KEY_TAP_INTERVAL_S = 0.15
# Betway slip hygiene + placement confirmation (Browserless parity:
# _clear_betslip 1s per removal, 20s confirmation window).
SLIP_SETTLE_S = 6.0
SLIP_REOPEN_SETTLE_S = 2.0    # re-read after opening a collapsed slip
BALANCE_READ_TIMEOUT_S = 8.0
BALANCE_RETRY_S = 1.5
SLIP_CLEAR_STEP_S = 1.0
SLIP_CLEAR_MAX = 40
PLACE_CONFIRM_TIMEOUT_S = 20.0
PLACE_POLL_S = 0.5
PLACE_ERROR_GRACE_S = 3.0
_sleep = asyncio.sleep


# ─── RPC transport ─────────────────────────────────────────────────
class BridgeError(RuntimeError):
    """Raised when the extension refuses or fails a bridge RPC."""

    def __init__(self, kind: str, detail: str = "", payload: Any = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.payload = payload


class BridgeClient:
    """Minimal RPC client wrapping ``routes.companion_routes._bridge_rpc``.

    Every method returns the ``result`` payload from the extension's
    ``bridge.*.result`` frame, or raises ``BridgeError`` on timeout,
    pause, bad origin, or exec exception.  All DOM mutation flows
    through ``bridge.exec`` which runs in the extension's ISOLATED
    world — the page's own scripts can't read or spoof it.
    """

    def __init__(self, user_id: str):
        self.user_id = user_id

    async def _rpc(self, frame: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        # Lazy-imported so this module stays importable in environments
        # where the FastAPI companion routes aren't registered (unit
        # tests patch this symbol directly).
        from routes import companion_routes as _cr
        try:
            reply = await _cr._bridge_rpc(self.user_id, frame, timeout=timeout)
        except RuntimeError as e:
            raise BridgeError("transport", str(e)) from e
        t = reply.get("type", "")
        if t == "bridge.paused":
            raise BridgeError("paused", reply.get("reason") or "verification")
        if t == "bridge.error":
            code = reply.get("code") or "unknown"
            extra = reply.get("detail")
            raise BridgeError("exec_failed", f"{code}: {extra}" if extra else code, reply)
        return reply

    async def navigate(self, url: str, timeout: float = 25.0) -> None:
        # The extension waits up to 20 s for the tab to finish loading.
        r = await self._rpc({"type": "bridge.navigate", "url": url}, timeout=timeout)
        if not r.get("ok"):
            reason = r.get("reason") or "ok=false"
            if reason == "load_timeout":
                # The tab is already on the URL and still loading;
                # the next lookups retry until the content is there.
                logger.warning("bridge navigate %s: load_timeout, continuing", url)
                return
            raise BridgeError("navigate_failed", reason, r)

    async def exec(self, action: str, args: Dict[str, Any] | None = None,
                   timeout: float = 20.0) -> Any:
        """Run a named DOM action packaged in the extension
        (``companion/extension/dom_actions.js``)."""
        r = await self._rpc({"type": "bridge.exec",
                             "action": action,
                             "args": args or {}}, timeout=timeout)
        return r.get("result")

    async def screenshot(self, timeout: float = 15.0) -> Optional[str]:
        try:
            r = await self._rpc({"type": "bridge.screenshot"}, timeout=timeout)
        except BridgeError:
            return None
        return r.get("data_url")

    async def status(self, timeout: float = 5.0) -> Dict[str, Any]:
        return await self._rpc({"type": "bridge.status"}, timeout=timeout)

    # ─── Composed DOM primitives (ISOLATED-world) ─────────────────
    async def click_first(self, selectors: List[Any]) -> bool:
        """Click the first visible element matched by any locator in
        the list.  Each entry may be either:

          * a plain CSS string — matches by ``querySelector`` only
          * a ``{"css": "...", "text": "..."}`` dict — matches by
            ``querySelectorAll(css)`` filtered by
            ``textContent`` substring (case-insensitive).

        Mirrors the ``[css] :has-text('v')`` race ``run_betway_parlay``
        runs through for every outcome tile — same structure, same
        order, just native ``querySelector`` on the bridge side so
        it works inside ``bridge.exec``'s ISOLATED world.
        """
        r = await self.exec("click_first", {"locators": selectors})
        return bool(isinstance(r, dict) and r.get("ok"))

    async def fill_first(self, selectors: List[str], value: str) -> bool:
        """Fill the first match from ``selectors`` with ``value``.
        Mirrors the fallback behaviour of ``_safe_fill`` on the CDP
        runner (minus the keypad fallback — bridge sites use the
        normal <input>)."""
        r = await self.exec("fill_first", {"selectors": selectors, "value": value})
        return bool(isinstance(r, dict) and r.get("ok"))

    async def text_first(self, selectors: List[str]) -> Optional[str]:
        """Return the textContent (or input .value) of the first
        matching selector, trimmed.  Mirrors ``_find_first`` + read
        on the CDP runner."""
        r = await self.exec("text_first", {"selectors": selectors})
        return r if isinstance(r, str) else None

    async def read_int(self, selectors: List[str]) -> Optional[int]:
        s = await self.text_first(selectors)
        if s is None:
            return None
        m = re.search(r"-?\d+", s)
        return int(m.group()) if m else None

    async def read_float(self, selectors: List[str]) -> Optional[float]:
        s = await self.text_first(selectors)
        if s is None:
            return None
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        return float(m.group()) if m else None


# ─── add_leg over bridge.exec ───────────────────────────────────────
def _selection_name(sel: Dict[str, Any]) -> str:
    home, away = sel.get("home_team"), sel.get("away_team")
    if home or away:
        return f"{home or '?'} vs {away or '?'} / {sel.get('pick') or '?'}"
    return str(sel.get("pick") or sel.get("market_label") or "?")


def _absolute_url(target_url: str, href: str) -> str:
    """Same rule as run_betway_parlay: a site-relative href is joined to
    the configured Betway region root."""
    if not href.startswith("/"):
        return href
    root = urlparse(target_url)
    if not root.scheme or not root.netloc:
        return href
    return f"{root.scheme}://{root.netloc}{href}"


def _distinct_sides(team_a: str, team_b: str) -> List[Dict[str, Any]]:
    """Card-finder payloads for both teams, minus any word the two names
    share ("USM Alger" / "MC Alger" both reduce to "alger", which also
    sits inside "Algeria" and would match any Algerian card).  A side
    left with no word of its own matches on its full name only."""
    sides = [p for p in (build_event_side_payload(team_a),
                         build_event_side_payload(team_b)) if p]
    if len(sides) == 2:
        shared = set(sides[0].get("tokens") or []) & set(sides[1].get("tokens") or [])
        if shared:
            sides = [{**sd, "tokens": [t for t in (sd.get("tokens") or []) if t not in shared]}
                     for sd in sides]
    return sides


def _search_terms(team_a: str, team_b: str) -> List[str]:
    """Names to type into Betway's search, best first (at most 4): a
    confirmed Betway alias, our home name, its next known name, then the
    away team."""
    def confirmed(team: str) -> str:
        try:
            from team_name_aliases import get_betway_alias
            return get_betway_alias(team) or ""
        except Exception:
            return ""

    alts = ((build_event_side_payload(team_a) or {}).get("alts") or [])[1:] if team_a else []
    other = next((a for a in alts if len(a) >= 5 and a != team_a.lower()), "")
    terms: List[str] = []
    for t in (confirmed(team_a) if team_a else "", team_a, other,
              (confirmed(team_b) or team_b) if team_b else ""):
        if t and t.lower() not in [x.lower() for x in terms]:
            terms.append(t)
    return terms[:4]


def _side_in_text(side: Dict[str, Any], txt: str) -> bool:
    """Python twin of the JS finder's per-side test (txt space-padded)."""
    for a in side.get("alts") or [side.get("full")]:
        if a and a in txt:
            return True
    return any(t and t in txt for t in side.get("tokens") or [])


def _event_path_from_id(target_url: str, event_id: Any) -> Optional[str]:
    """Betway event link built from its id, under the account's region
    root: https://betway.com/g/en-ca/ -> /g/en-ca/sports/event/<id>."""
    try:
        eid = int(event_id)
    except (TypeError, ValueError):
        return None
    path = urlparse(target_url or "").path.rstrip("/")
    if path.endswith("/sports"):
        path = path[: -len("/sports")]
    return f"{path}/sports/event/{eid}"


def _cached_event_id(team_a: str, team_b: str, league: str, country: str) -> Optional[int]:
    """Betway event id from the availability cache, only when BOTH teams
    are on the card (the cache's own score also rewards one-team cards).
    Calendar cards carry the id but often an empty href."""
    try:
        import betway_availability as ba
        if not (team_a and team_b and league):
            return None
        upd = ba._CACHE.get("updated_at") or 0
        if not upd or time.time() - upd > ba.STALENESS_UNKNOWN_S:
            return None
        sides = _distinct_sides(team_a, team_b)
        if len(sides) != 2:
            return None
        best, best_id = 0, None
        for card in ba._resolve_cards(league, country or None) or []:
            eid = card.get("betway_event_id")
            txt = " " + str(card.get("norm") or "") + " "
            if eid is None or not all(_side_in_text(sd, txt) for sd in sides):
                continue
            score = ba._score_card_for_match(team_a, team_b, card.get("norm") or "")
            if score > best:
                best, best_id = score, eid
        return best_id
    except Exception:
        return None


def _cached_event_href(team_a: str, team_b: str, league: str,
                       country: str = "", target_url: str = "") -> Optional[str]:
    """Cached event link, else one built from the cached event id."""
    try:
        from betway_availability import get_match_href
        href = get_match_href(team_a, team_b, league, country or None)
        if href:
            return href
    except Exception:
        pass
    eid = _cached_event_id(team_a, team_b, league, country)
    return _event_path_from_id(target_url, eid) if eid is not None and target_url else None


async def _on_event_page(cli: BridgeClient) -> Optional[bool]:
    """True once the attached tab shows a Betway /event/ page, False if
    it never does within EVENT_PAGE_TIMEOUT_S, None when the extension
    can't tell (download older than the page_info action)."""
    for attempt in range(int(EVENT_PAGE_TIMEOUT_S / RETRY_INTERVAL_S) + 1):
        if attempt:
            await _sleep(RETRY_INTERVAL_S)
        try:
            info = await cli.exec("page_info", {})
        except BridgeError as e:
            if "unknown_action" in (e.detail or ""):
                return None
            raise
        if not isinstance(info, dict):
            return None
        if "/event/" in str(info.get("href") or ""):
            return True
    return False


async def _arrived(cli: BridgeClient, via: str, team_a: str, team_b: str) -> bool:
    """Trust a lookup step only if the tab really reached the match page."""
    ok = await _on_event_page(cli)
    if ok is False:
        logger.warning("bridge leg %s vs %s: %s did not open the match page, trying next way",
                       team_a, team_b, via)
        return False
    return True


async def _poll_event_href(cli: BridgeClient, sides: List[Dict[str, Any]]) -> Optional[str]:
    """Run the event-card finder until it returns or EVENT_FIND_TIMEOUT_S."""
    for attempt in range(int(EVENT_FIND_TIMEOUT_S / RETRY_INTERVAL_S) + 1):
        if attempt:
            await _sleep(RETRY_INTERVAL_S)
        href = await cli.exec("find_event_href", {"sides": sides})
        if isinstance(href, str) and href:
            return href
    return None


async def _open_event_page(cli: BridgeClient, sel: Dict[str, Any],
                           target_url: str) -> Optional[str]:
    """Navigate the attached tab to the leg's Betway event page using the
    run_betway_parlay lookup order: cached event link → league page →
    search.  Returns how it got there, or None when the event wasn't found.
    """
    team_a = sel.get("home_team") or sel.get("team") or ""
    team_b = sel.get("away_team") or ""
    league = sel.get("league") or sel.get("league_name") or ""
    country = sel.get("country") or sel.get("league_country") or ""

    href = _cached_event_href(team_a, team_b, league, country, target_url)
    if href:
        await cli.navigate(_absolute_url(target_url, href))
        if await _arrived(cli, "cached_event_link", team_a, team_b):
            return "cached_event_link"

    sides = _distinct_sides(team_a, team_b)
    if not sides:
        return None

    league_path = _league_url_path(league, country)
    if league_path:
        await cli.navigate(f"{target_url.rstrip('/')}{league_path}")
        href = await _poll_event_href(cli, sides)
        if href:
            via = await _go_to_found_event(cli, target_url, href, "league_page")
            if await _arrived(cli, via, team_a, team_b):
                return via

    # Betway may list a team under another name ("La Louviere" for "RAAL La
    # Louviere"), so try each known name; the card must still match both sides.
    searched = False
    for term in _search_terms(team_a, team_b):
        if not await cli.fill_first(SEARCH_INPUT_SELECTORS, term):
            break
        searched = True
        href = await _poll_event_href(cli, sides)
        if href:
            via = await _go_to_found_event(cli, target_url, href, "search")
            if await _arrived(cli, via, team_a, team_b):
                return via
            break  # listed, but the click did not open it: use the soccer lists

    # No league page / search miss: scan the soccer hubs in the attached
    # tab, scrolling until the card shows up or the page stops growing.
    for hub in HUB_PATHS:
        await cli.navigate(f"{target_url.rstrip('/')}{hub}")
        href = await _scan_hub(cli, sides)
        if href:
            via = await _go_to_found_event(cli, target_url, href, f"hub:{hub}")
            if await _arrived(cli, via, team_a, team_b):
                return via

    logger.warning(
        "bridge leg %s vs %s (%s / %s): event not found - league_page=%s "
        "search_box=%s hubs=%s", team_a, team_b, country, league,
        league_path or "none", bool(searched), ",".join(HUB_PATHS))
    return None


async def _open_event_page_retrying(cli: BridgeClient, sel: Dict[str, Any],
                                    target_url: str) -> Optional[str]:
    """``_open_event_page``, started again when Betway reloads the page under
    it (Chrome: "Frame with ID 0 was removed").  Opening a match adds no
    pick, so repeating it is safe."""
    for attempt in range(1, PAGE_RELOAD_TRIES + 1):
        try:
            return await _open_event_page(cli, sel, target_url)
        except BridgeError as e:
            detail = str(e.detail).lower()
            reloaded = "frame" in detail and "removed" in detail
            if not reloaded or attempt == PAGE_RELOAD_TRIES:
                raise
            logger.info("bridge leg %s: page reloaded while opening, try %d",
                        _selection_name(sel), attempt + 1)
            await _sleep(PAGE_RELOAD_WAIT_S)
    return None


async def _scan_hub(cli: BridgeClient, sides: List[Dict[str, Any]]) -> Optional[str]:
    """Look for the event card on a hub page, scrolling one screen at a
    time.  Stops when found, after HUB_MAX_SCROLLS, or when the page
    height has not changed for 3 scrolls.  An extension without the
    scroll_page action (not reloaded yet) falls back to a plain poll."""
    prev_h: Any = None
    stable = 0
    for _ in range(HUB_MAX_SCROLLS + 1):
        href = await cli.exec("find_event_href", {"sides": sides})
        if isinstance(href, str) and href:
            return href
        try:
            h = await cli.exec("scroll_page", {})
        except BridgeError:
            return await _poll_event_href(cli, sides)
        await _sleep(RETRY_INTERVAL_S)
        if h == prev_h:
            stable += 1
            if stable >= 3:
                break
        else:
            stable, prev_h = 0, h
    return None


async def _go_to_found_event(cli: BridgeClient, target_url: str,
                             href: str, via: str) -> str:
    # "__JS_CLICKED__": the finder clicked the card's "More Bets" link and
    # the SPA is already moving to the event page.
    if href != "__JS_CLICKED__":
        await cli.navigate(_absolute_url(target_url, href))
    return via


async def _click_with_retry(cli: BridgeClient, locators: List[Any]) -> bool:
    for attempt in range(int(CLICK_RETRY_TIMEOUT_S / RETRY_INTERVAL_S) + 1):
        if attempt:
            await _sleep(RETRY_INTERVAL_S)
        if await cli.click_first(locators):
            return True
    return False


def _is_half_market(market: str) -> bool:
    m = (market or "").lower().strip()
    return ("halftime" in m or "half time" in m or m.startswith("ht ")
            or m.startswith("ht/") or m == "ht" or m.startswith("1h"))


def _fmt_line(v: str) -> str:
    return format(float(v), "g")


def _totals_pick(sel: Dict[str, Any]) -> Optional[Dict[str, Optional[str]]]:
    """{"side": "over"|"under"|None, "line": "2.5"|None} for an
    Over/Under leg, None for any other market.  The line comes from the
    pick ("Over 2.5") or, for a bare "Over", from the market label
    ("Over/Under 2.5") when it names exactly one line."""
    market = str(sel.get("market_label") or sel.get("market") or "").lower()
    pick = str(sel.get("pick") or "").lower()
    if not ("over/under" in market or "total goals" in market or "o/u" in market
            or re.match(r"\s*(over|under)\b", pick)):
        return None
    found = {(s, _fmt_line(v)) for s, v in
             re.findall(r"\b(over|under)\b\s*\(?\s*(\d+(?:\.\d+)?)", pick)}
    if len({_fmt_line(x) for x in re.findall(r"\d+(?:\.\d+)?", pick)}) > 1:
        return {"side": None, "line": None}       # two lines named
    if len(found) == 1:
        side, line = found.pop()
        return {"side": side, "line": line}
    if found:                         # both sides named
        return {"side": None, "line": None}
    sm = re.match(r"\s*(over|under|o|u)\b", pick)
    if not sm:
        return {"side": None, "line": None}
    side = "over" if sm.group(1).startswith("o") else "under"
    lines = {_fmt_line(x) for x in re.findall(r"\d+(?:\.\d+)?",
                                              re.sub(r"\b\d+(st|nd|rd|th)\b", " ", market))}
    return {"side": side, "line": lines.pop() if len(lines) == 1 else None}


def _market_click_args(sel: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Arguments for ``click_market_outcome``, or None when the leg has
    no market label (mock fixtures / pinned selectors)."""
    market = str(sel.get("market_label") or sel.get("market") or "")
    pick = str(sel.get("pick") or "")
    labels = _betway_market_labels(market) if market else []
    if not labels or not pick:
        return None
    home = str(sel.get("home_team") or sel.get("home") or "")
    away = str(sel.get("away_team") or sel.get("away") or "")
    args = {
        "labels": labels,
        "variants": _pick_variants(pick, home, away, market),
        "pos": _positional_index(pick, market),
        "half": _is_half_market(market),
    }
    totals = _totals_pick(sel)
    if totals is not None:
        # Side + exact line only: no name variants, never a position.
        args.update(variants=[], pos=None, totals=totals)
    return args


def _log_total_buttons(sel: Dict[str, Any], r: Dict[str, Any], want: Dict[str, Any]) -> None:
    """One line per Over/Under button Betway rendered, and where the
    goal line was found (data-outcomename / aria-label / text / row /
    title), so a miss can be matched against the real page."""
    name = _selection_name(sel)
    level = logging.INFO if r.get("ok") else logging.WARNING
    for i, b in enumerate(r.get("buttons") or []):
        logger.log(level,
                   "bridge leg %s: Total Goals button[%d] data-outcomename=%r aria-label=%r "
                   "text=%r row=%r -> side=%s line=%s (%s)", name, i,
                   b.get("outcomename"), b.get("aria"), b.get("text"), b.get("row"),
                   b.get("side"), b.get("line"), b.get("src"))
    logger.log(level, "bridge leg %s: wanted %s %s; goal line found in: %s; result=%s",
               name, want.get("side"), want.get("line"),
               ", ".join(r.get("line_found_in") or []) or "nowhere",
               "clicked " + str(r.get("name")) if r.get("ok") else r.get("reason"))


async def _click_market_outcome(cli: BridgeClient, args: Dict[str, Any]) -> Dict[str, Any]:
    """Retry ``click_market_outcome`` until it clicks or the timeout runs
    out.  Returns the last result; ``{"legacy": True}`` when the
    extension predates the action (old download)."""
    last: Dict[str, Any] = {"ok": False, "reason": "market_not_found"}
    a = dict(args)
    for attempt in range(int(CLICK_RETRY_TIMEOUT_S / RETRY_INTERVAL_S) + 1):
        if attempt:
            await _sleep(RETRY_INTERVAL_S)
            # Tell the extension how often it already switched tab /
            # expanded, so it stops clicking and picks the outcome.
            if last.get("reason") == "tab_switched":
                a["tabTries"] = a.get("tabTries", 0) + 1
            elif last.get("reason") == "expanding":
                a["expandTries"] = a.get("expandTries", 0) + 1
            elif last.get("reason") == "tab_waiting":
                a["tabWaits"] = a.get("tabWaits", 0) + 1
        try:
            r = await cli.exec("click_market_outcome", a)
        except BridgeError as e:
            if "unknown_action" in (e.detail or ""):
                return {"ok": False, "legacy": True}
            raise
        if isinstance(r, dict):
            last = r
            if r.get("ok"):
                return r
            if r.get("reason") == "ht_tab_not_found":
                return r
            if r.get("reason") == "period_tab_unconfirmed":
                # The extension already spent its tab clicks: the active
                # period is not the one this leg asked for, so retrying
                # would only re-read the same wrong table.
                logger.warning("bridge leg: wanted %s period, active=%s tabs=%s button=%r",
                               r.get("want"), r.get("active"), r.get("tabs"), r.get("button"))
                return r
            if args.get("totals") is not None and r.get("reason") == "outcome_not_in_market":
                return r      # extension without the side + line matcher
    return last


async def _add_leg(cli: BridgeClient, sel: Dict[str, Any],
                   target_url: str = "") -> Dict[str, Any]:
    """Attach a single selection to the slip through ``bridge.exec``.

    1. Build the outcome locators from ``selector`` + ``alt_selectors``
       (or the shared ``build_outcome_locators`` match + market lookup).
    2. Go to the leg's event page: ``url`` / ``event_url`` when the
       caller supplied one, otherwise the run_betway_parlay lookup
       (cached event link → league page → search → soccer hubs).  Legs with no team
       names (mock fixtures) stay on the current page.
    3. Retry ``click_first`` every 0.5 s for up to 15 s.
    4. Read the slip-count badge and return ``{ok, slip_count}``.

    Returns ``{"ok": False, "reason": "..."}`` on any failure so
    ``run_bridge_parlay`` can push the leg onto ``skipped_selections``.
    """
    locators: List[Any] = []
    primary = sel.get("selector")
    if primary:
        locators.append(primary)
    alt = sel.get("alt_selectors")
    if isinstance(alt, list):
        locators += list(alt)
    if not locators:
        locators = list(build_outcome_locators(sel))
    if not locators:
        return {"ok": False, "reason": "no_selector"}

    margs = None if isinstance(primary, str) else _market_click_args(sel)
    totals = (margs or {}).get("totals")
    if totals is not None and not (totals.get("side") and totals.get("line")):
        # The pick names no exact goal line: nothing may be clicked.
        logger.warning("bridge leg %s: Over/Under pick without an exact line (%r / %r)",
                       _selection_name(sel), sel.get("market_label"), sel.get("pick"))
        return {"ok": False, "reason": "line_unknown"}

    url = sel.get("url") or sel.get("event_url")
    try:
        if isinstance(url, str) and url.strip():
            await cli.navigate(url.strip())
        elif sel.get("home_team") or sel.get("team") or sel.get("away_team"):
            via = await _open_event_page_retrying(cli, sel, target_url)
            if via is None:
                return {"ok": False, "reason": "event_not_found"}
            logger.info("bridge leg %s: event page via %s", _selection_name(sel), via)
    except BridgeError as e:
        return {"ok": False, "reason": f"navigate_failed:{e.detail}"}

    if margs is not None:
        # Click inside the leg's own market section (Browserless
        # parity).  A bare "Yes" / "No" / team name anywhere on the
        # page is never clicked, so a pick can't land in another market.
        r = await _click_market_outcome(cli, margs)
        if totals is not None:
            _log_total_buttons(sel, r, totals)
            if r.get("legacy") or r.get("reason") == "outcome_not_in_market":
                # Extension without the side + line matcher: never click.
                return {"ok": False, "reason": "extension_outdated:no_line_check"}
        if r.get("ok"):
            logger.info("bridge leg %s: clicked %s via %s (%s)", _selection_name(sel),
                        r.get("name"), r.get("via"), r.get("market") or margs["labels"][0])
        elif r.get("legacy"):
            if not await _click_with_retry(cli, locators):
                return {"ok": False, "reason": "outcome_not_found"}
        else:
            # Section not found: only a line-specific label (e.g.
            # "Under 2.5") is safe to match page-wide — never for
            # Over/Under, where full time vs half time can't be told apart.
            specific = [l for l in locators
                        if isinstance(l, dict) and re.search(r"\d", str(l.get("text") or ""))]
            if not (totals is None and r.get("reason") == "market_not_found" and specific
                    and await cli.click_first(specific)):
                logger.warning("bridge leg %s: outcome not found (%s) labels=%s pos=%s",
                               _selection_name(sel), r.get("reason"), margs["labels"], margs["pos"])
                why = f"outcome_not_found:{r.get('reason')}"
                seen = [str(n) for n in (r.get("names") or []) if n][:8]
                if seen:
                    # what Betway's market section actually listed, so a miss
                    # can be matched to the page instead of guessed
                    why += f" (page shows: {', '.join(seen)})"
                return {"ok": False, "reason": why}
    elif not await _click_with_retry(cli, locators):
        return {"ok": False, "reason": "outcome_not_found"}
    sc = await cli.read_int(SELECTORS["slip_count_display"])
    return {"ok": True, "slip_count": sc}


STAKE_MARK_SELECTORS = [
    "[data-ndk-stake='1'] input",
    "[data-ndk-stake='1'] [role='textbox']",
    "[data-ndk-stake='1']",
]


def _stake_matches(shown: Optional[str], stake_str: str) -> bool:
    """True when the slip shows the stake we entered, numerically
    ("C$1.00" matches "1", "10" does not match "1").  The "(x1)"
    in a "Wager (x1)$20" label is not the stake."""
    if not shown:
        return False
    shown = re.sub(r"\(\s*x\s*\d+\s*\)", " ", shown, flags=re.I)
    m = re.search(r"\d+(?:[.,]\d+)?", shown)
    try:
        return bool(m) and abs(float(m.group().replace(",", ".")) - float(stake_str)) < 0.005
    except ValueError:
        return False


async def _enter_stake(cli: BridgeClient, stake_str: str, legs: int,
                       events: Optional[int] = None) -> str:
    """Enter the stake the way Browserless did: click the wager field,
    wait for the on-screen keypad and tap each digit; without a keypad,
    type it.  Returns "ok", "not_found", or "legacy" (old extension →
    caller uses fill_first)."""
    try:
        found = False
        sels = SELECTORS["betslip_wager_textbox"] + SELECTORS["betslip_stake_input"]
        for attempt in range(int(STAKE_FIND_TIMEOUT_S / RETRY_INTERVAL_S) + 1):
            if attempt:
                await _sleep(RETRY_INTERVAL_S)
            fargs: Dict[str, Any] = {"selectors": sels, "multi": legs >= 2}
            if legs >= 2 and events:
                # Betway counts a Bet Builder+ parlay by matches, a plain one
                # by picks; either way never a one-match same-game box.
                fargs.update(picks=sorted({legs, events}), events=events)
            r = await cli.exec("focus_stake", fargs)
            if isinstance(r, dict) and r.get("ok"):
                found = True
                break
        if not found:
            return "not_found"
        keypad = False
        for attempt in range(int(KEYPAD_WAIT_S / 0.25) + 1):
            if attempt:
                await _sleep(0.25)
            r = await cli.exec("tap_key", {"key": ""})
            if isinstance(r, dict) and r.get("keypad"):
                keypad = True
                break
        if keypad:
            for ch in stake_str:
                if ch not in "0123456789.":
                    continue
                r = await cli.exec("tap_key", {"key": ch})
                if not (isinstance(r, dict) and r.get("ok")):
                    logger.warning("bridge stake: keypad key %r not found", ch)
                    break
                await _sleep(KEY_TAP_INTERVAL_S)
        else:
            await cli.exec("type_stake", {"value": stake_str})
        logger.info("bridge stake: entered %s via %s", stake_str, "keypad" if keypad else "typing")
        return "ok"
    except BridgeError as e:
        if "unknown_action" in (e.detail or ""):
            return "legacy"
        raise


# ─── Betway slip hygiene / placement confirmation ─────────────────
# A Betway slip lives server-side: picks left by an aborted run stay on
# it and ride along with the next Place Bet (25 Dec: a 1-pick slip was
# placed as a 3-pick parlay).  So every run starts from an empty slip,
# the slip must hold exactly this run's picks before staking, and a
# failed run clears what it added.  Actions answer with v=1; anything
# else is an older extension and keeps the previous behaviour.
def _unknown(e: BridgeError) -> bool:
    return "unknown_action" in (e.detail or "")


# Oldest extension build allowed to place a slip (Ticket 347646): copies
# before it pick 1X2 from the 1st Half table and cannot read Bet Builder+.
EXT_MIN_BUILD = "2027-01-01.slipcheck.1"
EXT_OUTDATED_MSG = (
    "The NDAKUBET extension loaded in Chrome is an older copy, so nothing was "
    "placed. Replace the companion folder on this computer with the one from the "
    "latest copy of the app's code (GitHub download), reload the NDAKUBET extension "
    "in chrome://extensions, then try again.")


async def _extension_outdated(cli: "BridgeClient") -> bool:
    try:
        r = await cli.exec("ext_info", {})
    except BridgeError as e:
        if _unknown(e):
            return True
        raise
    build = str((r or {}).get("build") or "") if isinstance(r, dict) else ""
    return build < EXT_MIN_BUILD


def _slip_leg_matches(text: str, sel: Dict[str, Any], totals: Dict[str, Any]) -> bool:
    """True when one Betway slip leg shows this leg's match (both teams),
    market (Total Goals, full time vs 1st half), side and exact line."""
    low = _strip_accents_lc(text or "")
    t = " " + re.sub(r"[^a-z0-9.]+", " ", low) + " "
    teams_txt = " " + re.sub(r"[^a-z0-9]+", " ", low) + " "
    sides = _distinct_sides(str(sel.get("home_team") or ""), str(sel.get("away_team") or ""))
    if len(sides) != 2 or not all(_side_in_text(s, teams_txt) for s in sides):
        return False
    half_shown = bool(re.search(r" (1st half|first half|half time|halftime|ht|1h) ", t))
    if half_shown != _is_half_market(str(sel.get("market_label") or sel.get("market") or "")):
        return False
    if not re.search(r" (total goals|over under|o u|goals) ", t):
        return False
    side, line = totals["side"], re.escape(totals["line"])
    # Betway prints the side and a short badge together: "UnderU 1.5",
    # "OverO 2.5" (prod 29 Dec, Ticket 347646), as well as "Under 1.5",
    # "U 1.5" and "Under1.5".
    return bool(re.search(rf" (?:{side}{side[0]}|{side}|{side[0]}) ?{line}(?:0)? ", t))


def _event_count(sels: List[Dict[str, Any]]) -> int:
    return len({(str(s.get("home_team") or "").lower(), str(s.get("away_team") or "").lower())
                for s in sels})


_HALF_KINDS = (
    ("btts", r"both teams to score|btts"),
    ("dnb", r"draw no bet|dnb"),
    ("dc", r"double chance"),
    ("totals", r"total goals|over ?/ ?under|o ?/ ?u\b"),
    ("result", r"win ?/ ?draw ?/ ?win|1x2|\bresult\b"),
)


def _market_kind(text: str) -> Optional[str]:
    low = _strip_accents_lc(text or "")
    for kind, rx in _HALF_KINDS:
        if re.search(rx, low):
            return kind
    return None


def _slip_period_problem(legs: List[str], sels: List[Dict[str, Any]]) -> Optional[str]:
    """A slip leg that shows a 1st Half market for a match where no 1st
    Half pick of that kind was asked for (29 Dec, Ticket 347646: Full Time
    1X2 picks were placed as "1st Half - Win/Draw/Win")."""
    for x in legs:
        low = _strip_accents_lc(x)
        t = " " + re.sub(r"[^a-z0-9.]+", " ", low) + " "
        if not re.search(r" (1st half|first half|half time|halftime) ", t):
            continue
        kind = _market_kind(x)
        teams_txt = " " + re.sub(r"[^a-z0-9]+", " ", low) + " "
        for s in sels:
            sides = _distinct_sides(str(s.get("home_team") or ""), str(s.get("away_team") or ""))
            if len(sides) != 2 or not all(_side_in_text(sd, teams_txt) for sd in sides):
                continue
            same = [o for o in sels if (o.get("home_team"), o.get("away_team"))
                    == (s.get("home_team"), s.get("away_team"))]
            ok = any(_is_half_market(str(o.get("market_label") or o.get("market") or ""))
                     and (kind is None or _market_kind(str(o.get("market_label") or o.get("market") or "")) == kind)
                     for o in same)
            if not ok:
                return (f"Betway's bet slip shows a 1st Half pick for {_selection_name(s).split(' / ')[0]} "
                        f"that was not asked for ({x}).")
            break
    return None


async def _check_slip_totals(cli: BridgeClient, sels: List[Dict[str, Any]]) -> Optional[str]:
    """Before the stake: no leg may show a 1st Half market that was not
    asked for, and every Over/Under leg must appear on Betway's slip with
    the same match, market, line and side.  Returns a problem message, or
    None when the slip checks out."""
    wanted = [(s, t) for s in sels if (t := _totals_pick(s)) and t.get("line")]
    if not sels:
        return None
    if not wanted:
        # Nothing to match line by line: only the period check, and only
        # when this extension can read the legs at all.
        try:
            r = await cli.exec("slip_legs", {"expand": True})
            rounds = 0
            while isinstance(r, dict) and r.get("expanded") and rounds < 3:
                rounds += 1
                await _sleep(RETRY_INTERVAL_S)
                r = await cli.exec("slip_legs", {"expand": rounds < 3})
        except BridgeError:
            return None
        legs0 = [str(x) for x in ((r or {}).get("legs") or []) if x] if isinstance(r, dict) else []
        logger.info("bridge slip legs before stake: %s", legs0)
        return _slip_period_problem(legs0, sels)
    try:
        r = await cli.exec("slip_legs", {"expand": True})
        rounds = 0
        while isinstance(r, dict) and r.get("expanded") and rounds < 3:
            rounds += 1
            await _sleep(RETRY_INTERVAL_S)
            r = await cli.exec("slip_legs", {"expand": rounds < 3})
    except BridgeError as e:
        if _unknown(e):
            return ("This browser extension can't read the Betway slip's legs, so the "
                    "Over/Under line could not be confirmed. Update the extension.")
        raise
    legs = [str(x) for x in ((r or {}).get("legs") or []) if x]

    def _all_found(legs_: List[str]) -> bool:
        return all(any(_slip_leg_matches(x, s, t) for x in legs_) for s, t in wanted)

    # A same-game-parlay + singles slip can hold more legs than Betway lays
    # out on screen at once (Ticket 347646 — long mixed slips were verified
    # against only the legs visible before any scroll).  Scroll the slip
    # panel and re-read, the same "stop once the page stops growing" rule
    # as ``_scan_hub``: up to SLIP_SCROLL_MAX_TRIES scrolls, giving up only
    # after 3 in a row that did not grow the page.
    prev_h: Any = None
    stable = 0
    for _ in range(SLIP_SCROLL_MAX_TRIES):
        if _all_found(legs):
            break
        try:
            h = await cli.exec("scroll_page", {})
        except BridgeError:
            break
        await _sleep(RETRY_INTERVAL_S)
        try:
            r = await cli.exec("slip_legs", {"expand": False})
        except BridgeError:
            break
        new_legs = [str(x) for x in ((r or {}).get("legs") or []) if x]
        legs += [x for x in new_legs if x not in legs]
        if h == prev_h:
            stable += 1
            if stable >= 3:
                break
        else:
            stable, prev_h = 0, h

    logger.info("bridge slip legs before stake: %s", legs)
    problem = _slip_period_problem(legs, sels)
    if problem:
        return problem
    for s, t in wanted:
        if not any(_slip_leg_matches(x, s, t) for x in legs):
            return (f"Betway's bet slip does not show {_selection_name(s)} "
                    f"{s.get('market_label') or ''} {t['side'].capitalize()} {t['line']} "
                    f"(slip shows: {'; '.join(legs) or 'nothing readable'}).")
    return None


async def _slip_state(cli: BridgeClient, expand: bool = False) -> Optional[Dict[str, Any]]:
    try:
        r = await cli.exec("slip_state", {"expand": True} if expand else {})
    except BridgeError as e:
        if _unknown(e):
            return None
        raise
    return r if isinstance(r, dict) and r.get("v") else None


async def _slip_count_settled(cli: BridgeClient, expected: int,
                              timeout: float = SLIP_SETTLE_S) -> Optional[int]:
    """Poll until Betway's slip shows ``expected`` legs; return the last
    readable count (None = never readable)."""
    last: Optional[int] = None
    for attempt in range(int(timeout / RETRY_INTERVAL_S) + 1):
        if attempt:
            await _sleep(RETRY_INTERVAL_S)
        st = await _slip_state(cli)
        if st is None:
            return last
        c = st.get("count")
        if isinstance(c, int):
            last = c
            if c == expected:
                return c
    return last


async def _clear_slip(cli: BridgeClient) -> Optional[int]:
    """Remove every pick from Betway's slip.  Returns how many were
    removed, or None for an older extension."""
    removed = expands = 0
    for _ in range(SLIP_CLEAR_MAX):
        try:
            r = await cli.exec("clear_slip_step", {"expand": expands < 2})
        except BridgeError as e:
            if _unknown(e):
                return None
            raise
        if not (isinstance(r, dict) and r.get("v")):
            return None
        if r.get("removed"):
            removed += 1
            await _sleep(SLIP_CLEAR_STEP_S)
        elif r.get("expanded"):
            expands += 1
            await _sleep(RETRY_INTERVAL_S)
        else:
            break
    if removed:
        logger.info("bridge slip: removed %d pick(s) from Betway's slip", removed)
    return removed


async def _wait_placement(cli: BridgeClient) -> Optional[Dict[str, Any]]:
    """Poll for Betway's confirmation after Place Bet.  None = older
    extension.  An explicit refusal still gets a short grace period in
    case the success message follows."""
    last: Dict[str, Any] = {"v": 1, "placed": False}
    err_since: Optional[float] = None
    waited = 0.0
    while True:
        try:
            r = await cli.exec("placement_status", {})
        except BridgeError as e:
            if _unknown(e):
                return None
            raise
        if not (isinstance(r, dict) and r.get("v")):
            return None
        last = r
        if r.get("placed"):
            return r
        if r.get("error"):
            err_since = waited if err_since is None else err_since
            if waited - err_since >= PLACE_ERROR_GRACE_S:
                return r
        if waited >= PLACE_CONFIRM_TIMEOUT_S:
            return last
        await _sleep(PLACE_POLL_S)
        waited += PLACE_POLL_S


async def _slip_count_after_open(cli: BridgeClient, expected: int) -> Optional[int]:
    """The count is unreadable: open a collapsed slip (up to 3 clicks) and
    read the count again."""
    for _ in range(3):
        st = await _slip_state(cli, expand=True)
        if st is None:
            return None
        if isinstance(st.get("count"), int):
            return await _slip_count_settled(cli, expected, timeout=SLIP_REOPEN_SETTLE_S)
        if not st.get("expanded"):
            return None
        await _sleep(RETRY_INTERVAL_S)
        sc = await _slip_count_settled(cli, expected, timeout=SLIP_REOPEN_SETTLE_S)
        if sc is not None:
            return sc
    return None


async def _read_all_slip_legs(cli: BridgeClient) -> Optional[List[str]]:
    """Every leg on Betway's slip (opening it and scrolling through a long
    slip), or None when this extension can't read legs."""
    try:
        r = await cli.exec("slip_legs", {"expand": True})
        rounds = 0
        while isinstance(r, dict) and r.get("expanded") and rounds < 3:
            rounds += 1
            await _sleep(RETRY_INTERVAL_S)
            r = await cli.exec("slip_legs", {"expand": rounds < 3})
    except BridgeError as e:
        if _unknown(e):
            return None
        raise
    if not isinstance(r, dict):
        return None
    legs = [str(x) for x in (r.get("legs") or []) if x]
    prev_h: Any = None
    stable = 0
    for _ in range(SLIP_SCROLL_MAX_TRIES):
        try:
            h = await cli.exec("scroll_page", {})
            await _sleep(RETRY_INTERVAL_S)
            r = await cli.exec("slip_legs", {"expand": False})
        except BridgeError:
            break
        new_legs = [str(x) for x in ((r or {}).get("legs") or []) if x]
        grew = [x for x in new_legs if x not in legs]
        legs += grew
        if h == prev_h and not grew:
            stable += 1
            if stable >= 3:
                break
        else:
            stable, prev_h = 0, h
    return legs


def _padded(text: str) -> tuple:
    low = _strip_accents_lc(text or "")
    return (" " + re.sub(r"[^a-z0-9.]+", " ", low) + " ",
            " " + re.sub(r"[^a-z0-9]+", " ", low) + " ")


def _side_count(side: Dict[str, Any], teams_txt: str) -> int:
    names = [a for a in (side.get("alts") or [side.get("full")]) if a]
    names += [t for t in (side.get("tokens") or []) if t]
    return max((teams_txt.count(f" {n} ") for n in names), default=0)


def _sel_kind(sel: Dict[str, Any]) -> Optional[str]:
    market = str(sel.get("market_label") or sel.get("market") or "")
    if _totals_pick(sel):
        return "totals"
    kind = _market_kind(market)
    if kind:
        return kind
    if re.search(r"winner|moneyline|match odds|full ?time result|^\s*(ht\s+)?1x2\s*$", market, re.I):
        return "result"
    return None


def _result_side(sel: Dict[str, Any]) -> Optional[str]:
    """'home' | 'draw' | 'away' for a 1X2 / Draw No Bet pick."""
    p = _strip_accents_lc(str(sel.get("pick") or "")).strip()
    if re.fullmatch(r"(home( win)?|1)", p):
        return "home"
    if re.fullmatch(r"(away( win)?|2)", p):
        return "away"
    if re.fullmatch(r"(draw|x)", p):
        return "draw"
    for key, name in (("home", sel.get("home_team")), ("away", sel.get("away_team"))):
        n = _strip_accents_lc(str(name or "")).strip()
        if n and (p == n or p == f"{n} win"):
            return key
    return None


def _dc_code_in_leg(text: str, sel: Dict[str, Any]) -> Optional[str]:
    """Double Chance selection printed on a slip leg ("Chelsea or Draw",
    "Home or Draw", "1X"): the shortest "<a> or <b>" phrase that reads."""
    from double_chance import classify_double_chance
    home, away = sel.get("home_team"), sel.get("away_team")
    words = _strip_accents_lc(text or "").replace("|", " ").split()
    codes = set()
    for i, w in enumerate(words):
        if w != "or":
            continue
        found = None
        for n in range(1, 5):
            for m in range(1, 5):
                phrase = " ".join(words[max(0, i - n):i] + ["or"] + words[i + 1:i + 1 + m])
                found = classify_double_chance(phrase, home, away)
                if found:
                    break
            if found:
                break
        if found:
            codes.add(found)
    t, _ = _padded(text)
    for code in ("1x", "x2"):
        if f" {code} " in t:
            codes.add(code.upper())
    if " chance 12 " in t:
        codes.add("12")
    return codes.pop() if len(codes) == 1 else None


def _slip_leg_is_pick(text: str, sel: Dict[str, Any]) -> bool:
    """True when one slip leg shows this pick: both teams, market, half or
    full time, selection and (for Over/Under) the line."""
    t, teams_txt = _padded(text)
    sides = _distinct_sides(str(sel.get("home_team") or ""), str(sel.get("away_team") or ""))
    if len(sides) != 2 or not all(_side_in_text(s, teams_txt) for s in sides):
        return False
    market = str(sel.get("market_label") or sel.get("market") or "")
    half_shown = bool(re.search(r" (1st half|first half|half time|halftime|ht|1h) ", t))
    if half_shown != _is_half_market(market):
        return False
    kind = _sel_kind(sel)
    leg_kind = "totals" if re.search(r" (total goals|over under|o u) ", t) else _market_kind(text)
    if kind is None or leg_kind != kind:
        return False
    if kind == "totals":
        tp = _totals_pick(sel) or {}
        return bool(tp.get("side") and tp.get("line")) and _slip_leg_matches(text, sel, tp)
    if kind == "btts":
        p = _strip_accents_lc(str(sel.get("pick") or ""))
        want = "yes" if re.search(r"\byes\b", p) else "no" if re.search(r"\bno\b", p) else None
        other = {"yes": "no", "no": "yes"}.get(want)
        return bool(want) and f" {want} " in t and f" {other} " not in t
    if kind == "dc":
        from double_chance import classify_double_chance
        want = classify_double_chance(str(sel.get("pick") or ""), sel.get("home_team"), sel.get("away_team"))
        return bool(want) and _dc_code_in_leg(text, sel) == want
    if kind in ("result", "dnb"):
        side = _result_side(sel)
        h, a = (_side_count(s, teams_txt) for s in sides)
        labels_out = teams_txt.replace(" win draw win ", " ").replace(" draw no bet ", " ")
        draw = " draw " in labels_out
        if side == "draw":
            return kind == "result" and draw and h == 1 and a == 1
        if side == "home":
            return not draw and h >= 2 and a == 1
        if side == "away":
            return not draw and a >= 2 and h == 1
    return False


def _slip_legs_problem(legs: List[str], sels: List[Dict[str, Any]]) -> Optional[str]:
    """None when the slip holds exactly these picks (one leg per pick);
    otherwise what is missing, extra or unclear."""
    if len(legs) != len(sels):
        return (f"Betway's bet slip shows {len(legs)} leg(s) but this slip has {len(sels)} "
                f"(slip shows: {'; '.join(legs) or 'nothing readable'}).")
    options = [[j for j, x in enumerate(legs) if _slip_leg_is_pick(x, s)] for s in sels]

    def assign(i: int, used: set) -> bool:
        if i == len(sels):
            return True
        return any(j not in used and assign(i + 1, used | {j}) for j in options[i])

    if assign(0, set()):
        return None
    missing = next((s for s, o in zip(sels, options) if not o), None)
    what = (f"does not show {_selection_name(missing)} ({missing.get('market_label') or ''})"
            if missing else "does not match this slip's picks one for one")
    return f"Betway's bet slip {what} (slip shows: {'; '.join(legs)})."


async def _slip_diagnostics(cli: BridgeClient, legs: Optional[List[str]] = None) -> Dict[str, Any]:
    """slip_state (count, source, roots, deletes) and the slip text, saved
    with the slip record when the slip check fails."""
    try:
        st = await _slip_state(cli) or {}
    except BridgeError:
        st = {}
    out: Dict[str, Any] = {
        "slip_state": {k: st.get(k) for k in ("count", "source", "roots", "deletes")},
        "slip_text": str(st.get("text") or "")[:2000],
    }
    if legs is not None:
        out["slip_legs"] = legs
    return out


async def _read_balance(cli: BridgeClient) -> Optional[Dict[str, Any]]:
    """Betway header balance via the extension; None when unreadable
    (never 0 or a guess, so the last saved balance stays)."""
    from betway_automation import parse_balance_text
    try:
        r = await cli.exec("read_balance", {}, timeout=BALANCE_READ_TIMEOUT_S)
    except BridgeError as e:
        logger.info("bridge balance read failed: %s %s", e.kind, e.detail)
        return None
    bal = parse_balance_text((r or {}).get("raw")) if isinstance(r, dict) else None
    if not bal or not bal.get("balance") or bal["balance"] <= 0:
        return None
    return bal


# ─── Result shape helper ──────────────────────────────────────────
async def _emit(on_stage: Any, stage: str, detail: Optional[str] = None) -> None:
    """Report a step to the UI.  on_stage(stage, detail) is the Bet Slip
    callback; the cross-pod stage writer takes one argument, so retry with
    "stage: detail".  A failing callback never aborts a bet."""
    if on_stage is None:
        return
    try:
        try:
            r = on_stage(stage, detail)
        except TypeError:
            r = on_stage(f"{stage}: {detail}" if detail else stage)
        if inspect.isawaitable(r):
            await r
    except Exception as e:  # noqa: BLE001 - progress must never break placement
        logger.warning("bridge progress callback failed (%s): %s", stage, e)


def _result(
    *, success: bool, stage: str, message: str = "",
    booking_code: Optional[str] = None,
    bet_id: Optional[str] = None,
    screenshot_b64: str = "",
    skipped_selections: Optional[List[Dict[str, Any]]] = None,
    slip_odds: Optional[float] = None,
    slip_count: Optional[int] = None,
    uncertain: bool = False,
    diagnostics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        **(diagnostics or {}),
        "uncertain": uncertain,
        "success": success,
        "stage": stage,
        "message": message,
        "booking_code": booking_code,
        "bet_id": bet_id,
        # The extension sends a JPEG data URL; callers store bare base64.
        "screenshot_b64": re.sub(r"^data:image/[a-z]+;base64,", "", screenshot_b64 or ""),
        "skipped_selections": skipped_selections or [],
        "slip_odds": slip_odds,
        "slip_count": slip_count,
    }


# ─── Public entry point used by betway_automation.run_betway_parlay ─
async def run_bridge_parlay(
    db,                      # noqa: ARG001 — kept for API symmetry with the CDP runner
    user_id: str,
    request: Dict[str, Any],
    on_stage: Any = None,
) -> Dict[str, Any]:
    """Run the slip (on_stage(stage, detail) gets each step for the live
    Bet Slip status), then clear Betway's slip after any run that did not
    place (or share) it, so its picks never ride along with the next."""
    if str(request.get("action") or "").lower() == "read_balance":
        return await _run_read_balance(user_id, request)
    res = await _run_bridge_parlay(db, user_id, request, on_stage)
    msg = str(res.get("message") or "")
    if (not res.get("success") and res.get("stage") not in ("no_selections", "stake_missing", "needs_review", "extension_outdated")
            and not msg.startswith("transport")):
        try:
            n = await _clear_slip(BridgeClient(user_id))
            if n:
                res["slip_cleared"] = n
        except Exception as e:  # noqa: BLE001 — never mask the run's own result
            logger.warning("bridge slip: clearing after a failed slip did not finish: %s", e)
    if res.get("stage") != "no_selections" and not msg.startswith("transport"):
        try:
            bal = await _read_balance(BridgeClient(user_id))
        except Exception as e:  # noqa: BLE001 — a balance read never changes the bet result
            logger.warning("bridge balance read after the slip failed: %s", e)
            bal = None
        if bal:
            res["account_balance"] = bal
    return res


async def _run_read_balance(user_id: str, request: Dict[str, Any]) -> Dict[str, Any]:
    """POST /autopilot/balance/refresh for companion users: read the header
    balance in the user's own Betway tab (opening Betway if it isn't)."""
    cli = BridgeClient(user_id)
    try:
        bal = await _read_balance(cli)
        if bal is None and request.get("betway_url"):
            await cli.navigate(request["betway_url"])
            if not await _extension_outdated(cli):
                for _ in range(3):
                    bal = await _read_balance(cli)
                    if bal:
                        break
                    await _sleep(BALANCE_RETRY_S)
    except BridgeError as e:
        return {"success": False, "stage": "bridge_error", "message": f"{e.kind}: {e.detail}",
                "account_balance": None}
    if not bal:
        return {"success": False, "stage": "balance_unreadable", "account_balance": None,
                "message": "Could not read the balance in Betway's header (update the extension "
                           "and stay logged in to Betway)."}
    return {"success": True, "stage": "balance", "message": "ok", "account_balance": bal}


async def _run_bridge_parlay(
    db,                      # noqa: ARG001
    user_id: str,
    request: Dict[str, Any],
    on_stage: Any = None,
) -> Dict[str, Any]:
    """Run a Betway parlay task against the user's bridge-mode companion.

    The ``request`` dict mirrors ``run_betway_parlay`` kwargs:
    ``selections``, ``stake``, ``betway_url``, ``action``,
    ``min_odds``, ``max_odds``, ``require_all_legs``.  Return shape
    matches the CDP runner so callers (Autopilot / Bet Slip /
    Autonomous Bets / Progressive / X5 / T20) don't care which path
    handled their task.

    The placement gates — ``check_require_all_legs`` and
    ``check_odds_band`` — are the **same functions**
    ``run_betway_parlay`` now calls, so stage names and messages are
    identical on both transports.
    """
    selections: List[Dict[str, Any]] = request.get("selections") or []
    stake      = request.get("stake")
    betway_url = request.get("betway_url") or ""
    action     = str(request.get("action") or "place").lower()
    min_odds   = request.get("min_odds")
    max_odds   = request.get("max_odds")
    require_all_legs = bool(request.get("require_all_legs"))

    # ── Check 1: no_selections ───────────────────────────────────
    if not selections:
        return _result(success=False, stage="no_selections",
                       message="No selections provided.")

    cli = BridgeClient(user_id)
    skipped: List[Dict[str, Any]] = []

    try:
        # ── Step A: open the slip surface ────────────────────────
        await _emit(on_stage, "opening_betway", "Opening Betway in your browser...")
        await cli.navigate(betway_url or "about:blank")

        if await _extension_outdated(cli):
            return _result(success=False, stage="extension_outdated", message=EXT_OUTDATED_MSG)

        # ── Step A2: start from an empty Betway slip ─────────────
        smart = (await _clear_slip(cli)) is not None
        if smart:
            st = await _slip_state(cli)
            left = st.get("count") if st else None
            if isinstance(left, int) and left > 0:
                return _result(
                    success=False, stage="slip_not_empty",
                    message=(f"Betway's bet slip still holds {left} pick(s) from an earlier "
                             f"slip that could not be removed, so nothing was added. Clear the "
                             f"Betway bet slip and try again."),
                    screenshot_b64=(await cli.screenshot()) or "", slip_count=left,
                )

        # ── Step B: add legs with per-leg slip-count verification ─
        added = 0
        added_sels: List[Dict[str, Any]] = []
        recleared = False
        for i, s in enumerate(selections):
            await _emit(on_stage, "adding_selection",
                        f"Adding pick {i + 1} of {len(selections)}: {_selection_name(s)}")
            r = await _add_leg(cli, s, betway_url)
            if not r.get("ok"):
                reason = r.get("reason", "add_failed")
                skipped.append({**s, "idx": i, "reason": reason})
                logger.warning("bridge leg skipped: %s reason=%s", _selection_name(s), reason)
                continue
            sc = (await _slip_count_settled(cli, added + 1)) if smart else r.get("slip_count")
            # A closed slip can hide an old pick from the start-of-run
            # clear; it shows once the first pick opens the slip.  Clear
            # it and add this pick again, once.
            if smart and not recleared and added == 0 and sc is not None and sc > 1:
                recleared = True
                logger.warning("bridge slip: %d picks after the first add; clearing and retrying", sc)
                await _clear_slip(cli)
                r = await _add_leg(cli, s, betway_url)
                if not r.get("ok"):
                    skipped.append({**s, "idx": i, "reason": r.get("reason", "add_failed")})
                    continue
                sc = await _slip_count_settled(cli, 1)
            # If the slip badge is present and did NOT move by 1, treat
            # the leg as skipped rather than silently placing a partial
            # slip.  (Matches ``run_betway_parlay`` which logs
            # ``slip_count_after_click`` per leg.)
            if sc is not None and sc != added + 1:
                reason = (f"slip_count_did_not_increment "
                          f"(expected {added + 1}, got {sc})")
                skipped.append({**s, "idx": i, "reason": reason})
                logger.warning("bridge leg skipped: %s reason=%s", _selection_name(s), reason)
                continue
            added += 1
            added_sels.append(s)

        # ── Check 2: require_all_legs (shared helper) ────────────
        await _emit(on_stage, "selections_complete",
                    f"{added} of {len(selections)} picks added to the slip")
        _ral = check_require_all_legs(require_all_legs, added, skipped)
        if _ral is not None:
            stage, msg, first = _ral
            logger.warning(
                f"Betway bridge: aborting slip (require_all_legs). "
                f"added={added} skipped={len(skipped)} "
                f"first_reason={first!r}"
            )
            return _result(
                success=False, stage=stage, message=msg,
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=added,
            )

        # ── Check 3: at least one leg attached ───────────────────
        if added == 0:
            return _result(
                success=False, stage="incomplete_slip",
                message="No selections attached to the slip.",
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=0,
            )

        # ── Check 3b: Betway's slip holds exactly this slip's picks ─
        if smart:
            sc = await _slip_count_settled(cli, added)
            if sc is None:
                sc = await _slip_count_after_open(cli, added)
            legs_read: Optional[List[str]] = None
            problem: Optional[str] = None
            if sc is None:
                # Count still unreadable: continue only when the slip's legs
                # are exactly this slip's picks, one leg per pick.
                legs_read = await _read_all_slip_legs(cli)
                problem = (_slip_legs_problem(legs_read, added_sels) if legs_read is not None
                           else "This browser extension can't read the Betway slip's legs.")
                if problem is None:
                    logger.info("bridge slip: count unreadable, %d legs match this slip: %s",
                                added, legs_read)
            if (sc is not None and sc != added) or problem:
                diag = await _slip_diagnostics(cli, legs_read)
                logger.warning("bridge slip check failed: count=%s problem=%s state=%s",
                               sc, problem, diag.get("slip_state"))
                return _result(
                    success=False, stage="slip_mismatch",
                    message=(f"Betway's bet slip holds {sc} pick(s) but this slip has {added}, "
                             f"so nothing was placed." if sc is not None else
                             f"Could not read Betway's bet slip count, and its legs could not "
                             f"confirm it holds only this slip's {added} pick(s): {problem} "
                             f"Nothing was placed."),
                    skipped_selections=skipped,
                    screenshot_b64=(await cli.screenshot()) or "",
                    slip_count=sc, diagnostics=diag,
                )

        # ── Branch A: booking_code action ────────────────────────
        if action == "booking_code":
            if not await cli.click_first(SELECTORS["booking_code_btn"]):
                return _result(
                    success=False, stage="booking_code_btn_not_found",
                    message="Share-betslip button not visible on the slip.",
                    skipped_selections=skipped,
                    screenshot_b64=(await cli.screenshot()) or "",
                    slip_count=added,
                )
            code = await cli.text_first(SELECTORS["booking_code_display"])
            shot = await cli.screenshot()
            if not code:
                return _result(
                    success=False, stage="booking_code_not_found",
                    message="Booking code was not displayed by the page.",
                    skipped_selections=skipped,
                    screenshot_b64=shot or "", slip_count=added,
                )
            return _result(
                success=True, stage="booking_code",
                booking_code=code, screenshot_b64=shot or "",
                skipped_selections=skipped, slip_count=added,
            )

        # ── Branch B: place action ───────────────────────────────
        # Check 4: fill stake using the real-Betway stake-input list.
        if stake is None:
            return _result(success=False, stage="stake_missing",
                           message="No stake supplied.",
                           skipped_selections=skipped, slip_count=added)
        stake_str = str(stake)
        # Check 4a: Over/Under legs show the same match, market, line
        # and side on Betway's slip before any stake is entered.
        mismatch = await _check_slip_totals(cli, added_sels)
        if mismatch:
            logger.warning("bridge slip check failed: %s", mismatch)
            return _result(
                success=False, stage="slip_leg_mismatch",
                message=mismatch + " Nothing was placed.",
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=added,
            )
        await _emit(on_stage, "entering_stake", f"Entering the stake ({stake_str})")
        entry = await _enter_stake(cli, stake_str, added, _event_count(added_sels))
        if entry == "not_found":
            return _result(
                success=False, stage="stake_input_not_found",
                message="Could not find a stake / wager input on the slip.",
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=added,
            )
        if entry == "legacy" and not await cli.fill_first(SELECTORS["betslip_stake_input"], stake_str):
            # Betway's Quickbet variant uses a <div role=textbox> — try
            # that selector list too.  Keypad-fallback stays on CDP;
            # the bridge path requires a real <input>/textbox.
            if not await cli.fill_first(SELECTORS["betslip_wager_textbox"], stake_str):
                return _result(
                    success=False, stage="stake_input_not_found",
                    message="Could not find a stake / wager input on the slip.",
                    skipped_selections=skipped,
                    screenshot_b64=(await cli.screenshot()) or "",
                    slip_count=added,
                )
        # Verify stake registered (read what the slip shows back).
        # Read the field focus_stake typed into first (marked
        # data-ndk-stake); a long slip has several wager boxes and the
        # first one in the page is often an empty one (ticket 347646).
        reg = await cli.text_first(STAKE_MARK_SELECTORS
                                   + SELECTORS["betslip_stake_input"]
                                   + SELECTORS["betslip_wager_textbox"])
        if not _stake_matches(reg, stake_str):
            return _result(
                success=False, stage="stake_not_registered",
                message=(f"Stake value did not register "
                         f"(saw {reg!r}, expected {stake_str!r})."),
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=added,
            )

        # Check 5: combined odds via SELECTORS["slip_odds_display"],
        # then the SHARED band helper.
        combined = await cli.read_float(SELECTORS["slip_odds_display"])
        _skipped_idx = {s.get("idx") for s in skipped}
        _stored_prod = (stored_leg_product(
            selections, [i for i in range(len(selections)) if i not in _skipped_idx])
            if combined is None else None)
        _band = check_odds_band(combined, min_odds, max_odds, _stored_prod)
        if _band is not None:
            stage, reason = _band
            logger.warning(reason)
            return _result(
                success=False, stage=stage, message=reason,
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_odds=combined, slip_count=added,
            )

        # Check 6: click Place Bet, wait for confirmation + receipt.
        await _emit(on_stage, "placing_bet", "Clicking Place Bet")
        if not await cli.click_first(SELECTORS["place_bet_btn"]):
            return _result(
                success=False, stage="place_btn_not_found",
                message="Place-bet button not visible / disabled.",
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_odds=combined, slip_count=added,
            )
        await _emit(on_stage, "confirming", "Waiting for Betway to confirm the bet")
        ps = await _wait_placement(cli)
        legs_on_receipt = None
        refused = None
        if ps is None:   # older extension: one read, as before
            placed = bool(await cli.text_first(SELECTORS["bet_confirmation"]))
            receipt = await cli.text_first(SELECTORS["bet_receipt_id"])
        else:
            placed = bool(ps.get("placed"))
            receipt = ps.get("betId")
            refused = ps.get("error")
            legs_on_receipt = ps.get("legs")
        shot = await cli.screenshot()
        if not placed and refused:
            return _result(
                success=False, stage="placement_rejected",
                message=f"Betway did not accept the bet: {refused}.",
                skipped_selections=skipped, screenshot_b64=shot or "",
                slip_odds=combined, slip_count=added,
            )
        if not placed:
            # Same contract as the Browserless runner: status "uncertain",
            # so the duplicate guard and Autopilot never re-submit it.
            return _result(
                success=False, stage="no_confirmation", uncertain=True,
                message=("Did not see Betway's bet confirmation within 20s. The bet may still "
                         "have been placed — check My Bets on Betway before trying this slip again."),
                skipped_selections=skipped, screenshot_b64=shot or "",
                slip_odds=combined, slip_count=added,
            )
        note = ""
        if isinstance(legs_on_receipt, int) and legs_on_receipt != added:
            note = (f"Placed, but Betway's receipt shows {legs_on_receipt} picks "
                    f"(this slip had {added}).")
            logger.warning("bridge placed: %s", note)
        return _result(
            success=True, stage="placed", message=note,
            bet_id=receipt, screenshot_b64=shot or "",
            skipped_selections=skipped,
            slip_odds=combined, slip_count=added,
        )

    except BridgeError as e:
        if e.kind == "paused":
            return _result(
                success=False, stage="needs_review",
                message=f"Bridge paused by verification: {e.detail}",
                skipped_selections=skipped,
            )
        logger.warning("bridge run failed user=%s %s: %s", user_id, e.kind, e.detail)
        return _result(
            success=False, stage="bridge_error",
            message=f"{e.kind}: {e.detail}",
            skipped_selections=skipped,
        )
    except Exception as e:  # pragma: no cover — defensive
        logger.exception("bridge run failed")
        return _result(
            success=False, stage="bridge_error",
            message=f"{type(e).__name__}: {e}",
            skipped_selections=skipped,
        )
