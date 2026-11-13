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
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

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

# 2026-02 (capture-completeness fix) — bounded observable completion.
#
# Instead of a fixed sleep + fixed-step scroll (which left late
# responses in-flight and never reached lazy-loaded sections lower in
# the fixture container), we loop on a scroll-observe cycle that
# stops when EITHER:
#   * the observed event count hasn't grown for
#     ``_SCROLL_IDLE_STREAK`` consecutive 1 s checks AND the fixture
#     container reports ``scrollTop + clientHeight >= scrollHeight``
#     (we are at the bottom), OR
#   * ``_SCROLL_HARD_BUDGET_S`` elapses (prevents runaway scrolls on
#     infinite-list test pages).
_SCROLL_HARD_BUDGET_S = 22       # hard ceiling on the scroll-observe loop
_SCROLL_STEP_WAIT_S = 1.0        # between scrollBy + progress check
_SCROLL_IDLE_STREAK = 4          # consecutive idle checks before we stop
_SCROLL_PX_PER_STEP = 1200       # pixels scrolled per step
_RESPONSE_DRAIN_TIMEOUT_S = 8.0  # cap on awaiting pending response tasks
# A getUpcoming payload CAN report a verified ``TotalCount`` in its
# metadata.  When it is present we use it as the upstream-authoritative
# total and keep scrolling until len(upcoming) reaches that number (up
# to the hard budget).
_UPCOMING_TOTAL_KEYS = ("TotalCount", "Total", "TotalEvents")


# 2026-02 (capture-completeness fix) — JS helper that locates the
# ACTUAL scrollable container around the fixture list, so lazy-load
# triggers that listen on inner-container scroll (not window) fire.
#
# Strategy: pick the deepest ancestor of the first
# ``[data-testid='event-info-wrapper']`` (Calendar) /
# ``[data-testid='table-header-title']`` (All tab) whose
# ``scrollHeight > clientHeight`` AND computed ``overflow-y`` is
# auto/scroll.  Falls back to document.scrollingElement + window.
_FIND_AND_SCROLL_JS = r"""
    (args) => {
        const seedSelector = args.seedSelector || "[data-testid='event-info-wrapper']";
        const px = args.px || 1200;
        function findScrollable(node) {
            let cur = node;
            while (cur && cur !== document.body) {
                try {
                    const cs = window.getComputedStyle(cur);
                    const oy = cs && cs.overflowY;
                    if (cur.scrollHeight - cur.clientHeight > 8 &&
                        (oy === 'auto' || oy === 'scroll' || oy === 'overlay')) {
                        return cur;
                    }
                } catch (e) {}
                cur = cur.parentElement;
            }
            return null;
        }
        const seeds = Array.from(document.querySelectorAll(seedSelector));
        let container = null;
        for (const s of seeds) {
            container = findScrollable(s);
            if (container) break;
        }
        let used = 'window';
        let before = 0, after = 0, max = 0;
        if (container) {
            used = 'container';
            before = container.scrollTop;
            container.scrollTop = Math.min(
                container.scrollTop + px,
                container.scrollHeight - container.clientHeight
            );
            after = container.scrollTop;
            max = container.scrollHeight - container.clientHeight;
        } else {
            const se = document.scrollingElement || document.documentElement;
            before = se.scrollTop;
            window.scrollBy(0, px);
            after = (document.scrollingElement || document.documentElement).scrollTop;
            max = (se.scrollHeight - se.clientHeight) || window.innerHeight;
        }
        const atBottom = max > 0 ? (after >= max - 4) : true;
        return { used, before, after, max, atBottom };
    }
"""


# 2026-02 (capture-completeness fix) — expand only sections whose
# ``aria-expanded`` is explicitly ``false`` (or that have the Betway
# collapsed-chevron data attribute).  Previously we clicked EVERY
# header, which flipped already-open sections closed on the second
# pass of the scroll loop.
_EXPAND_COLLAPSED_JS = r"""
    (args) => {
        const headerSelector = args.headerSelector
            || "span[data-testid='table-header-title']";
        const nodes = Array.from(document.querySelectorAll(headerSelector));
        let clicked = 0, skipped = 0, failed = 0;
        for (const h of nodes) {
            try {
                // Walk up to a clickable ancestor carrying aria-expanded.
                let anchor = h;
                for (let i = 0; i < 5 && anchor && anchor.parentElement; i++) {
                    if (anchor.hasAttribute &&
                        anchor.hasAttribute('aria-expanded')) break;
                    anchor = anchor.parentElement;
                }
                const expanded = (anchor && anchor.getAttribute)
                    ? anchor.getAttribute('aria-expanded')
                    : null;
                if (expanded === 'true') { skipped++; continue; }
                // No aria hook — only click if the sibling fixture list
                // isn't already rendered (detect by searching the next
                // ~5 siblings for a fixture anchor).
                if (expanded === null && anchor && anchor.parentElement) {
                    let found = false;
                    let s = anchor.parentElement.firstElementChild;
                    let cnt = 0;
                    while (s && cnt < 8) {
                        if (s.querySelector &&
                            s.querySelector("a[href*='/grp/soccer/']")) {
                            found = true; break;
                        }
                        s = s.nextElementSibling; cnt++;
                    }
                    if (found) { skipped++; continue; }
                }
                let clickable = anchor;
                for (let j = 0; j < 4; j++) {
                    if (clickable && (clickable.onclick ||
                        (clickable.getAttribute && clickable.getAttribute('role') === 'button'))) break;
                    if (!clickable || !clickable.parentElement) break;
                    clickable = clickable.parentElement;
                }
                if (clickable && clickable.click) {
                    clickable.click();
                    clicked++;
                }
            } catch (e) { failed++; }
        }
        return { clicked, skipped, failed };
    }
"""


async def _scroll_and_observe(
    page,
    *,
    seed_selector: str,
    observe_count_fn,
    hard_budget_s: float = _SCROLL_HARD_BUDGET_S,
    idle_streak: int = _SCROLL_IDLE_STREAK,
    step_wait_s: float = _SCROLL_STEP_WAIT_S,
    expected_total: Optional[int] = None,
) -> Dict[str, Any]:
    """Drive the inner-container scroll loop with bounded observable
    completion.

    Returns a diagnostic dict reporting WHY the loop stopped —
    emitted into ``stats["completion"]`` so operators can inspect
    whether a pass hit the hard budget, stabilised at bottom, or
    satisfied an upstream-reported ``expected_total``.
    """
    import time as _time
    t0 = _time.monotonic()
    prev_count = observe_count_fn()
    idle = 0
    steps = 0
    at_bottom = False
    container_used = "unknown"
    while True:
        now = _time.monotonic()
        if now - t0 >= hard_budget_s:
            return {
                "reason": "hard_budget_reached",
                "steps": steps,
                "elapsed_s": now - t0,
                "observed_count": observe_count_fn(),
                "idle_streak": idle,
                "container_used": container_used,
                "at_bottom": at_bottom,
            }
        try:
            result = await page.evaluate(
                _FIND_AND_SCROLL_JS,
                {"seedSelector": seed_selector,
                 "px": _SCROLL_PX_PER_STEP},
            )
        except Exception as e:  # pragma: no cover — defensive
            return {
                "reason": "scroll_eval_failed",
                "error": str(e),
                "steps": steps,
                "elapsed_s": _time.monotonic() - t0,
                "observed_count": observe_count_fn(),
                "idle_streak": idle,
                "container_used": container_used,
                "at_bottom": at_bottom,
            }
        steps += 1
        container_used = (result or {}).get("used") or container_used
        at_bottom = bool((result or {}).get("atBottom"))
        await asyncio.sleep(step_wait_s)
        cur = observe_count_fn()
        if expected_total is not None and cur >= expected_total:
            return {
                "reason": "reached_expected_total",
                "steps": steps,
                "elapsed_s": _time.monotonic() - t0,
                "observed_count": cur,
                "expected_total": expected_total,
                "idle_streak": idle,
                "container_used": container_used,
                "at_bottom": at_bottom,
            }
        if cur > prev_count:
            prev_count = cur
            idle = 0
            continue
        idle += 1
        # Stable when BOTH the container is bottomed-out AND we've
        # seen ``idle_streak`` consecutive steps with no new events.
        if idle >= idle_streak and at_bottom:
            return {
                "reason": "stable_at_bottom",
                "steps": steps,
                "elapsed_s": _time.monotonic() - t0,
                "observed_count": cur,
                "idle_streak": idle,
                "container_used": container_used,
                "at_bottom": True,
            }
        # Secondary stop: container never changed and we've idled
        # twice as long as the streak (page is static).
        if idle >= idle_streak * 2:
            return {
                "reason": "stable_no_bottom",
                "steps": steps,
                "elapsed_s": _time.monotonic() - t0,
                "observed_count": cur,
                "idle_streak": idle,
                "container_used": container_used,
                "at_bottom": at_bottom,
            }


async def _drain_response_tasks(
    tasks: "List[asyncio.Task]",
    *, timeout_s: float = _RESPONSE_DRAIN_TIMEOUT_S,
) -> Dict[str, Any]:
    """Await every outstanding response-processing task spawned by
    ``page.on('response', …)`` before finalising capture output.
    Returns a diagnostic dict.
    """
    live = [t for t in tasks if not t.done()]
    if not live:
        return {"pending": 0, "drained": 0, "timed_out": 0}
    try:
        done, pending = await asyncio.wait(
            live, timeout=timeout_s, return_when=asyncio.ALL_COMPLETED,
        )
    except Exception as e:  # pragma: no cover
        return {"pending": len(live), "error": str(e)}
    # Cancel any still-pending so we don't leak coroutines after close.
    for t in pending:
        try:
            t.cancel()
        except Exception:
            pass
    return {
        "pending_at_start": len(live),
        "drained": len(done),
        "timed_out": len(pending),
    }


def _upstream_expected_total(payload_meta: Dict[str, Any]) -> Optional[int]:
    """Return an upstream-authoritative total event count from a
    getUpcoming payload when one is present, else ``None``.  Used by
    the scroll loop to stop cleanly as soon as we've captured
    everything Betway claims exists (bounded observable completion).
    """
    for k in _UPCOMING_TOTAL_KEYS:
        v = payload_meta.get(k)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return None

# Matches the normalisation `betway_supported_leagues._key` uses so our
# whitelist lookups line up without having to import it here.
_WS_RE = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# Calendar coverage proof
# ---------------------------------------------------------------------------
# A capture must NEVER mark an entire league as "covered" from a single
# fixture.  Coverage is proven only when all of these hold for the
# (country_key, league_key) scope within the requested time window:
#   1. The record exists and carries non-empty country_key AND league_key.
#   2. ``expected_count`` is a known positive integer (authoritative
#      per-league total — currently populated only by callers that have
#      an upstream source for per-league expected counts).
#   3. ``in_window_count >= expected_count`` — every expected fixture
#      arrived within the requested window.
#   4. ``complete=True`` — the capture-completeness diagnostics (upstream
#      total reached, container bottomed, response tasks drained) did not
#      flag a partial capture.
#   5. If the caller supplies the path-parsed ``country_key`` /
#      ``league_key`` from the Betway URL, both must match the record's
#      scope.  A record for Italy / Serie A can never prove coverage for
#      Brazil / Serie A.
#
# When ANY of these are unknown or disagree, coverage is UNPROVEN and
# the caller must permit supplementation (per-league scraping).
def is_coverage_proven(
    record: Optional[Dict[str, Any]],
    *,
    path_country_key: Optional[str] = None,
    path_league_key: Optional[str] = None,
) -> bool:
    """Return True only when the coverage record proves scoped,
    in-window, complete capture for the requested league.  Any
    unknown / partial / scope-mismatched record returns False.
    """
    if not isinstance(record, dict):
        return False
    ck = str(record.get("country_key") or "")
    lk = str(record.get("league_key") or "")
    if not ck or not lk:
        return False
    if path_country_key is not None and str(path_country_key) != ck:
        return False
    if path_league_key is not None and str(path_league_key) != lk:
        return False
    try:
        expected = record.get("expected_count")
        expected_int = int(expected) if expected is not None else None
    except Exception:
        return False
    if not expected_int or expected_int <= 0:
        return False
    try:
        in_window = int(record.get("in_window_count") or 0)
    except Exception:
        return False
    if in_window < expected_int:
        return False
    return bool(record.get("complete"))


def _norm_key(value: Optional[str]) -> str:
    """League/country match-key — now routes through the shared
    identity module so accent folding (Türkiye ↔ Turkey), punctuation
    and whitespace handling are consistent with the whitelist,
    last-seen ledger and extensions catalog.
    """
    if not value:
        return ""
    try:
        from betway_league_identity import league_match_key
        return league_match_key(value)
    except Exception:
        return _WS_RE.sub("", value.lower())


# 2026-02 (hardening) — ONLY these URL shapes are treated as
# authoritative Betway event-ID carriers.  Any other string — UUIDs,
# hash tokens, unrelated URLs, free-form text that happens to end in
# digits — MUST be rejected so the caller falls back to
# ``_fallback_identity`` instead of inventing a fake ID by scraping
# trailing digits.  Verified against real captures in
# ``tests/fixtures/calendar_ca/*`` where ldjson emits
# ``https://betway.com/.../event/<digits>`` (and the en-ca variant
# ``https://www.betway.com/en-ca/...``).
_BETWAY_EVENT_URL_RE = re.compile(
    r"""^https?://                       # scheme
        (?:www\.)?betway\.com            # Betway host only
        (?::\d+)?                        # optional port
        /[^?\#]*?                        # path prefix (non-greedy)
        /event/(?P<eid>[1-9]\d{0,17})    # /event/<positive digits>
        (?:/|\?|\#|$)                    # end-of-segment anchor
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _parse_authoritative_event_id(raw: Any) -> Optional[int]:
    """Coerce an authoritative Betway event identifier to ``int``.

    Accepted shapes (hardened 2026-02):

    * Positive ``int`` — the native shape of ``EventSummaries[*].EventId``
      on the legacy XHR payload.
    * Positive ``int``-valued ``float`` — defensive coercion for JSON
      decoders that widen integers.
    * ``str`` that is PURELY digits — ``"17359216"`` — as emitted by
      the v2 ``groupName`` flight stream's ``id`` field.
    * ``str`` matching the explicit Betway event URL schema
      ``https://(www.)?betway.com/.../event/<digits>[/?#]`` — as
      emitted by ldjson ``identifier`` / ``@id``.  Host MUST be
      ``betway.com`` (or ``www.betway.com``); the path MUST contain
      the literal segment ``/event/`` immediately preceding the id.

    Everything else — UUIDs, hash tokens, non-Betway URLs, free-form
    strings that merely end in digits, negative / zero ints, booleans,
    ``None`` — returns ``None`` so callers fall back to the
    ``_fallback_identity`` tuple rather than invent a fake ID by
    scraping trailing digits.  This is what keeps two distinct
    fixtures whose raw identifiers happen to end in the same digit
    run from being deduped into one.
    """
    # Booleans are a subclass of int in Python — guard FIRST.
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        # NaN and ±inf reject early — ``int(inf)`` would raise
        # OverflowError and NaN is false under every comparison.
        # Integer-valued positive floats only otherwise.
        if raw != raw or raw in (float("inf"), float("-inf")):
            return None
        if raw > 0 and raw == int(raw):
            return int(raw)
        return None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        # Bare numeric string → direct cast.  ``str.isdigit`` rejects
        # leading '+' / '-' / whitespace so we can't accidentally
        # accept a negative here.
        if s.isdigit():
            try:
                v = int(s)
            except Exception:
                return None
            return v if v > 0 else None
        # Explicit Betway event URL — the ONLY accepted non-numeric
        # string shape.  ``fullmatch`` on the compiled pattern would
        # over-constrain the trailing anchor; ``match`` is correct
        # because the regex itself anchors to ``$`` or a delimiter.
        m = _BETWAY_EVENT_URL_RE.match(s)
        if m is not None:
            try:
                v = int(m.group("eid"))
            except Exception:
                return None
            return v if v > 0 else None
        return None
    return None


def _fallback_identity(country: Optional[str], league: Optional[str],
                       home: Optional[str], away: Optional[str],
                       kickoff_iso: Optional[str]
                       ) -> Optional[Tuple[str, str, str, str, str]]:
    """Stable identity for events WITHOUT an authoritative Betway event ID.

    The tuple is ``(country_key, league_key, home_key, away_key,
    kickoff_utc_iso)`` where the kickoff is the FULL UTC timestamp —
    NOT a day-only prefix — so two fixtures between the same teams on
    the same date with different kickoffs stay distinct.  Returns
    ``None`` when any component is missing so ambiguous rows are
    preserved as-is instead of being silently merged with other
    unknown-ID rows.
    """
    if not (home and away and kickoff_iso):
        return None
    try:
        s = kickoff_iso.replace("Z", "+00:00") if "Z" in kickoff_iso else kickoff_iso
        ko = datetime.fromisoformat(s)
    except Exception:
        return None
    if ko.tzinfo is None:
        ko = ko.replace(tzinfo=timezone.utc)
    else:
        ko = ko.astimezone(timezone.utc)
    hk = _norm_key(home)
    ak = _norm_key(away)
    if not (hk and ak):
        return None
    return (
        _country_norm_key(country),
        _norm_key(league),
        hk,
        ak,
        ko.isoformat(),
    )


def _country_norm_key(value: Optional[str]) -> str:
    """Country match-key with the shared alias map applied —
    ``Türkiye`` → ``turkey``, ``USA`` → ``unitedstates``,
    ``South Korea`` / ``Korea Republic`` → ``southkorea``, etc.

    Matches the key shape ``betway_supported_leagues._load_whitelist``
    writes into ``by_country`` (which uses
    ``betway_supported_leagues._country_key`` — same shared helper).
    Without this, ``_match_whitelist`` looked up ``("turkiye",
    "superlig")`` against a whitelist that stored the Turkey row as
    ``("turkey", "superlig")`` and silently missed.
    """
    if not value:
        return ""
    try:
        from betway_league_identity import country_match_key
        ck = country_match_key(value)
        if ck:
            return ck
    except Exception:
        pass
    return _norm_key(value)


_CONFEDERATION_PREFIX_RE = re.compile(
    r"^\s*(uefa|conmebol|caf|afc|concacaf|ofc|fifa)\b",
    re.IGNORECASE,
)

# Generic Betway buckets we never want in the whitelist pipeline,
# regardless of what aliases exist.  Specific named competitions
# ("UEFA Youth League", "UEFA U21 Championship", "CONMEBOL U20
# Championship") survive via the confederation-prefix carve-out.
# 2026-11-12 (ticket 298874) — only esports is a hard, unconditional
# drop now.  Youth and reserve leagues are real ndakubet-covered
# competitions and must flow through the normal whitelist/auto-grow
# path below instead of being discarded up front.
#
# 2026-11-13 — the local pattern is kept as a fallback only.  The
# capture layer now routes through
# :func:`betway_league_identity.is_esports_identity`, which also
# catches Valhalla Cup, Valkyrie Cup, AdriaticLeague, Esports Battle
# and the ``esoccer battle`` row the earlier replay accepted.  The
# confederation-prefix carve-out (``UEFA Youth League``) is applied
# BEFORE the shared predicate so we don't accidentally reject a
# legitimate international youth tournament.
_ESPORTS_RE = re.compile(
    r"""
    (?:
          \besoccer\b
        | \be-?sports?\b
        | \bgt\s+leagues?\s*$
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _is_generic_youth_or_reserve(
    league: str,
    *,
    country: Optional[str] = None,
    aliases: Optional[List[str]] = None,
) -> bool:
    """True when the capture should drop ``league`` as an esports
    bucket.  Delegates to the shared
    :func:`betway_league_identity.is_esports_identity` so the capture
    layer, whitelist loader, catalog sync and reconciliation CLI all
    agree on one predicate.

    2026-11-13 — the shared predicate runs **before** the
    confederation-prefix carve-out so a prefix such as ``UEFA`` can
    never bypass an esports hit.  Synthetic case that previously
    passed: ``country='Esoccer'`` + ``league='UEFA Esoccer Cup'``
    returned False because the prefix early-return fired first; now
    the esports marker in the league name (and the
    ``country='Esoccer'`` bucket) trips the predicate first and the
    carve-out only applies to clean names like ``UEFA Youth League``.
    """
    s = (league or "").strip()
    if not s:
        return False
    # 1. Shared esports predicate — HIGHEST priority.  Looks at the
    #    country/bucket, the full league text AND any aliases.  This
    #    covers Valhalla Cup, Valkyrie Cup, AdriaticLeague, Esports
    #    Battle AND confederation-prefixed esports buckets.
    try:
        from betway_league_identity import is_esports_identity
        if is_esports_identity(country=country, league=s, aliases=aliases):
            return True
    except Exception:
        pass
    # 2. Legacy local regex — kept as a bootstrap fallback if the
    #    identity module can't be imported.
    if _ESPORTS_RE.search(s):
        return True
    # 3. Confederation-prefixed competitions ("UEFA Youth League",
    #    "CONMEBOL U20 Championship") — ONLY reached after the
    #    esports predicate has cleared the name.  Reaching this
    #    branch means the league is NOT esports.
    if _CONFEDERATION_PREFIX_RE.search(s):
        return False
    return False


def _match_whitelist(
    country: Optional[str],
    league: Optional[str],
    whitelist: Dict[str, Any],
    *,
    pending_additions: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Return the whitelist row for (country, league) matching either
    the Betway name or any app alias.  International competitions
    ignore the country dimension.

    2026-11-13 — when the caller supplied a country that does NOT
    resolve to any row in the whitelist, we DO NOT fall back to a
    cross-country league-only search anymore.  Previously such a
    fallback silently promoted "Algeria / Ligue 1" to the France /
    Ligue 1 row (regression 1) when the Algeria row was missing.
    The countryless fallback is still used when ``country`` is truly
    absent (empty / None) — the whitelist is responsible for
    deciding whether an unambiguous same-named league is safe.
    Ambiguous league-only inputs continue to return ``None``.

    2026-11-12 (ticket 298874) — the whitelist is no longer a hard
    gate.  Esports is still dropped outright (``None``, no addition).
    Everything else that doesn't match an existing row is auto-grown:
    a synthetic row is returned immediately so this capture keeps the
    fixture, and the (country, league) pair is recorded into
    ``pending_additions`` so the caller can persist it to
    ``betway_supported_leagues`` once per capture (not once per
    fixture).  Returns ``None`` only for esports or when ``league`` is
    empty.
    """
    if not league:
        return None
    # Esports is the only hard, unconditional drop now — ticket 298874.
    if _is_generic_youth_or_reserve(league, country=country):
        return None
    nk = _norm_key(league)
    if not nk:
        return None
    intl = whitelist.get("intl") or {}
    if nk in intl:
        return intl[nk]
    # 2026-11-13 — country axis uses ``_country_norm_key`` (shared
    # identity alias map) so Türkiye vs Turkey, USA vs United States
    # and FYR vs North Macedonia all match the whitelist's
    # ``by_country`` index, which is built with the same helper in
    # ``betway_supported_leagues._load_whitelist``.
    ck = _country_norm_key(country)
    by_country = whitelist.get("by_country") or {}
    if ck:
        row = by_country.get((ck, nk))
        if row is not None:
            return row
        if ck in ("internationalclub", "international") and nk in intl:
            return intl[nk]
        # 2026-11-13 — the caller gave us a specific country and we
        # couldn't find a row for it.  Do NOT bounce to the league-
        # only fallback: that silently promoted "Algeria / Ligue 1"
        # to the France / Ligue 1 row.  Fall through to auto-grow
        # which records a pending-addition keyed by (country,
        # league), preserving the scoped identity.
    else:
        # 2026-02 — Country is truly absent for a DOMESTIC-looking
        # fixture.  The previous league-only fallback returned the
        # single matching whitelist row (``Ligue 1`` → France when
        # France was the only candidate).  That is "guess from the
        # whitelist's uniqueness" which the shared-identity policy
        # forbids: a bare Algerian "Ligue 1" fixture must not be
        # silently promoted to France merely because no Algeria row
        # exists yet.  Only international competitions (matched via
        # the ``intl`` dict above on league-key alone) resolve
        # without a country.  Anything else is UNRESOLVED and
        # excluded from confirmed country-specific availability.
        return None

    # 2026-11-12 (ticket 298874) — genuinely new league Betway is
    # showing us that nothing in the whitelist (hand-seeded or already
    # auto-grown) recognises.  Auto-grow instead of dropping: return a
    # synthetic row so this capture keeps the fixture, and queue the
    # pair for persistence so future runs see it as a known row too.
    #
    # 2026-11 (whitelist-cleanup) — REFUSE to auto-grow when the country
    # column is empty.  A country-less non-international row is noise
    # (the auto-grower emitted a lot of these when upstream capture
    # didn't carry a country) and the new country-bucket esports check
    # can't filter esports out of a bare league name reliably.  The
    # row is dropped (returns None) so the capture excludes the fixture
    # rather than polluting the whitelist.
    display_league = league.strip()
    display_country = (country or "").strip() or None
    if not display_country:
        return None
    synth_row = {
        "betway_name": display_league,
        "country": display_country,
        "is_international": False,
        "app_aliases": [display_league],
        "source": "auto_grown",
    }
    if pending_additions is not None:
        add_key = (ck or "", nk)
        if add_key not in pending_additions:
            pending_additions[add_key] = synth_row
    return synth_row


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


GROUP_NAME_SCHEMA_FIELDS = (
    "groupName", "subcategoryName", "groupCName", "subcategoryCName",
    "id", "startsAt", "categoryCName",
)


def adapt_group_name_event(
    raw: Dict[str, Any],
    *,
    date_window_start_utc: Optional[datetime] = None,
    date_window_end_utc: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Adapt one raw Betway groupName/subcategoryName event into the
    common event shape used by the rest of the pipeline.

    Verified fields (Task 1 brief):

      * ``groupName``        — competition display name.
      * ``subcategoryName``  — country OR international bucket.
      * ``groupCName``       — competition URL slug.
      * ``subcategoryCName`` — country/bucket URL slug.
      * ``id``               — authoritative Betway event identity.
      * ``startsAt``         — ISO kickoff with explicit tz.
      * ``categoryCName``    — sport (``'soccer'``).

    Returns ``None`` when:
      * ``categoryCName`` is not ``'soccer'``.
      * The event is marked ``outright``.
      * Required fields are missing.
      * ``startsAt`` falls outside ``[date_window_start_utc,
        date_window_end_utc)``.
      * The identity is esports.

    The adapter is deliberate — it does NOT walk every nested object
    with a ``groupName``; callers are responsible for passing only
    events belonging to the current Calendar date/window.
    """
    try:
        if raw.get("categoryCName") and str(raw["categoryCName"]).lower() != "soccer":
            return None
    except Exception:
        return None
    if raw.get("outright") is True:
        return None

    eid = raw.get("id")
    if eid is None:
        return None
    try:
        eid = int(eid)
    except (TypeError, ValueError):
        return None

    league = (raw.get("groupName") or "").strip() or None
    country_or_bucket = (raw.get("subcategoryName") or "").strip() or None
    if not league:
        return None

    league_slug = raw.get("groupCName") or None
    country_slug = raw.get("subcategoryCName") or None

    starts_at = raw.get("startsAt")
    kickoff_dt: Optional[datetime] = None
    if isinstance(starts_at, str) and starts_at.strip():
        try:
            s = starts_at.strip().replace("Z", "+00:00")
            parsed = datetime.fromisoformat(s)
        except Exception:
            parsed = None
        if parsed is not None:
            # Attach UTC when no tz-info is present so downstream
            # comparisons are always tz-aware.
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            kickoff_dt = parsed

    window_requested = (
        date_window_start_utc is not None
        or date_window_end_utc is not None
    )
    if window_requested:
        # 2026-02 — if a window is requested, a VALID tz-aware kickoff
        # is required.  Missing or unparseable ``startsAt`` can no
        # longer silently survive the filter.  The bounds themselves
        # must also be tz-aware so the comparison is unambiguous.
        if kickoff_dt is None:
            return None
        if (
            date_window_start_utc is not None
            and date_window_start_utc.tzinfo is None
        ):
            date_window_start_utc = date_window_start_utc.replace(
                tzinfo=timezone.utc,
            )
        if (
            date_window_end_utc is not None
            and date_window_end_utc.tzinfo is None
        ):
            date_window_end_utc = date_window_end_utc.replace(
                tzinfo=timezone.utc,
            )
        # Half-open interval [start, end).  Lower bound inclusive,
        # upper bound exclusive — matches the legacy stitch's cutoff
        # semantics.
        if (
            date_window_start_utc is not None
            and kickoff_dt < date_window_start_utc
        ):
            return None
        if (
            date_window_end_utc is not None
            and kickoff_dt >= date_window_end_utc
        ):
            return None

    try:
        from betway_league_identity import (
            build_identity, is_esports_identity, is_international_country,
        )
        if is_esports_identity(country=country_or_bucket, league=league):
            return None
        intl = is_international_country(country_or_bucket)
        ident = build_identity(
            country=country_or_bucket, league=league,
            country_slug=country_slug, league_slug=league_slug,
            betway_event_id=str(eid), source="calendar_v2",
        )
        country_key = ident.country_key
        league_key = ident.league_key
    except Exception:
        country_key = _country_norm_key(country_or_bucket)
        league_key = _norm_key(league)
        intl = False

    return {
        "betway_event_id": eid,
        "country_display": country_or_bucket,
        "league_display": league,
        "country_slug": country_slug,
        "league_slug": league_slug,
        "country_key": country_key,
        "league_key": league_key,
        "is_international": intl,
        "starts_at_raw": starts_at,
        "kickoff_utc": kickoff_dt,
        "source": "calendar_v2",
    }


def adapt_group_name_events(
    raw_events: Iterable[Dict[str, Any]],
    *,
    date_window_start_utc: Optional[datetime] = None,
    date_window_end_utc: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Batch wrapper that also deduplicates by ``betway_event_id``.

    Regression 6 — identical team/kickoff pairs under DIFFERENT
    event IDs must be preserved as two events; only repeated copies
    of the SAME event ID are deduplicated.
    """
    out: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for r in raw_events or []:
        ev = adapt_group_name_event(
            r,
            date_window_start_utc=date_window_start_utc,
            date_window_end_utc=date_window_end_utc,
        )
        if ev is None:
            continue
        eid = ev["betway_event_id"]
        if eid in seen_ids:
            continue
        seen_ids.add(eid)
        out.append(ev)
    return out


# ---------------------------------------------------------------------------
# 2026-11-13 — Task 1 wiring: raw payload walker
# ---------------------------------------------------------------------------
_V2_REQUIRED_FIELDS = (
    "groupName", "subcategoryName", "id", "startsAt", "categoryCName",
)


def extract_group_name_schema_events(payload: Any) -> List[Dict[str, Any]]:
    """Walk a JSON payload and collect every dict that carries the full
    ``groupName``/``subcategoryName`` Calendar event schema.

    Unlike the loose probe walker, this one is **strict**: a node must
    have ALL of ``groupName``, ``subcategoryName``, ``id``, ``startsAt``
    AND ``categoryCName`` to be collected.  This excludes unrelated
    nested objects (e.g. breadcrumb crumbs, filter buckets, promo
    tiles) that happen to ship a ``groupName`` property.

    Once a matching node is collected we do NOT recurse into it — that
    guarantees nested child dicts (odds markets, competitor blocks)
    cannot be double-counted as events.

    Keyed de-duplication is left to ``adapt_group_name_events`` (by
    ``betway_event_id``).  This walker only returns raw dicts.
    """
    if payload is None:
        return []
    out: List[Dict[str, Any]] = []
    stack: List[Any] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            if all(k in node for k in _V2_REQUIRED_FIELDS):
                out.append(node)
                # do NOT recurse into a matched event
                continue
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    return out


# ---------------------------------------------------------------------------
# 2026-02 — Next.js RSC (``text/x-component``) flight-stream extractor
# ---------------------------------------------------------------------------
# The verified live source for the Canadian Calendar is NOT the legacy
# ``/api/sports/content/getUpcoming`` XHR (that endpoint is not called
# on en-ca).  The data is embedded in a Next.js RSC flight stream
# served from ``/g/en-ca/sports/cat/soccer/calendar/matches`` as
# ``Content-Type: text/x-component``.  Flight streams are NOT valid
# JSON; they are a sequence of annotated chunks like::
#
#     0:["$","$L1",null,{"nested":{"events":{"17457121":{"id":17457121,
#         "version":6,"name":"Real Valladolid - Castellon","outright":false,
#         "groupName":"La Liga 2","subcategoryName":"Spain",...}}}}]
#
# Each event is a leaf object with every field we rely on
# (``id``, ``groupName``, ``subcategoryName``, ``categoryCName``,
# ``startsAt``).  To pull them out we anchor on the canonical shape
# ``"id":<digits>,"version":<digits>`` (every Betway catalogue event
# carries both), brace-balance from the opening ``{`` immediately
# preceding the anchor, and ``json.loads`` the resulting blob.
# Anything that doesn't parse or doesn't carry all five required
# fields is discarded — so unrelated inner objects (markets, promo
# tiles) can never be mistaken for events.
_FLIGHT_EVENT_ANCHOR = re.compile(r'"id":\d+,"version":\d+')


def extract_group_name_schema_events_from_flight(
    text: str,
) -> List[Dict[str, Any]]:
    """Pull every full-schema event out of a Next.js RSC flight stream.

    Returns raw event dicts; de-duplication by ``id`` is left to
    :func:`adapt_group_name_events`.
    """
    if not text:
        return []
    out: List[Dict[str, Any]] = []
    required = set(_V2_REQUIRED_FIELDS)
    for m in _FLIGHT_EVENT_ANCHOR.finditer(text):
        anchor = m.start()
        # Walk back to the opening ``{`` of the enclosing event.  Be
        # string-aware so ``"name":"foo { bar"}`` cannot confuse us.
        i = anchor
        depth = 0
        while i >= 0:
            c = text[i]
            if c == '}':
                depth += 1
            elif c == '{':
                if depth == 0:
                    break
                depth -= 1
            i -= 1
        if i < 0:
            continue
        start = i
        # Forward string-aware brace balance.
        j = start
        depth = 0
        in_str = False
        esc = False
        while j < len(text):
            c = text[j]
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_str = not in_str
            elif not in_str:
                if c == '{':
                    depth += 1
                elif c == '}':
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j >= len(text):
            continue
        blob = text[start:j + 1]
        try:
            ev = json.loads(blob)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if not required.issubset(ev.keys()):
            continue
        out.append(ev)
    return out


def _teams_from_raw_v2(raw: Dict[str, Any]) -> Tuple[str, str]:
    """Best-effort home/away team extraction from a v2-schema raw
    event.  Returns ``("", "")`` when nothing usable is present.

    Betway's v2 shape commonly carries either an ``eventName`` string
    (``"Home - Away"`` / ``"Home vs Away"``) or explicit
    ``homeTeamName`` / ``awayTeamName`` fields.  Anything else is
    returned empty so the calling site can drop the fixture rather
    than fabricate team names.
    """
    home = (raw.get("homeTeamName") or raw.get("homeTeam") or "").strip() \
        if isinstance(raw.get("homeTeamName") or raw.get("homeTeam"), str) \
        else ""
    away = (raw.get("awayTeamName") or raw.get("awayTeam") or "").strip() \
        if isinstance(raw.get("awayTeamName") or raw.get("awayTeam"), str) \
        else ""
    if home and away:
        return home, away
    name = raw.get("eventName") or raw.get("name") or ""
    if isinstance(name, str):
        for sep in (" - ", " vs ", " v ", " @ "):
            if sep in name:
                h, _, a = name.partition(sep)
                h, a = h.strip(), a.strip()
                if h and a:
                    return h, a
    return "", ""



def _build_card(home: str, away: str,
                h_dec: Optional[float], d_dec: Optional[float],
                a_dec: Optional[float], kickoff_iso: Optional[str],
                event_id: Optional[int],
                *,
                country: Optional[str] = None,
                league: Optional[str] = None,
                country_slug: Optional[str] = None,
                league_slug: Optional[str] = None,
                source: Optional[str] = None,
                fallback_identity: Optional[
                    Tuple[str, str, str, str, str]
                ] = None) -> Dict[str, Any]:
    """Build a canonical fixture card.

    2026-11-13 (Task 1) — carry country, league and Betway slugs
    through the pipeline so downstream merging / lookup can key by
    the SCOPED identity rather than guessing from the league label
    alone.  ``source`` defaults to ``'calendar_feed'`` for back-
    compat but adapters that consume the new
    ``groupName``/``subcategoryName`` schema should set
    ``source='calendar_v2'`` (or similar) so provenance is
    traceable.
    """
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
        # 2026-02 — when ``event_id`` is None the capture reports the
        # fallback identity tuple (country_key, league_key, home_key,
        # away_key, kickoff_utc_iso) so downstream consumers know this
        # row was NOT identified by an authoritative Betway event ID
        # and can merge same-identity observations without confusing
        # them with ID-keyed cards.
        "fallback_identity": fallback_identity,
        # 2026-11-13 (Task 1) — metadata carried through the card
        # so downstream merging / adapters can key by the SCOPED
        # (country, league) identity.
        "betway_country": country or None,
        "betway_league": league or None,
        "betway_country_slug": country_slug or None,
        "betway_league_slug": league_slug or None,
        "source": source or "calendar_feed",
    }


# ---------------------------------------------------------------------------
# Source A — Calendar
# ---------------------------------------------------------------------------
async def capture_calendar_feed(
    context: BrowserContext,
    whitelist: Dict[str, Any],
    db=None,
    db_call=None,
) -> Dict[str, Any]:
    """Visit the soccer /calendar page, capture getUpcoming + getEvents,
    stitch them, whitelist-filter and group by the whitelist row's
    ``betway_name`` (lower-case).

    Opens a FRESH BrowserContext on the same browser (inheriting the
    proxy + UA kwargs) so cookies / state from the scraper's shared
    session can't suppress Betway's Upcoming API.

    ``db`` (ticket 298874, 2026-11-12): when given, any league Betway
    shows that isn't on the whitelist yet (and isn't esports) is
    auto-added to ``betway_supported_leagues`` once per call, instead
    of being silently dropped.
    """
    pending_additions: Dict[Tuple[str, str], Dict[str, Any]] = {}
    # Requested time window — fixtures with kickoff inside this window
    # are the only ones that contribute to coverage.  Stored on stats
    # so downstream consumers can audit what window was measured.
    _window_start = datetime.now(timezone.utc)
    from datetime import timedelta as _td
    _window_end = _window_start + _td(hours=24)
    stats: Dict[str, Any] = {
        "events_by_league": {},    # betway_name_lower -> [card, ...]
        "auto_grown_leagues": [],  # [(country, betway_name), ...] persisted this run
        "raw_event_count": 0,
        "whitelisted_event_count": 0,
        "filtered_out_event_count": 0,
        "league_count": 0,
        "country_count": 0,
        "took_s": 0.0,
        "error": None,
        "endpoints_seen": [],
        # 2026-02 (coverage fix) — structured coverage records keyed by
        # the SCOPED identity ``(country_key, league_key)``.  A league
        # is only ever "proven covered" via :func:`is_coverage_proven`,
        # never from a single-fixture add.
        "coverage": {},
        "proven_covered_pairs": set(),  # (country_key, league_key) pairs where coverage is proven
        "covered_pairs": set(),         # legacy alias; now mirrors proven_covered_pairs
        "window_start_utc": _window_start.isoformat(),
        "window_end_utc": _window_end.isoformat(),
        # 2026-02 capture-completeness diagnostics
        "completion": None,       # dict from _scroll_and_observe
        "response_drain": None,   # dict from _drain_response_tasks
        "expand_result": None,    # dict from _EXPAND_COLLAPSED_JS
        "upstream_total": None,   # authoritative TotalCount if emitted
    }
    t0 = time.monotonic()
    upcoming: List[Dict[str, Any]] = []
    tables: Dict[str, Dict[str, Any]] = {}
    events_detail: Dict[int, Dict[str, Any]] = {}
    outcomes_by_market: Dict[int, List[Dict[str, Any]]] = {}
    markets_by_event: Dict[int, List[Dict[str, Any]]] = {}

    # 2026-02 capture-completeness — track response-processing tasks so
    # finalisation waits for ALL in-flight payload decodes before
    # returning.  Fixed-sleep + fire-and-forget ``asyncio.create_task``
    # dropped late responses on the floor.
    response_tasks: List[asyncio.Task] = []
    upstream_total_container: Dict[str, Optional[int]] = {"value": None}

    fresh_ctx = None
    page = None
    raw_v2_events: List[Dict[str, Any]] = []
    # 2026-02 — hoist DOM harvest list to the outer scope so the
    # post-legacy DOM supplement block (below) can consume it even
    # though it is populated inside the Playwright try/finally.
    dom_events: List[Dict[str, Any]] = []
    try:
        # Build a fresh context on the same browser so the warm-up /
        # discovery cookies on `context` don't skew Betway's response.
        fresh_ctx = await _fresh_context_like(context)
        page = await fresh_ctx.new_page()

        async def on_response(resp):
            u = resp.url
            # 2026-02 — Canadian calendar is served as a Next.js RSC
            # flight stream from ``/sports/cat/soccer/calendar/matches``
            # (``Content-Type: text/x-component``).  The legacy XHR
            # endpoints below may not fire on en-ca; we parse the
            # flight stream for the authoritative groupName schema
            # independently of the legacy path, so Calendar
            # membership is preserved on both response variants.
            if "/sports/cat/soccer/calendar/matches" in u:
                try:
                    body = await resp.body()
                except Exception:
                    return
                if not body:
                    return
                try:
                    text = body.decode("utf-8", errors="ignore")
                except Exception:
                    return
                stats["endpoints_seen"].append("rsc:calendar/matches")
                try:
                    for ev in extract_group_name_schema_events_from_flight(
                        text,
                    ):
                        raw_v2_events.append(ev)
                except Exception:
                    pass
                return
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
            # 2026-11-13 (Task 1) — collect v2 groupName-schema events
            # from ANY captured JSON response.  Walker is strict (all
            # schema fields required) and does not recurse into
            # matched nodes, so unrelated nested objects that happen
            # to carry a groupName are ignored.
            try:
                for ev in extract_group_name_schema_events(j):
                    raw_v2_events.append(ev)
            except Exception:
                pass
            if name == "getUpcoming":
                # 2026-02 capture-completeness — upstream-authoritative
                # event count enables early-exit when the scroll loop
                # has captured everything Betway claims exists.
                try:
                    exp = _upstream_expected_total(j if isinstance(j, dict) else {})
                    if exp is not None:
                        cur = upstream_total_container.get("value")
                        if cur is None or exp > cur:
                            upstream_total_container["value"] = exp
                except Exception:
                    pass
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

        def _spawn_response_task(r):
            # Track every response-processing task so finalisation can
            # await them before returning.  Discard completed tasks
            # inline so the list doesn't grow unbounded on heavy pages.
            task = asyncio.create_task(on_response(r))
            response_tasks.append(task)

        page.on("response", _spawn_response_task)

        try:
            _goto_response = await page.goto(
                CALENDAR_URL, wait_until="domcontentloaded",
                timeout=_GOTO_TIMEOUT_MS,
            )
        except Exception as e:
            stats["error"] = f"goto failed: {e}"
            return stats

        # 2026-02 — Canadian response source verification.  The
        # CALENDAR_URL carries an ``/en-ca/`` locale slug, but Betway
        # may redirect based on proxy geo or serve a generic UK/ZA
        # payload when the IP is non-CA.  Record what we actually
        # landed on (final URL, HTTP status, Content-Language +
        # Content-Type) and flag what remains UNVERIFIED so
        # downstream auditors can tell inferred-from-URL from
        # confirmed-by-response.
        src_info: Dict[str, Any] = {
            "requested_url": CALENDAR_URL,
            "final_url": None,
            "status": None,
            "content_language": None,
            "content_type": None,
            "server": None,
            "set_cookie_hints": [],
            "locale_slug": "en-ca",
            "locale_slug_in_final_url": None,
            "unverified": [],
        }
        try:
            if _goto_response is not None:
                src_info["final_url"] = _goto_response.url
                src_info["status"] = _goto_response.status
                try:
                    headers = await _goto_response.all_headers()
                except Exception:
                    try:
                        headers = _goto_response.headers
                    except Exception:
                        headers = {}
                headers = {k.lower(): v for k, v in (headers or {}).items()}
                src_info["content_language"] = headers.get("content-language")
                src_info["content_type"] = headers.get("content-type")
                src_info["server"] = headers.get("server")
                sc = headers.get("set-cookie") or ""
                for token in ("country=", "geo=", "region=", "locale="):
                    idx = sc.lower().find(token)
                    if idx >= 0:
                        src_info["set_cookie_hints"].append(
                            sc[idx:idx + 60]
                        )
                final_url = (src_info["final_url"] or "").lower()
                src_info["locale_slug_in_final_url"] = (
                    "/en-ca/" in final_url
                )
        except Exception as e:  # pragma: no cover — diagnostic only
            src_info["probe_error"] = str(e)
        # Mark the explicit unverified axes — these need live-pod
        # confirmation, not static code analysis.
        if not src_info.get("content_language"):
            src_info["unverified"].append(
                "content_language header not present — Canadian locale "
                "inferred from URL slug only"
            )
        if src_info.get("locale_slug_in_final_url") is False:
            src_info["unverified"].append(
                "final_url does NOT contain /en-ca/ — Betway may have "
                "redirected to a non-Canadian locale based on proxy geo"
            )
        if src_info.get("status") and int(src_info["status"]) >= 400:
            src_info["unverified"].append(
                f"non-2xx response status={src_info['status']!r}"
            )
        src_info["unverified"].append(
            "pricing currency (CAD) and odds-format (American default) "
            "NOT asserted in capture — inferred from URL locale only"
        )
        stats["response_source"] = src_info
        # Initial idle — lets the first getUpcoming XHR fire so the
        # upstream TotalCount is available before we start scrolling.
        await asyncio.sleep(_IDLE_WAIT_S)

        # 2026-02 capture-completeness —
        # (1) Expand only sections whose aria-expanded="false" so
        #     lazy-rendered inner fixture lists hydrate.  Idempotent
        #     callers won't flip already-open sections closed.
        try:
            exp_res = await page.evaluate(
                _EXPAND_COLLAPSED_JS,
                {"headerSelector": "span[data-testid='table-header-title']"},
            )
            stats["expand_result"] = exp_res
        except Exception as e:  # pragma: no cover — defensive
            stats["expand_result"] = {"error": str(e)}

        # (2) Scroll the ACTUAL fixture container (not window) in a
        #     bounded loop that stops on upstream TotalCount reached,
        #     consecutive-idle at container bottom, or hard budget.
        def _observe_events() -> int:
            # Prefer v2 event ids (unique Betway event id) when
            # present; fall back to upcoming length so legacy /
            # getUpcoming responses still progress the loop.
            v2 = len({ev.get("id") for ev in raw_v2_events if ev.get("id")})
            return max(v2, len(upcoming))

        try:
            completion = await _scroll_and_observe(
                page,
                seed_selector="[data-testid='event-info-wrapper']",
                observe_count_fn=_observe_events,
                expected_total=upstream_total_container.get("value"),
            )
            stats["completion"] = completion
        except Exception as e:  # pragma: no cover
            stats["completion"] = {"error": str(e)}

        # (3) One more settle so any in-flight XHR triggered by the
        #     final scroll completes before we drain response tasks.
        await asyncio.sleep(_SETTLE_S)

        # Snapshot the authoritative total once scrolling finishes.
        stats["upstream_total"] = upstream_total_container.get("value")

        # 2026-02 — DOM/ldjson harvest: SUPPLEMENT the legacy XHR
        # stitch rather than replace it.  The previous gate (``if not
        # upcoming``) only ran DOM harvest when the proxy IP got the
        # SSR variant of /calendar with zero ``getUpcoming`` XHRs.
        # In mixed deployments where the XHR path returned a partial
        # list the DOM-only remainder was silently discarded.  We now
        # always run the DOM extractor and merge rows that are not
        # already captured by the XHR path (dedup key = normalized
        # ``(home, away, start)``).
        try:
            dom = await page.evaluate(
                r"""() => {
                    const norm = s => (s || '').toLowerCase()
                        .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
                        .replace(/[^a-z0-9]+/g, ' ').trim();
                    function pickTeam(raw){
                        if(!raw) return '';
                        if(typeof raw==='string') return raw.trim();
                        if(typeof raw==='object' && typeof raw.name==='string')
                            return raw.name.trim();
                        return '';
                    }
                    function teamsFromEvent(ev){
                        let home = pickTeam(ev.homeTeam) || pickTeam(ev.home);
                        let away = pickTeam(ev.awayTeam) || pickTeam(ev.away);
                        if ((!home || !away) && Array.isArray(ev.competitor)) {
                            const names = ev.competitor.map(pickTeam).filter(Boolean);
                            if (names.length >= 2) {
                                home = home || names[0];
                                away = away || names[1];
                            }
                        }
                        if ((!home || !away) && typeof ev.name==='string') {
                            const m = ev.name.match(
                                /^\s*(.+?)\s+(?:vs\.?|v|vs|-|—|@)\s+(.+?)\s*$/i);
                            if (m) { home = home || m[1].trim();
                                     away = away || m[2].trim(); }
                        }
                        return [home, away];
                    }

                    // Collect SportsEvents from every ldjson script
                    // on the page (calendar may ship one per section).
                    const events = [];
                    document.querySelectorAll(
                        "script[type='application/ld+json'], " +
                        "script[data-testid='ldjson-events']"
                    ).forEach(s => {
                        let data = null;
                        try { data = JSON.parse(s.textContent); } catch(e){}
                        if (!data) return;
                        let raw = (data && data['@graph']) || data;
                        if (!Array.isArray(raw)) raw = [raw];
                        for (const x of raw) {
                            if (x && x['@type'] === 'SportsEvent') events.push(x);
                        }
                    });

                    // Build table-sections: {header, event_wrappers, odds}
                    const sections = [];
                    // Betway renders league headers as
                    // <div class='tableSubHeader__MainHeaderContent-...'>
                    // sitting BEFORE a group of table-sections, each
                    // of which carries exactly one event.  Walk the
                    // document in order and attach the last-seen
                    // header to every following section.
                    const nodeList = document.querySelectorAll(
                        "[class*='tableSubHeader__MainHeaderContent'], " +
                        "[data-testid='table-section']"
                    );
                    let currentHeader = '';
                    for (const n of nodeList) {
                        const cls = (n.className || '').toString();
                        if (cls.indexOf('tableSubHeader__MainHeaderContent') >= 0) {
                            currentHeader = (n.innerText || n.textContent || '').trim();
                            continue;
                        }
                        // table-section — may carry one wrapper + odds
                        const wrapper = n.querySelector(
                            "[data-testid='event-info-wrapper']"
                        );
                        if (!wrapper) continue;
                        const text = ' ' + norm(wrapper.innerText ||
                                                 wrapper.textContent) + ' ';
                        const odds = Array.from(n.querySelectorAll(
                            "[data-testid='outcome']"
                        )).map(b => {
                            const pv = b.querySelector(
                                "[data-testid='outcome-price-value']");
                            return ((pv || b).innerText ||
                                    (pv || b).textContent || '').trim();
                        }).filter(Boolean);
                        sections.push({ header: currentHeader,
                                        items: [{ text, odds }] });
                    }

                    // Emit one record per SportsEvent, attaching the
                    // first section header that mentions both teams.
                    const out = [];
                    for (const ev of events) {
                        const [home, away] = teamsFromEvent(ev);
                        if (!home || !away) continue;
                        const nh = ' ' + norm(home) + ' ';
                        const na = ' ' + norm(away) + ' ';
                        // Primary: ldjson location.name carries the
                        // league name directly (e.g. "Copa Del Rey",
                        // "Nations League").  This survives even
                        // when the section header is collapsed.
                        let league = '';
                        let country = '';
                        const locName = (ev.location && ev.location.name) || '';
                        if (locName) league = String(locName).trim();
                        let odds = [];
                        for (const s of sections) {
                            const hit = s.items.find(it =>
                                it.text.includes(nh) && it.text.includes(na));
                            if (hit) {
                                // Section header is usually "Country, League".
                                const h = s.header || '';
                                const parts = h.split(/,\s*/);
                                if (parts.length >= 2) {
                                    country = parts[0].trim();
                                    if (!league) league = parts.slice(1).join(', ').trim();
                                } else if (!league) {
                                    league = h.trim();
                                }
                                odds = hit.odds.slice(0, 3);
                                break;
                            }
                        }
                        out.push({
                            id_raw: ev.identifier || ev['@id'] || '',
                            home, away,
                            start: ev.startDate || '',
                            league, country, odds,
                        });
                    }
                    return { events: out, ldjson_count: events.length,
                             section_count: sections.length };
                }"""
            )
            dom_events = (dom or {}).get("events") or []
            stats["dom_fallback"] = {
                "events": len(dom_events),
                "ldjson_count": (dom or {}).get("ldjson_count", 0),
                "section_count": (dom or {}).get("section_count", 0),
                "pending": True,  # processed after legacy stitch below
            }
        except Exception as e:
            stats["error"] = (stats.get("error") or "") + f"; dom_fallback: {e}"
    except Exception as e:
        stats["error"] = f"capture crashed: {e}"
    finally:
        # 2026-02 capture-completeness — drain every outstanding
        # response-processing coroutine BEFORE closing the page so
        # late-arriving getUpcoming / getEvents payloads can't be
        # silently dropped when the page is torn down.
        try:
            stats["response_drain"] = await _drain_response_tasks(
                response_tasks,
            )
        except Exception as e:  # pragma: no cover
            stats["response_drain"] = {"error": str(e)}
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
        row = _match_whitelist(country, league, whitelist,
                               pending_additions=pending_additions)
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
        # DOM fallback odds, if provided by the ldjson fallback block above.
        if (h_dec is None and d_dec is None and a_dec is None):
            dom_odds = detail.get("_dom_odds_decimal")
            if isinstance(dom_odds, tuple) and len(dom_odds) == 3:
                h_dec, d_dec, a_dec = dom_odds

        kickoff = summary.get("StartTime") or detail.get("Date")

        # 2026-02 — reject past / invalid / out-of-window events BEFORE
        # they land in ``events_by_league``.  The window is the same
        # ``[_window_start, _window_end)`` range the stats envelope
        # advertises, so what we report captured is what the consumer
        # is allowed to see.  Half-open interval: lower bound
        # inclusive, upper bound exclusive.
        #
        # 2026-02 (timezone-offset fix) — the previous parser stripped
        # any offset via ``.replace("Z", "").split("+")[0]`` and then
        # force-stamped UTC with ``.replace(tzinfo=timezone.utc)``.
        # Two failure modes:
        #   (a) ``+03:00`` kickoffs were read as if they were UTC —
        #       a fixture 23 h ahead with ``+03:00`` (20 h UTC-ahead,
        #       in window) was incorrectly treated as 23 h UTC-ahead
        #       — accidentally still in-window here, but the arithmetic
        #       drifted silently.
        #   (b) ``-03:00`` kickoffs were parsed with their offset
        #       intact (``split("+")`` doesn't touch minus-signed
        #       offsets) and were then *overwritten* to UTC by
        #       ``.replace(tzinfo=...)``, destroying the offset.  A
        #       fixture 25 h ahead with ``-03:00`` (28 h UTC-ahead,
        #       out of a 24 h window) was incorrectly accepted.
        # The fix: parse the ISO string preserving its offset, and
        # ``astimezone(timezone.utc)`` so the window comparison is
        # done in a consistent zone.  Naive strings are interpreted
        # as UTC (upstream has always emitted UTC when the offset
        # was absent).
        try:
            if not isinstance(kickoff, str) or len(kickoff) < 16:
                stats.setdefault("filtered_out_window_count", 0)
                stats["filtered_out_window_count"] += 1
                continue
            _s = kickoff.replace("Z", "+00:00") if "Z" in kickoff else kickoff
            _ko = datetime.fromisoformat(_s)
            if _ko.tzinfo is None:
                _ko = _ko.replace(tzinfo=timezone.utc)
            else:
                _ko = _ko.astimezone(timezone.utc)
        except Exception:
            stats.setdefault("filtered_out_window_count", 0)
            stats["filtered_out_window_count"] += 1
            continue
        if _ko < _window_start or _ko >= _window_end:
            stats.setdefault("filtered_out_window_count", 0)
            stats["filtered_out_window_count"] += 1
            continue

        card = _build_card(
            home.strip(), away.strip(), h_dec, d_dec, a_dec,
            kickoff, eid,
            country=row.get("country"),
            league=row.get("betway_name") or league,
            country_slug=row.get("country_slug") or (row.get("meta") or {}).get("country_slug"),
            league_slug=row.get("league_slug") or (row.get("meta") or {}).get("league_slug"),
            source="calendar_feed",
        )

        # 2026-11-13 (Task 2) — key fixture groups by the SCOPED
        # identity ``(country_key, league_key)`` so Italy / Serie A
        # and Brazil / Serie A (and England vs Nigeria vs Ukraine
        # "Premier League") can never collide into one bucket.  The
        # previous ``bw_name.lower()`` key silently merged them.
        # Keep ``bw_name`` as a cosmetic field on the card only.
        bw_name = (row.get("betway_name") or league or "").strip().lower()
        if not bw_name:
            continue
        # Scoped key.  International competitions (``is_international``
        # whitelist rows) collapse to ``("", league_key)`` so a
        # confederation competition with no sovereign country isn't
        # mis-stamped with another country's bucket.
        row_ck = ""
        if not row.get("is_international"):
            row_ck = _country_norm_key(row.get("country"))
        scoped_key = (row_ck, _norm_key(row.get("betway_name") or league or ""))
        stats["events_by_league"].setdefault(scoped_key, []).append(card)
        stats["whitelisted_event_count"] += 1
        # 2026-02 (coverage fix) — per-fixture bookkeeping into the
        # scoped coverage record.  A single in-window fixture no
        # longer marks the whole league as covered: we only ever
        # increment ``in_window_count`` here and leave ``complete``
        # as False.  Completeness must be proven explicitly later
        # (upstream per-league total + completion diagnostics) via
        # :func:`is_coverage_proven`.
        cov_rec = stats["coverage"].setdefault(scoped_key, {
            "country_key": row_ck,
            "league_key": scoped_key[1],
            "country_slug": row.get("country_slug")
                or (row.get("meta") or {}).get("country_slug") or "",
            "league_slug": row.get("league_slug")
                or (row.get("meta") or {}).get("league_slug") or "",
            "window_start_utc": stats["window_start_utc"],
            "window_end_utc": stats["window_end_utc"],
            "in_window_count": 0,
            "out_of_window_count": 0,
            "expected_count": None,
            "complete": False,
            "source": "calendar_feed",
        })
        # Event is guaranteed in-window by the pre-filter above.
        cov_rec["in_window_count"] += 1

    stats["league_count"] = len(stats["events_by_league"])
    # 2026-02 — DOM supplement: ldjson events harvested from the
    # rendered /calendar page.  Keyed by:
    #   * ``betway_event_id`` when the ldjson ``identifier`` / ``@id``
    #     carries an authoritative numeric Betway ID that parses
    #     cleanly.  Repeated observations of the same ID merge with
    #     any legacy-stitched card for that ID; new IDs are added.
    #   * ``fallback_identity`` tuple (country_key, league_key,
    #     home_key, away_key, kickoff_utc_iso) when no authoritative
    #     ID is available.  Repeated observations of the same
    #     identity merge; distinct identities (including same-day /
    #     different-kickoff pairs) stay separate.  Rows where the
    #     fallback tuple cannot be built (missing teams, missing /
    #     unparseable kickoff) are preserved as-is (no dedup) so
    #     unresolved ambiguity is never silently collapsed.
    dom_stats: Dict[str, Any] = {
        "dom_raw_count": len(dom_events),
        "dom_added_count": 0,
        "dom_dedup_id_count": 0,
        "dom_dedup_fallback_count": 0,
        "dom_filtered_count": 0,
        "dom_whitelist_rejected": 0,
    }
    if dom_events:
        # Build the cross-path dedupe indices from whatever legacy
        # already emitted into ``events_by_league``.
        seen_ids_so_far: Set[int] = set()
        seen_fallbacks_so_far: Set[Tuple[str, str, str, str, str]] = set()
        for cards in stats["events_by_league"].values():
            for c in cards:
                _eid = c.get("betway_event_id")
                if isinstance(_eid, int):
                    seen_ids_so_far.add(_eid)
                _fb = c.get("fallback_identity")
                if _fb is not None:
                    try:
                        seen_fallbacks_so_far.add(tuple(_fb))
                    except Exception:
                        pass

        def _am_to_dec(s: Any) -> Optional[float]:
            try:
                s = (s or "").strip().replace("−", "-")
                if not s:
                    return None
                if s.startswith("+"):
                    return 1 + int(s[1:]) / 100.0
                if s.startswith("-"):
                    n = int(s[1:])
                    return 1 + 100.0 / n if n else None
                return float(s)
            except Exception:
                return None

        for r in dom_events:
            home = (r.get("home") or "").strip()
            away = (r.get("away") or "").strip()
            start = r.get("start") or ""
            if not (home and away):
                dom_stats["dom_filtered_count"] += 1
                continue
            # Window check — same half-open [start, end) semantics
            # as the legacy stitch.
            try:
                _s = start.replace("Z", "+00:00") if "Z" in start else start
                ko_dt = datetime.fromisoformat(_s)
                if ko_dt.tzinfo is None:
                    ko_dt = ko_dt.replace(tzinfo=timezone.utc)
                else:
                    ko_dt = ko_dt.astimezone(timezone.utc)
            except Exception:
                dom_stats["dom_filtered_count"] += 1
                continue
            if ko_dt < _window_start or ko_dt >= _window_end:
                dom_stats["dom_filtered_count"] += 1
                continue

            eid = _parse_authoritative_event_id(r.get("id_raw"))

            row = _match_whitelist(
                r.get("country"), r.get("league"),
                whitelist, pending_additions=pending_additions,
            )
            if row is None:
                dom_stats["dom_whitelist_rejected"] += 1
                continue

            kickoff_iso = ko_dt.isoformat()
            fb: Optional[Tuple[str, str, str, str, str]] = None

            # Dedup: authoritative ID wins when we have one.
            if eid is not None and eid in seen_ids_so_far:
                dom_stats["dom_dedup_id_count"] += 1
                continue

            if eid is None:
                fb = _fallback_identity(
                    row.get("country"),
                    row.get("betway_name") or r.get("league"),
                    home, away, kickoff_iso,
                )
                if fb is not None and fb in seen_fallbacks_so_far:
                    dom_stats["dom_dedup_fallback_count"] += 1
                    continue

            odds = r.get("odds") or []
            h_dec = _am_to_dec(odds[0]) if len(odds) > 0 else None
            d_dec = _am_to_dec(odds[1]) if len(odds) > 1 else None
            a_dec = _am_to_dec(odds[2]) if len(odds) > 2 else None

            card = _build_card(
                home, away, h_dec, d_dec, a_dec,
                kickoff_iso, eid,
                country=row.get("country"),
                league=row.get("betway_name") or r.get("league"),
                country_slug=row.get("country_slug")
                    or (row.get("meta") or {}).get("country_slug"),
                league_slug=row.get("league_slug")
                    or (row.get("meta") or {}).get("league_slug"),
                source="calendar_feed_dom",
                fallback_identity=fb,
            )

            if row.get("is_international"):
                scoped_key = (
                    "", _norm_key(row.get("betway_name") or r.get("league") or ""),
                )
            else:
                scoped_key = (
                    _country_norm_key(row.get("country")),
                    _norm_key(row.get("betway_name") or r.get("league") or ""),
                )
            stats["events_by_league"].setdefault(scoped_key, []).append(card)
            stats["whitelisted_event_count"] += 1
            dom_stats["dom_added_count"] += 1
            if eid is not None:
                seen_ids_so_far.add(eid)
            if fb is not None:
                seen_fallbacks_so_far.add(fb)

            cov_rec = stats["coverage"].setdefault(scoped_key, {
                "country_key": scoped_key[0],
                "league_key": scoped_key[1],
                "country_slug": row.get("country_slug")
                    or (row.get("meta") or {}).get("country_slug") or "",
                "league_slug": row.get("league_slug")
                    or (row.get("meta") or {}).get("league_slug") or "",
                "window_start_utc": stats["window_start_utc"],
                "window_end_utc": stats["window_end_utc"],
                "in_window_count": 0,
                "out_of_window_count": 0,
                "expected_count": None,
                "complete": False,
                "source": "calendar_feed_dom",
            })
            cov_rec["in_window_count"] += 1

        if stats.get("dom_fallback") is not None:
            stats["dom_fallback"].update(dom_stats)
            stats["dom_fallback"]["pending"] = False
        else:
            stats["dom_fallback"] = dict(dom_stats, pending=False)
        if dom_stats["dom_added_count"]:
            stats["endpoints_seen"].append("dom_fallback")
        stats["league_count"] = len(stats["events_by_league"])

    # 2026-11-13 (Task 1) — fold v2 groupName-schema events into the
    # SAME ``events_by_league`` mapping, keyed by the SCOPED
    # ``(country_key, league_key)`` identity produced by the shared
    # adapter.  Cross-path dedupe is by authoritative Betway event
    # ID: if the legacy getUpcoming/getEvents stitch already emitted
    # a card for the same event, we skip the v2 copy.
    v2_stats = {"v2_raw_count": len(raw_v2_events),
                "v2_added_count": 0, "v2_dedup_count": 0,
                "v2_filtered_count": 0, "v2_whitelist_rejected": 0}
    if raw_v2_events:
        # Build a quick lookup of event IDs already captured by the
        # legacy stitch so we can dedupe across paths.
        seen_ids_legacy: Set[int] = set()
        for cards in stats["events_by_league"].values():
            for c in cards:
                eid = c.get("betway_event_id")
                if isinstance(eid, int):
                    seen_ids_legacy.add(eid)
        # 2026-02 — pass the ACTUAL requested window (same bounds
        # advertised on ``stats``) so the adapter rejects past,
        # invalid and out-of-window raw v2 events for us.  The
        # previous ``date_window_start_utc=None`` left the lower
        # bound open, so stale/in-play events from before
        # ``_window_start`` still surfaced in ``events_by_league``.
        adapted = adapt_group_name_events(
            raw_v2_events,
            date_window_start_utc=_window_start,
            date_window_end_utc=_window_end,
        )
        for ev in adapted:
            eid = ev["betway_event_id"]
            if eid in seen_ids_legacy:
                v2_stats["v2_dedup_count"] += 1
                continue
            # Match the whitelist using the adapter's display strings
            # so auto-grow and alias resolution behave identically to
            # the legacy path.
            row = _match_whitelist(
                ev.get("country_display"), ev.get("league_display"),
                whitelist, pending_additions=pending_additions,
            )
            if row is None:
                v2_stats["v2_whitelist_rejected"] += 1
                continue
            # Teams + odds: prefer legacy getEvents detail when we
            # have it for this ID; otherwise fall back to the raw v2
            # event's eventName/homeTeamName fields.
            detail = events_detail.get(eid) or {}
            home = (detail.get("HomeTeamName") or "").strip()
            away = (detail.get("AwayTeamName") or "").strip()
            raw_lookup: Dict[str, Any] = {}
            if not (home and away):
                for r in raw_v2_events:
                    try:
                        if int(r.get("id")) == eid:
                            raw_lookup = r
                            break
                    except Exception:
                        continue
                h2, a2 = _teams_from_raw_v2(raw_lookup)
                home = home or h2
                away = away or a2
            if not (home and away):
                v2_stats["v2_filtered_count"] += 1
                continue
            # 1X2 odds from legacy markets if captured for this eid.
            h_dec = d_dec = a_dec = None
            for m in markets_by_event.get(eid, []):
                if (m.get("Title") or "").lower() in (
                    "win/draw/win", "win-draw-win",
                ):
                    groups = m.get("OutcomeGroups") or {}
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
            kickoff_iso = ev.get("starts_at_raw") or (
                ev["kickoff_utc"].isoformat()
                if ev.get("kickoff_utc") else None
            )
            card = _build_card(
                home, away, h_dec, d_dec, a_dec,
                kickoff_iso, eid,
                country=row.get("country"),
                league=row.get("betway_name") or ev.get("league_display"),
                country_slug=(
                    row.get("country_slug")
                    or (row.get("meta") or {}).get("country_slug")
                    or ev.get("country_slug")
                ),
                league_slug=(
                    row.get("league_slug")
                    or (row.get("meta") or {}).get("league_slug")
                    or ev.get("league_slug")
                ),
                source="calendar_v2",
            )
            # Scoped key straight from the shared identity module via
            # the adapter.  International competitions collapse the
            # country half to "" to avoid confederation-vs-country
            # bucket collisions.
            if ev.get("is_international") or row.get("is_international"):
                scoped_key = ("", ev.get("league_key") or _norm_key(
                    row.get("betway_name") or ev.get("league_display") or ""))
            else:
                scoped_key = (
                    ev.get("country_key") or _country_norm_key(row.get("country")),
                    ev.get("league_key") or _norm_key(
                        row.get("betway_name") or ev.get("league_display") or ""),
                )
            stats["events_by_league"].setdefault(scoped_key, []).append(card)
            seen_ids_legacy.add(eid)
            stats["whitelisted_event_count"] += 1
            v2_stats["v2_added_count"] += 1
            # 2026-02 (coverage fix) — same per-fixture bookkeeping
            # as the legacy fold.  No "one fixture = league covered"
            # shortcut: we only ever bump counts here.
            cov_rec = stats["coverage"].setdefault(scoped_key, {
                "country_key": scoped_key[0],
                "league_key": scoped_key[1],
                "country_slug": (
                    row.get("country_slug")
                    or (row.get("meta") or {}).get("country_slug")
                    or ev.get("country_slug") or ""
                ),
                "league_slug": (
                    row.get("league_slug")
                    or (row.get("meta") or {}).get("league_slug")
                    or ev.get("league_slug") or ""
                ),
                "window_start_utc": stats["window_start_utc"],
                "window_end_utc": stats["window_end_utc"],
                "in_window_count": 0,
                "out_of_window_count": 0,
                "expected_count": None,
                "complete": False,
                "source": "calendar_v2",
            })
            try:
                ko_dt = ev.get("kickoff_utc")
                if ko_dt is not None:
                    ko_ts = ko_dt.timestamp()
                    if _window_start.timestamp() <= ko_ts <= _window_end.timestamp():
                        cov_rec["in_window_count"] += 1
                    else:
                        cov_rec["out_of_window_count"] += 1
            except Exception:
                pass
    stats.update(v2_stats)
    # Recompute post-v2 counts so stats reflect the merged mapping.
    stats["league_count"] = len(stats["events_by_league"])
    # 2026-11-13 (Task 2) — ``events_by_league`` is now keyed by the
    # ``(country_key, league_key)`` tuple, so the country count is
    # just the distinct non-empty country keys in that mapping.
    # Intl buckets (country_key='') don't contribute to the country
    # count — they belong to a confederation surface, not a country.
    stats["country_count"] = len({
        ck for (ck, _) in stats["events_by_league"].keys() if ck
    })
    if pending_additions and db is not None:
        try:
            from betway_supported_leagues import add_league as _add_league
            for (_, _), synth_row in pending_additions.items():
                # Ticket 303120 — route the write to the Motor loop
                # when running in the refresh thread; fall back to a
                # direct await when caller didn't provide db_call
                # (unit tests, standalone probes).
                coro = _add_league(
                    db,
                    betway_name=synth_row["betway_name"],
                    country=synth_row.get("country"),
                    is_international=bool(synth_row.get("is_international")),
                    app_aliases=synth_row.get("app_aliases"),
                )
                if db_call is not None:
                    await db_call(coro)
                else:
                    await coro
                stats["auto_grown_leagues"].append(
                    (synth_row.get("country"), synth_row["betway_name"])
                )
            if stats["auto_grown_leagues"]:
                logger.info(
                    f"[calendar-feed] auto-grew whitelist with "
                    f"{len(stats['auto_grown_leagues'])} new league(s): "
                    f"{stats['auto_grown_leagues']}"
                )
        except Exception as e:
            logger.warning(f"[calendar-feed] auto-grow persist failed: {e}")
    # 2026-02 (coverage fix) — publish the proven-covered set.  A
    # (country_key, league_key) scope is proven ONLY when
    # :func:`is_coverage_proven` accepts its record.  Without an
    # upstream per-league ``expected_count`` this stays empty, which
    # is the correct default: supplementation is permitted unless
    # completeness is proven.
    proven: Set[Tuple[str, str]] = set()
    for scope_key, rec in stats["coverage"].items():
        if is_coverage_proven(rec):
            proven.add(scope_key)
    stats["proven_covered_pairs"] = proven
    stats["covered_pairs"] = set(proven)   # legacy consumers
    stats["took_s"] = time.monotonic() - t0
    return stats


# ---------------------------------------------------------------------------
# Source B — /all tab (getCategoryDetails)
# ---------------------------------------------------------------------------
async def capture_all_tab_feed(
    context: BrowserContext,
    whitelist: Dict[str, Any],
    db=None,
    db_call=None,
) -> Dict[str, Any]:
    """Visit the soccer /all page, parse getCategoryDetails, return the
    whitelisted (country, league) pairs with ``FixturesCount > 0``.

    2026-11-12 (ticket 298874) — some proxy exit points get served an
    SSR page variant that never fires the ``getCategoryDetails`` XHR.
    When that happens, fall back to parsing the accordion/category
    headers directly out of the rendered DOM so Source B still
    contributes instead of going 0/0.

    ``db``: when given, any league seen here that isn't on the
    whitelist yet (and isn't esports) is auto-added to
    ``betway_supported_leagues`` once per call.
    """
    pending_additions: Dict[Tuple[str, str], Dict[str, Any]] = {}
    stats: Dict[str, Any] = {
        "seen_pairs": set(),                  # (country_norm, bw_name_lower)
        "seen_bw_names": set(),               # just the betway_name_lower
        "seen_league_count": 0,
        "filtered_out_league_count": 0,       # groups with Fx>0 not whitelisted
        "total_leagues_in_feed": 0,
        "took_s": 0.0,
        "error": None,
        "fixture_counts_by_league": {},       # (country, bw_name_lower) -> fx
        "auto_grown_leagues": [],
        "confirmed_aliases": {},              # canonical_bw_name -> {raw_variants}
        "dom_fallback": None,
    }
    t0 = time.monotonic()
    details: Optional[Dict[str, Any]] = None
    dom_groups: List[Dict[str, Any]] = []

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

        # 2026-11-12 (ticket 298874) — SSR fallback: no XHR fired on
        # this proxy exit, so harvest (country, league, fixture-count)
        # straight out of the rendered /all page.  Betway's /all page
        # uses collapsible country accordions — each header is
        # <span data-testid='table-header-title'>Country</span>; clicking
        # it expands a block of <a href='/grp/soccer/<country>/<league>'>
        # links.  We click every header then collect all grp links.
        if not details:
            try:
                dom = await page.evaluate(r"""
                    async () => {
                        const sleep = ms => new Promise(r => setTimeout(r, ms));
                        const headers = Array.from(document.querySelectorAll(
                            "span[data-testid='table-header-title']"
                        ));
                        // Click each country header to expand it.
                        for (const h of headers) {
                            try {
                                const txt = (h.innerText || '').trim();
                                if (!txt || txt.length > 40) continue;
                                // Walk up to a clickable parent if needed.
                                let clickable = h;
                                for (let i = 0; i < 4; i++) {
                                    if (clickable.onclick || clickable.getAttribute('role') === 'button') break;
                                    if (!clickable.parentElement) break;
                                    clickable = clickable.parentElement;
                                }
                                clickable.click();
                            } catch (e) {}
                        }
                        await sleep(800);
                        // Collect every /grp/soccer/<country>/<league>
                        const out = [];
                        const anchors = document.querySelectorAll(
                            "a[href*='/grp/soccer/']"
                        );
                        for (const a of anchors) {
                            const href = a.getAttribute('href') || '';
                            const parts = href.split('/grp/soccer/')[1];
                            if (!parts) continue;
                            const seg = parts.split('/');
                            if (seg.length < 2) continue;
                            const text = (a.innerText || a.textContent || '').trim();
                            const league = text.replace(/\s+Betting\s*$/i, '')
                                               .replace(/\s*\(\d+\)\s*$/, '')
                                               .trim();
                            // Country slug: "england", "uefa-club-competitions"
                            // Humanise it: slugs with dashes use title case,
                            // matching the whitelist's canonical names.
                            const countrySlug = seg[0].replace(/-/g, ' ');
                            const country = countrySlug.split(' ')
                                .map(w => w ? (w[0].toUpperCase() + w.slice(1)) : '')
                                .join(' ');
                            // No visible FixturesCount in SSR -> assume 1
                            // (presence in /all implies Betway lists it).
                            out.push({ country, league, fixturesCount: 1 });
                        }
                        // Deduplicate by (country, league)
                        const seen = new Set();
                        return out.filter(x => {
                            const k = x.country + '|' + x.league;
                            if (seen.has(k)) return false;
                            seen.add(k);
                            return true;
                        });
                    }
                """)
                dom_groups = dom or []
                stats["dom_fallback"] = {"rows": len(dom_groups)}
            except Exception as e:
                stats["dom_fallback"] = {"rows": 0, "error": str(e)}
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

    if (not details or not isinstance(details, dict)) and not dom_groups:
        if stats["error"] is None:
            stats["error"] = "no getCategoryDetails payload captured"
        stats["took_s"] = time.monotonic() - t0
        return stats

    if details and isinstance(details, dict):
        for sub in (details.get("SubCategories") or []):
            country = sub.get("SubCategoryName") or ""
            for group in (sub.get("Groups") or []):
                fx = int(group.get("FixturesCount") or 0)
                if fx <= 0:
                    continue
                stats["total_leagues_in_feed"] += 1
                league = group.get("GroupName") or ""
                row = _match_whitelist(country, league, whitelist,
                                       pending_additions=pending_additions)
                if row is None:
                    stats["filtered_out_league_count"] += 1
                    continue
                bw = (row.get("betway_name") or league).strip().lower()
                ck = _norm_key(row.get("country"))
                stats["seen_pairs"].add((ck, bw))
                stats["seen_bw_names"].add(bw)
                stats["fixture_counts_by_league"][(ck, bw)] = fx
    else:
        # SSR/DOM fallback path — same whitelist/auto-grow treatment.
        # Ticket 303120 — normalise the raw league name BEFORE the
        # whitelist lookup.  Betway renders anchor text like
        # "Premier League Betting (12)" / "Premier League  Betting"
        # (double spaces) / "premier-league" from slugified hrefs —
        # none of which match the whitelist's "Premier League" key.
        # Also normalise the country slug ("saudi-arabia" ->
        # "Saudi Arabia") so by_country[(country_key, league_key)]
        # resolves.
        import re as _re_norm
        _BETTING_RE = _re_norm.compile(r"\s+betting\s*(?:\(\d+\))?\s*$", _re_norm.IGNORECASE)
        _COUNT_RE = _re_norm.compile(r"\s*\(\d+\)\s*$")
        _WS_RE_LOC = _re_norm.compile(r"\s+")

        def _clean_league(raw: str) -> str:
            s = raw or ""
            s = _BETTING_RE.sub("", s)
            s = _COUNT_RE.sub("", s)
            s = s.replace("-", " ").replace("_", " ")
            s = _WS_RE_LOC.sub(" ", s).strip()
            return s

        def _clean_country(raw: str) -> str:
            s = (raw or "").replace("-", " ").replace("_", " ")
            s = _WS_RE_LOC.sub(" ", s).strip()
            # Title-case country slugs so they match the whitelist's
            # human-readable country column.
            return " ".join(w.capitalize() for w in s.split(" ") if w)

        for g in dom_groups:
            fx = int(g.get("fixturesCount") or 0)
            if fx <= 0:
                continue
            stats["total_leagues_in_feed"] += 1
            country = _clean_country(g.get("country") or "")
            league = _clean_league(g.get("league") or "")
            if not league:
                stats["filtered_out_league_count"] += 1
                continue
            row = _match_whitelist(country, league, whitelist,
                                   pending_additions=pending_additions)
            if row is None:
                stats["filtered_out_league_count"] += 1
                continue
            bw = (row.get("betway_name") or league).strip().lower()
            ck = _norm_key(row.get("country"))
            stats["seen_pairs"].add((ck, bw))
            stats["seen_bw_names"].add(bw)
            # Track the human-readable alias that confirmed the row so
            # the last-seen writer can stamp both betway_name AND this
            # alias — the next whitelist consumer then resolves either
            # the Betway spelling or the one API-Sports uses.
            alias_variants = stats.setdefault("confirmed_aliases", {})
            canon = row.get("betway_name") or league
            variants = alias_variants.setdefault(canon, set())
            if league and league != canon:
                variants.add(league)
            if g.get("league") and g["league"] != canon:
                variants.add(g["league"].strip())
            stats["fixture_counts_by_league"][(ck, bw)] = fx

    stats["seen_league_count"] = len(stats["seen_pairs"])
    if pending_additions and db is not None:
        try:
            from betway_supported_leagues import add_league as _add_league
            for (_, _), synth_row in pending_additions.items():
                # Ticket 303120 — route the write to the Motor loop
                # when running in the refresh thread.
                coro = _add_league(
                    db,
                    betway_name=synth_row["betway_name"],
                    country=synth_row.get("country"),
                    is_international=bool(synth_row.get("is_international")),
                    app_aliases=synth_row.get("app_aliases"),
                )
                if db_call is not None:
                    await db_call(coro)
                else:
                    await coro
                stats["auto_grown_leagues"].append(
                    (synth_row.get("country"), synth_row["betway_name"])
                )
            if stats["auto_grown_leagues"]:
                logger.info(
                    f"[all-tab-feed] auto-grew whitelist with "
                    f"{len(stats['auto_grown_leagues'])} new league(s): "
                    f"{stats['auto_grown_leagues']}"
                )
        except Exception as e:
            logger.warning(f"[all-tab-feed] auto-grow persist failed: {e}")

    # Ticket 303120 — persist confirmed aliases onto whitelisted rows
    # we DID match (not just newly auto-grown ones) so future lookups
    # resolve either the Betway spelling, the API-Sports spelling, or
    # the slugified anchor-text variant.  Writes go through db_call so
    # they land on Motor's loop.
    if db is not None and stats.get("confirmed_aliases"):
        try:
            from betway_supported_leagues import add_league as _add_league_a
            from betway_supported_leagues import _load_whitelist as _wl_a
            # Build a quick index of (country, betway_name) -> row from
            # the whitelist handed to us (avoids an extra read).
            idx: Dict[Tuple[str, str], Dict[str, Any]] = {}
            for (ck, _), row in (whitelist.get("by_country") or {}).items():
                key = (ck, (row.get("betway_name") or "").strip().lower())
                idx.setdefault(key, row)
            for _, row in (whitelist.get("intl") or {}).items():
                key = ("", (row.get("betway_name") or "").strip().lower())
                idx.setdefault(key, row)
            persisted_aliases = 0
            for canon, variants in stats["confirmed_aliases"].items():
                if not variants:
                    continue
                canon_lower = (canon or "").strip().lower()
                target_row = None
                for key, r in idx.items():
                    if key[1] == canon_lower:
                        target_row = r
                        break
                if target_row is None:
                    continue
                existing_aliases = set(target_row.get("app_aliases") or [])
                new_aliases = sorted(
                    {v for v in variants if v and v not in existing_aliases}
                )
                if not new_aliases:
                    continue
                coro = _add_league_a(
                    db,
                    betway_name=target_row.get("betway_name") or canon,
                    country=target_row.get("country"),
                    is_international=bool(target_row.get("is_international")),
                    app_aliases=sorted(existing_aliases | set(new_aliases)),
                )
                if db_call is not None:
                    await db_call(coro)
                else:
                    await coro
                persisted_aliases += len(new_aliases)
                stats.setdefault("alias_updates", []).append({
                    "betway_name": target_row.get("betway_name"),
                    "country": target_row.get("country"),
                    "new_aliases": new_aliases,
                })
            if persisted_aliases:
                logger.info(
                    f"[all-tab-feed] recorded {persisted_aliases} new "
                    f"alias(es) across "
                    f"{len(stats.get('alias_updates') or [])} existing league(s)"
                )
        except Exception as _alias_err:
            logger.warning(
                f"[all-tab-feed] alias persist failed: {_alias_err}"
            )

    stats["took_s"] = time.monotonic() - t0
    return stats
