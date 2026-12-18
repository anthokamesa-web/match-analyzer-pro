"""Betway CA match-availability cache.

Runs in the background every ~5 minutes: opens a single Playwright
browser, walks through every whitelisted league hub
(`/grp/soccer/{country}/{league}`), scrapes the fixture cards, and
stores a per-league list of available fixtures keyed by league.

`is_match_available(home, away, league)` then answers the simple
question "will the bet placement bot find this fixture on Betway?"
WITHOUT spinning up a fresh browser per check — answers in O(µs) from
the in-memory cache.

Surfaced via `GET /api/betway/availability` so the frontend can paint
a ✓ / — badge next to every prediction.  Stale cache (>15 min) returns
`{stale: true}` so the UI can fall back gracefully.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Any, Tuple

from betway_automation import (
    _launch,
    _scrub_overlays,
    _normalize_team,
    _score_card_for_match,
    _LEAGUE_URL_MAP,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Module-level coverage decision — the production function used by
# ``_run_pass`` to decide whether a per-league scrape can be skipped
# because the Calendar capture has already proven complete coverage.
#
# Hard rules (see betway_calendar_feed.is_coverage_proven for details):
#   * Country MUST be parseable out of the Betway URL path; otherwise
#     return False (unproven).  No name-only fallback.
#   * League scope MUST match the coverage record on BOTH axes.
#   * Record MUST carry a positive ``expected_count``, enough
#     in-window captures, and ``complete=True``.
# ---------------------------------------------------------------------------
import re as _re_path_mod

_COVERAGE_PATH_RE = _re_path_mod.compile(
    r"/sports/grp/soccer/([^/]+)/([^/?#]+)", _re_path_mod.IGNORECASE,
)


def _scope_keys_from_path(path: str) -> Tuple[str, str]:
    """Parse ``/sports/grp/soccer/<country>/<league>`` from a Betway
    path and return the SCOPED ``(country_key, league_key)`` via the
    shared identity module.  Returns ``("", "")`` when the path is
    unparseable (which forces coverage to be unproven).
    """
    m = _COVERAGE_PATH_RE.search(path or "")
    if not m:
        return ("", "")
    country_slug = m.group(1).replace("-", " ")
    league_slug = m.group(2).replace("-", " ")
    try:
        from betway_league_identity import (
            country_match_key as _ck_norm,
            league_match_key as _lk_norm,
        )
        ck = _ck_norm(country_slug) or ""
        lk = _lk_norm(league_slug) or ""
    except Exception:
        _strip = lambda s: _re_path_mod.sub(r"[^a-z0-9]+", "", s.lower())
        ck = _strip(country_slug)
        lk = _strip(league_slug)
    return (ck, lk)


def is_calendar_covered(
    path: str, primary: str, cal_coverage: Dict[Tuple[str, str], Dict[str, Any]],
) -> bool:
    """Production coverage decision used by the availability scraper
    to decide whether to SKIP a per-league page scrape.

    Returns True ONLY when all of the following hold:
      * The path exposes a parseable country slug (``_scope_keys_from_path``
        returns a non-empty country_key).
      * ``cal_coverage`` carries a record for the scoped
        ``(country_key, league_key)``.
      * ``betway_calendar_feed.is_coverage_proven`` accepts the record
        with the path's country_key and the primary-derived league_key
        passed in.

    Any unknown country, unparseable path, missing record, missing
    ``expected_count``, insufficient ``in_window_count`` or
    ``complete=False`` yields False — the scraper then supplements
    the league.
    """
    if not isinstance(cal_coverage, dict) or not cal_coverage:
        return False
    path_ck, path_lk_from_url = _scope_keys_from_path(path)
    if not path_ck:
        return False
    try:
        from betway_league_identity import league_match_key as _lk_norm
        primary_lk = _lk_norm(primary or "") or ""
    except Exception:
        primary_lk = _re_path_mod.sub(
            r"[^a-z0-9]+", "", (primary or "").lower(),
        )
    if not primary_lk:
        primary_lk = path_lk_from_url
    if not primary_lk:
        return False
    try:
        from betway_calendar_feed import is_coverage_proven as _is_cov_proven
    except Exception:
        return False
    rec = cal_coverage.get((path_ck, primary_lk))
    if rec is None and path_lk_from_url and path_lk_from_url != primary_lk:
        rec = cal_coverage.get((path_ck, path_lk_from_url))
    return bool(_is_cov_proven(
        rec,
        path_country_key=path_ck,
        path_league_key=primary_lk,
    ))


class BrowserDiedError(RuntimeError):
    """Raised by a worker when its ``context.new_page()`` or the warm-up
    probe fails with "Target page, context or browser has been closed".
    The refresh pass catches it, cancels every pending worker and either
    retries once with a fresh browser (first failure in a pass) or bails
    with ``last_error="browser died"`` (second failure).
    """


def _is_browser_closed_error(exc: BaseException) -> bool:
    """True if the exception came from a dead Playwright
    page/context/browser."""
    msg = (str(exc) or "").lower()
    return (
        "has been closed" in msg
        or "target page, context or browser has been closed" in msg
        or "browser has been closed" in msg
        or "connection closed" in msg
    )


# Cache layout:
#   _CACHE["leagues"][normalised_league_name] = [
#       { home, away, event_href, card_text_norm }, ...
#   ]
#   _CACHE["updated_at"] = epoch seconds of last successful refresh
#   _CACHE["refreshing"] = bool lock
_CACHE: Dict[str, Any] = {
    "leagues": {},
    "updated_at": 0.0,
    "refreshing": False,
    "last_error": None,
    # 2026-11 reliability: per-league scrape timestamps so the merge
    # step in refresh_once can drop leagues not re-scraped in the last
    # LEAGUE_STALE_DROP_S.  Lets us scrape only a slice (30) of leagues
    # per pass while still ageing out leagues Betway has removed.
    "league_updated_at": {},
    # 2026-02 resume: per-league "last attempt" timestamp, written for
    # every league whose worker RAN this pass (even on timeout / error)
    # but NOT for ones cancelled by the soft budget.  Used to:
    #   • skip leagues whose last successful scrape was within
    #     RECENT_SUCCESS_SKIP_S (30 min) — they already have fresh data
    #   • pick up where the previous pass left off when it timed out
    #     mid-slice (resume from the next unchecked league)
    # The *cycle* resets once every league has been checked at least
    # once since ``cycle_started_at``.
    "league_checked_at": {},
    # 2026-02 (retry-cap): per-league count of consecutive non-success
    # attempts in the current cycle.  Resets on any successful scrape
    # or when a new cycle starts.  Once it reaches
    # LEAGUE_MAX_RETRIES_PER_CYCLE the league is stamped in
    # ``league_checked_at`` so it's left until the next cycle.
    "league_retry_count": {},
    "cycle_started_at": 0.0,
    # Rotation offset — index into the sorted league path list where
    # the next pass should start.  Advances by MAX_LEAGUES_PER_PASS so
    # every league is covered within a few passes.
    "rotation_offset": 0,
    # Set to True by a worker that saw a "browser has been closed"
    # error.  Other workers short-circuit and return immediately.
    "pass_dead": False,
}

# How often the scheduled loop refreshes (seconds).  5 minutes balances
# freshness against Playwright load.
REFRESH_INTERVAL_S = 300
# 2026-02 resume: a league scraped successfully within this many
# seconds is SKIPPED on the next pass (we already have fresh data for
# it).  Covers the full user-visible window so a 5-min cadence picks
# the same league ~once per 30 min.
RECENT_SUCCESS_SKIP_S = 30 * 60
# 2026-02 (retry-cap) — a league that keeps coming back empty / timed
# out / errored is retried in later passes until this many consecutive
# failures are recorded in the current cycle.  After that it's left
# alone until the next cycle so one broken page can't block cycle
# completion forever.
LEAGUE_MAX_RETRIES_PER_CYCLE = 3
# After this much staleness, `is_match_available` returns None (unknown)
# instead of False so the UI doesn't show misleading ✗ icons during an
# outage.  Bumped to 1h so reloads/restarts using the persisted snapshot
# can still serve badges before the first in-process refresh finishes.
STALENESS_UNKNOWN_S = 3600  # 1 hour

# 2026-11 reliability — spec caps / budgets.
MAX_LEAGUES_PER_PASS = 30        # cap scraping to 30 leagues/pass
PER_LEAGUE_TIMEOUT_S = 60        # per-league wait_for budget (30 s was shorter than a single
                                 # proxied league load under 3-way concurrency -> every league timed out)
# 2026-11 hybrid-source change — leagues that hit retry_count ≥ 2 in
# the current cycle (keep timing out) get this longer wait_for budget
# so slow Betway pages have one real chance before being parked for
# the cycle.  They also sort first in the slice (priority retry).
PER_LEAGUE_TIMEOUT_PRIORITY_S = 120
LEAGUE_PRIORITY_RETRY_THRESHOLD = 2
# Browserless kills a session at its `timeout=` (5 min default for placements) which
# surfaced as 'Target page, context or browser has been closed' mid-pass.  The reader
# gets a longer cap; refresh_once's finally still closes the browser.
_AVAIL_SESSION_TIMEOUT_MS = 480000
PASS_SOFT_BUDGET_S = 240         # asyncio.wait soft deadline
DEAD_PATH_STRIKES = 2            # consecutive 'Page not found' before parking
DEAD_PATH_TTL_S = 6 * 3600       # park 'Page not found' league URLs this long
LEAGUE_STALE_DROP_S = 2 * 3600   # keep un-rescraped leagues ≤2 h

# 2026-11 (autopilot safeguard) — Minimum fixture pool considered
# "healthy".  A refresh that lands fewer than this across ALL leagues
# is flagged as DEGRADED so the autopilot pauses rather than
# selecting legs from an impoverished pool.  A 50% single-refresh
# drop (from a previously-healthy baseline) also triggers the flag.
_MIN_HEALTHY_FIXTURES = 40
_DEGRADED_DROP_FRAC = 0.50
# Ticket 298874 — the %-drop check compares ONLY leagues re-scraped in
# this pass whose previous cards were themselves fresh (scraped within
# _FRESH_BASELINE_S).  Leagues that merely aged out of the cache
# (LEAGUE_STALE_DROP_S) or were restored after a restart are not a
# valid baseline, so they can no longer fake a 'pool shrank' pause.
_FRESH_BASELINE_S = 45 * 60
_MIN_FRESH_BASELINE = 20
EMPTY_BACKOFF_SLEEP_S = 15 * 60  # 15 min pause after 3 empty passes

# Stale-while-revalidate persistence — every successful refresh dumps
# the snapshot to MongoDB so a backend reload (which wipes the in-
# memory `_CACHE`) immediately re-hydrates from the persisted copy
# while the next live refresh runs in the background.  The collection
# holds a single doc keyed by `_id="latest"`.
_db = None
_PERSIST_COLLECTION = "betway_availability_cache"


def attach_db(db):
    """Wire the Mongo handle.  Call once during FastAPI startup."""
    global _db
    _db = db


# 2026-11-12 (ticket 303120) — cross-event-loop DB handoff.
# The scheduled refresh runs in its OWN threading.Thread with its own
# asyncio loop (so Playwright's heavy page loads never starve the
# FastAPI loop).  But the Motor `_db` handle was created on the main
# FastAPI loop, so `await _db.coll.find_one()` from the refresh loop
# raises "attached to a different loop".  This helper routes any DB
# coroutine back to the loop Motor is actually bound to, waits for the
# result asynchronously (non-blocking for the current thread's loop),
# and keeps a list of pending write futures so a caller can wait for
# them to finish before the refresh exits.

def _get_db_loop():
    """Return the asyncio loop Motor is bound to (the main FastAPI
    loop captured at startup), or None when no loop has been
    registered yet (e.g. in unit tests)."""
    try:
        import server  # pylint: disable=import-outside-toplevel
        return getattr(server, "_MAIN_LOOP", None)
    except Exception:
        return None


_PENDING_DB_WRITES: List[asyncio.Future] = []


async def _db_call(coro):
    """Run a DB coroutine on the loop Motor is bound to.

    * If we're already on that loop (or no main loop was registered —
      typical in unit tests) we just ``await`` the coroutine.
    * Otherwise we schedule it on the main loop via
      ``run_coroutine_threadsafe`` and await the resulting concurrent
      future with ``asyncio.wrap_future`` so the current loop keeps
      pumping while we wait.
    """
    db_loop = _get_db_loop()
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None
    if db_loop is None or db_loop is cur_loop:
        return await coro
    fut = asyncio.run_coroutine_threadsafe(coro, db_loop)
    return await asyncio.wrap_future(fut)


def _schedule_db_write(coro) -> Optional[asyncio.Future]:
    """Schedule a DB write on the main loop without awaiting it; store
    the resulting future so the refresh caller can ``await`` the whole
    batch later (see ``_drain_pending_db_writes``).  Returns the
    future, or ``None`` if the main loop isn't available (in which case
    the coroutine must be awaited directly)."""
    db_loop = _get_db_loop()
    if db_loop is None:
        return None
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None
    if cur_loop is db_loop:
        # Same loop — turn it into an asyncio Task instead.
        t = asyncio.ensure_future(coro)
        _PENDING_DB_WRITES.append(t)
        return t
    fut = asyncio.run_coroutine_threadsafe(coro, db_loop)
    _PENDING_DB_WRITES.append(fut)
    return fut


async def _drain_pending_db_writes(timeout: float = 30.0) -> Dict[str, int]:
    """Wait for every scheduled DB write to complete.  Called by the
    refresh thread right before it exits so all whitelist / last-seen
    writes land before the cache-invalidation hook fires."""
    if not _PENDING_DB_WRITES:
        return {"total": 0, "ok": 0, "failed": 0}
    pending = list(_PENDING_DB_WRITES)
    _PENDING_DB_WRITES.clear()
    ok = failed = 0
    for fut in pending:
        try:
            if isinstance(fut, asyncio.Future) and fut.get_loop() is asyncio.get_event_loop():
                await asyncio.wait_for(fut, timeout=timeout)
            else:
                # concurrent.futures.Future from run_coroutine_threadsafe
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout=timeout)
            ok += 1
        except Exception as e:
            failed += 1
            logger.warning(f"[avail] pending DB write failed: {e}")
    return {"total": len(pending), "ok": ok, "failed": failed}


def _invalidate_supported_leagues_cache() -> None:
    """Pop the cached whitelist/mnf/seen snapshot so the next consumer
    reloads fresh data after a refresh wrote new rows / aliases."""
    try:
        import betway_supported_leagues as _bsl
        _bsl._cache.pop("data", None)
    except Exception as e:
        logger.warning(f"[avail] supported-leagues cache invalidate failed: {e}")


async def load_persisted_cache():
    """Re-hydrate the in-memory `_CACHE` from the last persisted
    snapshot.  Idempotent — fast no-op if there's nothing stored yet
    or the in-memory cache is already populated."""
    if _db is None or _CACHE["updated_at"] > 0 or _CACHE.get("leagues"):
        return
    try:
        doc = await _db_call(_db[_PERSIST_COLLECTION].find_one({"_id": "latest"}))
    except Exception as e:
        logger.warning(f"availability persisted-load failed: {e}")
        return
    if not doc:
        return
    leagues = doc.get("leagues") or {}
    updated_at = float(doc.get("updated_at") or 0.0)
    age = time.time() - updated_at
    # 2026-02 (deploy-cache-empty fix) — previously snapshots older than
    # STALENESS_UNKNOWN_S (60 min) were discarded on restart, which
    # matched the autopilot's own 60-min gate and made every post-deploy
    # tick skip with "availability cache is empty or stale (>60 min)"
    # until the first refresh completed (≤5 min).  Match the 2 h window
    # the per-league merge already uses to carry stale leagues forward
    # (LEAGUE_STALE_DROP_S) so a restart never empties the cache while
    # the data is still reasonably current.  Fixtures whose kickoff has
    # passed are now naturally filtered out of the pool-shrank check
    # (see `_future_fixture_count`), so re-hydrating up to 2 h of
    # history is safe.
    # 2026-11 (resume fix) — cycle progress is restored even when the
    # snapshot is old, so a restart continues from the next unchecked
    # league rather than the top of the list.
    _cks = doc.get("league_checked_at") or {}
    _CACHE["league_checked_at"] = {k: float(v) for k, v in _cks.items() if v}
    _CACHE["cycle_started_at"] = float(doc.get("cycle_started_at") or 0.0)
    _rcs = doc.get("league_retry_count") or {}
    _CACHE["league_retry_count"] = {k: int(v) for k, v in _rcs.items() if v}
    _CACHE["league_progress"] = dict(doc.get("league_progress") or {})
    if age > LEAGUE_STALE_DROP_S:
        # Whole-pass snapshot is old, but fixtures saved league-by-league
        # by an interrupted pass may still be fresh — keep those only.
        _lts_old = doc.get("league_updated_at") or {}
        _now_l = time.time()
        fresh = {
            n: c for n, c in leagues.items()
            if _now_l - float(_lts_old.get(n) or 0) <= LEAGUE_STALE_DROP_S
        }
        if fresh:
            _CACHE["leagues"] = fresh
            _CACHE["league_updated_at"] = {n: float(_lts_old[n]) for n in fresh}
        logger.info(
            f"availability persisted snapshot too old ({int(age)}s) — "
            f"discarding (window={LEAGUE_STALE_DROP_S}s); kept "
            f"{len(fresh)} league(s) saved by an interrupted pass; cycle "
            f"progress restored ({len(_CACHE['league_checked_at'])} checked)"
        )
        return
    _CACHE["leagues"] = leagues
    _CACHE["updated_at"] = updated_at
    # Ticket 298874 — restore per-league scrape times.  Snapshots written
    # before this fix have none: treat those leagues as scraped at the
    # snapshot time (<= STALENESS_UNKNOWN_S old, so well inside the 2 h
    # stale-drop) instead of timestamp 0, which dropped every restored
    # league on the first refresh after a deploy and tripped the guard.
    _lts = doc.get("league_updated_at") or {}
    _CACHE["league_updated_at"] = {
        name: float(_lts.get(name) or updated_at) for name in leagues
    }
    # (checked / cycle / retry state already restored above.)
    total = sum(len(v) for v in leagues.values())
    logger.info(
        f"availability re-hydrated from MongoDB: {len(leagues)} leagues, "
        f"{total} fixtures, age {int(age)}s"
    )


async def _persist_cache():
    """Dump the current `_CACHE` to MongoDB so the next reload can
    re-hydrate without a 60s gap of empty badges.

    Uses a SYNCHRONOUS pymongo client because the refresh loop runs
    in a separate threading.Thread with its own asyncio loop, while
    the motor `_db` handle was created on the main FastAPI loop.
    Awaiting motor coroutines on the wrong loop raises "attached to
    a different loop".

    The blocking pymongo call runs on the ordered writer thread
    (``_SYNC_WRITER``), never on an event loop, and shares the cached
    client with ``_save_league_progress``.
    """
    if _db is None or _CACHE["updated_at"] == 0:
        return
    try:
        doc = {
            "leagues": _CACHE["leagues"],
            "updated_at": _CACHE["updated_at"],
            # Ticket 298874 — persist per-league scrape times so a
            # restart does not make every league look infinitely old.
            "league_updated_at": dict(_CACHE.get("league_updated_at") or {}),
            # 2026-02 resume: persist per-league "last checked"
            # times + current cycle anchor so a restart picks up
            # from the next unchecked league instead of starting
            # over from the top.
            "league_checked_at": dict(_CACHE.get("league_checked_at") or {}),
            "cycle_started_at": float(_CACHE.get("cycle_started_at") or 0.0),
            # 2026-02 (retry-cap): persist so the cap survives
            # a restart within the same cycle (otherwise a
            # chronically broken league would be re-attempted
            # indefinitely after every pod restart).
            "league_retry_count": dict(_CACHE.get("league_retry_count") or {}),
        }

        def _write() -> None:
            coll = _sync_cache_coll()
            if coll is None:
                return
            coll.update_one({"_id": "latest"}, {"$set": doc}, upsert=True)

        await asyncio.get_running_loop().run_in_executor(_sync_writer(), _write)
    except Exception as e:
        logger.warning(f"availability persist failed: {e}")


async def _record_not_found(page, league_name: str, url: str, path: str) -> bool:
    """True if the page currently shows Betway's "Page not found".

    "Page not found" can be a stale path OR a proxy-exit error page, so we
    don't park on a single hit: park only after DEAD_PATH_STRIKES
    consecutive misses, then re-check once DEAD_PATH_TTL_S expires.  The
    check runs both right after load and again if the scrape came back
    empty, because the SPA sometimes renders the 404 view late."""
    try:
        nf = bool(await asyncio.wait_for(
            page.evaluate("document.body.innerText.includes('Sorry, Page not found')"), 8
        ))
    except Exception:
        return False
    if not nf:
        return False
    _nf = _CACHE.setdefault("nf_counts", {})
    _nf[path] = _nf.get(path, 0) + 1
    if _nf[path] >= DEAD_PATH_STRIKES:
        _CACHE.setdefault("dead_paths", {})[path] = time.time()
        resume = datetime.fromtimestamp(
            time.time() + DEAD_PATH_TTL_S, tz=timezone.utc
        ).strftime("%Y-%m-%d %H:%M UTC")
        logger.warning(
            f"[avail] PARKED league {league_name!r} url={url} — Betway "
            f"'Page not found' {_nf[path]}x in a row; skipping until {resume} "
            f"(re-checked after {DEAD_PATH_TTL_S // 3600}h)"
        )
    else:
        logger.info(
            f"[avail] {league_name!r} url={url}: 'Page not found' "
            f"({_nf[path]}/{DEAD_PATH_STRIKES}) — will retry before parking"
        )
    return True


def _clear_not_found(path: str) -> None:
    _CACHE.setdefault("nf_counts", {}).pop(path, None)
    _CACHE.setdefault("dead_paths", {}).pop(path, None)


def _mark_pass_failed(league_name: str, *, timed_out: bool = False) -> None:
    """Record that *league_name* failed to scrape this pass (timeout,
    goto failure, generic exception).  The pool-shrank guard then
    excludes the league from its comparison because its previous
    fixtures are carried over for up to ``LEAGUE_STALE_DROP_S`` (= 2 h)
    rather than being replaced with a fresh count.

    When ``timed_out=True`` the league is additionally recorded in
    ``pass_timeout_leagues`` so the refresh-end summary log can split
    "timed out" from "failed" counts.
    """
    _CACHE.setdefault("pass_failed_leagues", set()).add(league_name)
    if timed_out:
        _CACHE.setdefault("pass_timeout_leagues", set()).add(league_name)


def _league_url(path: str) -> str:
    return f"https://betway.com/g/en-ca{path}"


def _record_league_outcome(
    primary: str, path: str, cards: List[Dict[str, Any]], *,
    status: Optional[str] = None, pass_no: int = 0,
) -> str:
    """2026-11 (retry fix) — the single place that decides whether a
    league counts as *checked* for the current cycle, and logs the
    Betway URL + result for this pass.

    * ``ok`` (≥1 fixture)  → stamped as checked, retry count cleared.
    * ``empty`` / ``timeout`` / ``failed`` → NOT checked; retry count
      +1 so a later pass retries it.  On the
      ``LEAGUE_MAX_RETRIES_PER_CYCLE``-th (3rd) such attempt the league
      is stamped so it is left alone until the next cycle.

    ``status`` overrides the derived status (used for soft-budget
    cancellations → ``timeout``).  Returns the status string.
    """
    if status is None:
        if cards:
            status = "ok"
        elif primary in (_CACHE.get("pass_timeout_leagues") or set()):
            status = "timeout"
        elif primary in (_CACHE.get("pass_failed_leagues") or set()):
            status = "failed"
        else:
            status = "empty"
    now_stamp = time.time()
    checked = _CACHE.setdefault("league_checked_at", {})
    rc = _CACHE.setdefault("league_retry_count", {})
    if status == "ok":
        checked[primary] = now_stamp
        rc.pop(primary, None)
        outcome = f"ok ({len(cards)} fixtures) -> checked"
    else:
        rc[primary] = int(rc.get(primary) or 0) + 1
        n = rc[primary]
        if n >= LEAGUE_MAX_RETRIES_PER_CYCLE:
            checked[primary] = now_stamp
            outcome = (
                f"{status} (attempt {n}/{LEAGUE_MAX_RETRIES_PER_CYCLE}) "
                f"-> retry cap reached, leaving until next cycle"
            )
        else:
            outcome = (
                f"{status} (attempt {n}/{LEAGUE_MAX_RETRIES_PER_CYCLE}) "
                f"-> NOT checked, will retry in a later pass"
            )
    log = logger.info if status == "ok" else logger.warning
    log(f"[avail] pass#{pass_no} league={primary!r} url={_league_url(path)} result={outcome}")
    return status


_SYNC_MONGO = None
_SYNC_WRITER = None


def _sync_writer():
    """Single-thread executor for blocking pymongo writes.  One worker
    keeps writes to the ``latest`` doc in submission order, and keeps
    pymongo off every event loop."""
    global _SYNC_WRITER
    if _SYNC_WRITER is None:
        from concurrent.futures import ThreadPoolExecutor
        _SYNC_WRITER = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="avail-mongo")
    return _SYNC_WRITER


def _sync_cache_coll():
    """Lazily-created synchronous pymongo handle for the persisted
    snapshot.  The refresh runs on its own thread + asyncio loop, so the
    motor ``_db`` handle (bound to the main loop) can't be awaited here."""
    global _SYNC_MONGO
    if _db is None:
        return None
    import os
    url, name = os.environ.get("MONGO_URL"), os.environ.get("DB_NAME")
    if not url or not name:
        return None
    if _SYNC_MONGO is None:
        from pymongo import MongoClient
        _SYNC_MONGO = MongoClient(url, serverSelectionTimeoutMS=5000)
    return _SYNC_MONGO[name][_PERSIST_COLLECTION]


def _sync_cache_coll_available() -> bool:
    import os
    return bool(_db is not None and os.environ.get("MONGO_URL") and os.environ.get("DB_NAME"))


def _save_league_progress(
    primary: str, path: str, keys: List[str], cards: List[Dict[str, Any]], *,
    status: Optional[str] = None, pass_no: int = 0,
) -> str:
    """2026-11 (resume fix) — called the moment ONE league finishes.

    1. Decide checked / retry via :func:`_record_league_outcome` (logs
       the URL + result).
    2. Merge the league's fixtures into the live cache straight away, so
       they are kept even if the session later times out or fails.
    3. Save progress (league name, time, fixtures found, status) plus the
       cycle / checked / retry state to MongoDB, so a restart also
       resumes from the next unchecked league.
    """
    status = _record_league_outcome(primary, path, cards, status=status, pass_no=pass_no)
    now = time.time()
    if cards:
        # Copy-on-write: API handlers on the main thread read these dicts.
        leagues = dict(_CACHE.get("leagues") or {})
        lts = dict(_CACHE.get("league_updated_at") or {})
        for k in (keys or [primary]):
            leagues[k] = cards
            lts[k] = now
        _CACHE["leagues"] = leagues
        _CACHE["league_updated_at"] = lts
    prog = {
        "league": primary,
        "url": _league_url(path),
        "at": now,
        "at_iso": datetime.fromtimestamp(now, timezone.utc).isoformat(),
        "fixtures": len(cards or []),
        "status": status,
        "pass_no": pass_no,
    }
    lp = dict(_CACHE.get("league_progress") or {})
    lp[primary] = prog
    _CACHE["league_progress"] = lp
    try:
        if _sync_cache_coll_available():
            safe_key = primary.replace(".", "_").replace("$", "_")
            # Snapshot now (on the caller's loop); the blocking write
            # itself runs on the ordered writer thread.
            upd = {"$set": {
                "leagues": _CACHE.get("leagues") or {},
                "league_updated_at": dict(_CACHE.get("league_updated_at") or {}),
                "league_checked_at": dict(_CACHE.get("league_checked_at") or {}),
                "league_retry_count": dict(_CACHE.get("league_retry_count") or {}),
                "cycle_started_at": float(_CACHE.get("cycle_started_at") or 0.0),
                f"league_progress.{safe_key}": prog,
                "last_progress": prog,
            }}

            def _write() -> None:
                try:
                    coll = _sync_cache_coll()
                    if coll is not None:
                        coll.update_one({"_id": "latest"}, upd, upsert=True)
                except Exception as e:
                    logger.warning(f"[avail] progress save failed for {primary!r}: {e}")

            _sync_writer().submit(_write)
    except Exception as e:
        logger.warning(f"[avail] progress save failed for {primary!r}: {e}")
    return status


def _future_fixture_count(cards: List[Dict[str, Any]], now_epoch: float) -> int:
    """Return how many cards in *cards* have a kickoff strictly in the
    future relative to ``now_epoch``.  Cards without a parseable
    ``start_date`` are counted (we can't prove their kickoff has
    passed, so we keep the conservative behaviour).
    """
    from datetime import datetime as _dt, timezone as _tz
    future = 0
    for c in cards or []:
        sd = (c.get("start_date") or "").strip() if isinstance(c, dict) else ""
        if not sd:
            future += 1
            continue
        try:
            # Betway's ld+json emits ISO-8601 with 'Z' or ±HH:MM offsets.
            iso = sd.replace("Z", "+00:00")
            dt = _dt.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=_tz.utc)
            if dt.timestamp() > now_epoch:
                future += 1
        except Exception:
            # Unparseable — count it, same conservative rule as above.
            future += 1
    return future


async def _scrape_one_league(page, league_name: str, path: str) -> List[Dict[str, str]]:
    """Navigate to a single league hub and extract every event-card's
    text + href.  Returns a list of normalised cards.  Resilient — any
    exception returns an empty list so one broken league doesn't kill
    the whole refresh.  Retries once on network timeouts to dodge
    transient proxy flakiness."""
    url = f"https://betway.com/g/en-ca{path}"
    last_exc = None
    for attempt in (1, 2):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            # 2026-02 (ParlayClub-redirect fix) — if Betway bounced us
            # to a promo page, don't paint it as an empty fixture list.
            landed = getattr(page, "url", "") or ""
            if landed and _looks_like_promo_redirect(landed, path):
                logger.warning(
                    f"availability scrape: {league_name} redirected to "
                    f"promo URL ({landed}) instead of {url}"
                )
                _mark_pass_failed(league_name)
                return []
            break
        except Exception as e:
            last_exc = e
            if attempt == 2:
                logger.warning(
                    f"availability scrape: goto failed twice for {url}: {e}"
                )
                _mark_pass_failed(league_name)
                return []
            # Brief backoff before retry
            await asyncio.sleep(1.5)
    # Give odds buttons time to lazy-render before scraping.  Betway
    # paints team names quickly but odds populate ~3-4s later.
    await asyncio.sleep(3.0)
    if await _record_not_found(page, league_name, url, path):
        return []
    await _scrub_overlays(page)
    # League pages are usually short — one scroll pass reveals everything
    for _ in range(5):
        try:
            await page.evaluate("window.scrollBy(0, 1500)")
        except Exception:
            pass
        await asyncio.sleep(0.4)
    # Wait for odds buttons to lazy-render after scrolling.
    await asyncio.sleep(1.5)

    try:
        cards = await page.evaluate(
            r"""() => {
                // Iter 243 — Betway removed per-event <a href="/event/..">
                // anchors in 2026-02.  Fixtures are now:
                //   • Enumerated authoritatively via a per-page
                //     application/ld+json script tagged
                //     data-testid="ldjson-events" containing a @graph
                //     of SportsEvent objects (homeTeam, awayTeam,
                //     startDate, name).
                //   • Rendered as [data-testid='event-info-wrapper']
                //     sections, each containing the kickoff time + a
                //     "More Bets" SPA link.
                //   • Odds live under [data-testid='outcome'] buttons.
                // 2026-02 (resume) — robust team extraction: on some
                // leagues (e.g. Serie B, Liga MX) ``homeTeam`` /
                // ``awayTeam`` are objects or absent while ``competitor``
                // or ``name`` ("A vs B") carry the data.  Try every
                // known shape before giving up.
                function pickTeam(raw) {
                    if (!raw) return '';
                    if (typeof raw === 'string') return raw.trim();
                    if (typeof raw === 'object') {
                        if (typeof raw.name === 'string') return raw.name.trim();
                        if (raw['@value'] && typeof raw['@value'] === 'string') {
                            return raw['@value'].trim();
                        }
                    }
                    return '';
                }
                function teamsFromEvent(ev) {
                    let home = pickTeam(ev.homeTeam) || pickTeam(ev.home);
                    let away = pickTeam(ev.awayTeam) || pickTeam(ev.away);
                    if ((!home || !away) && Array.isArray(ev.competitor)) {
                        // Order: home listed first per schema.org convention.
                        const names = ev.competitor.map(pickTeam).filter(Boolean);
                        if (names.length >= 2) {
                            home = home || names[0];
                            away = away || names[1];
                        }
                    }
                    if ((!home || !away) && typeof ev.name === 'string') {
                        // "Home vs Away" / "Home v Away" / "Home - Away" / "Home @ Away"
                        const m = ev.name.match(
                            /^\s*(.+?)\s+(?:vs\.?|v|vs|-|—|@)\s+(.+?)\s*$/i
                        );
                        if (m) { home = home || m[1].trim(); away = away || m[2].trim(); }
                    }
                    return [home, away];
                }
                const script = document.querySelector(
                    "script[data-testid='ldjson-events']"
                );
                if (!script) return { cards: [], diag: {reason: 'no_ldjson'} };
                let data;
                try { data = JSON.parse(script.textContent); }
                catch (e) { return { cards: [], diag: {reason: 'ldjson_parse_err', err: String(e)} }; }
                // A league with a single fixture ships a bare SportsEvent
                // object (no @graph array) — normalise to an array.
                let raw = (data && data['@graph']) || data || [];
                if (!Array.isArray(raw)) raw = [raw];
                const events = raw.filter(x => x && x['@type'] === 'SportsEvent');

                const outcomesTotal = document.querySelectorAll(
                    "[data-testid='outcome']"
                ).length;

                // 2026-11 (page-data fix) — the fixture list comes from
                // the ld+json page data ONLY.  Card elements
                // ([data-testid='event-info-wrapper']) are optional and
                // used purely to attach odds, matched by team names —
                // never by DOM index.  When a page has game data but 0
                // cards (seen on Serie B / Liga MX), every game is still
                // returned (odds = none) and outright-market buttons are
                // not mis-assigned to games.
                const norm = s => (s || '').toLowerCase()
                    .normalize('NFD').replace(/[\u0300-\u036f]/g, '')
                    .replace(/[^a-z0-9]+/g, ' ').trim();
                const wrappers = Array.from(document.querySelectorAll(
                    "[data-testid='event-info-wrapper']"
                ));
                const sections = wrappers.map(w => {
                    const box = w.closest("[data-testid='table-section']")
                        || w.parentElement || w;
                    const odds = Array.from(
                        box.querySelectorAll("[data-testid='outcome']")
                    ).map(b => {
                        const pv = b.querySelector("[data-testid='outcome-price-value']");
                        return ((pv || b).innerText || (pv || b).textContent || '').trim();
                    }).filter(Boolean);
                    return { text: ' ' + norm(box.innerText || box.textContent) + ' ',
                             odds: odds, used: false };
                });

                let skipped_missing_teams = 0;
                let outrights = 0;
                let odds_matched = 0;
                const cards = [];
                for (let i = 0; i < events.length; i++) {
                    const ev = events[i];
                    const [home, away] = teamsFromEvent(ev);
                    if (!home || !away) {
                        // e.g. "Italy Serie B Winner 2026-27" — an
                        // outright market, not a game.
                        const hasComp = ev.homeTeam || ev.awayTeam ||
                            (Array.isArray(ev.competitor) && ev.competitor.length);
                        if (hasComp) skipped_missing_teams++; else outrights++;
                        continue;
                    }
                    const start = (ev.startDate || '').trim();
                    const nh = ' ' + norm(home) + ' ', na = ' ' + norm(away) + ' ';
                    let triple = [];
                    const sec = sections.find(s => !s.used &&
                        s.text.includes(nh) && s.text.includes(na));
                    if (sec) {
                        sec.used = true;
                        if (sec.odds.length >= 3) {
                            triple = sec.odds.slice(0, 3);
                            odds_matched++;
                        }
                    }
                    cards.push({
                        href: '',
                        raw: [home, away, ...triple].join(' | '),
                        start_date: start,
                    });
                }
                return {
                    cards: cards,
                    diag: {
                        source: 'ldjson',
                        ldjson_events: events.length,
                        outcomes_total: outcomesTotal,
                        wrappers_total: wrappers.length,
                        odds_matched: odds_matched,
                        outrights: outrights,
                        skipped_missing_teams: skipped_missing_teams,
                    },
                };
            }"""
        )
    except Exception as e:
        logger.warning(f"availability scrape: JS probe failed for {league_name} ({url}): {e}")
        _mark_pass_failed(league_name)
        return []

    # Flatten the new shape and surface the diag line once per league
    # at INFO so we can spot layout drifts quickly in prod.
    if isinstance(cards, dict):
        diag = cards.get("diag") or {}
        cards = cards.get("cards") or []
        if diag:
            logger.info(
                f"availability: {league_name}: url={url} "
                f"ldjson_events={diag.get('ldjson_events')} "
                f"outcomes_total={diag.get('outcomes_total')} "
                f"wrappers_total={diag.get('wrappers_total')} "
                f"odds_matched={diag.get('odds_matched')} "
                f"outrights={diag.get('outrights', 0)} "
                f"skipped_missing_teams={diag.get('skipped_missing_teams', 0)} "
                f"-> {len(cards)} cards"
            )
        if cards:
            _clear_not_found(path)
        elif await _record_not_found(page, league_name, url, path):
            return []
        else:
            _clear_not_found(path)
        if not cards:
            # Iter 243 — Explicit WARNING on empty leagues so refresh
            # logs reveal drift (e.g. Betway removes ldjson, swaps
            # testids, or the proxy returns a bot page) immediately.
            logger.warning(
                f"availability: {league_name}: scraper returned 0 fixtures "
                f"(diag={diag}). Betway layout drift or empty league."
            )

    # Parse a token that may be in American format (+150 / -130) OR
    # decimal format (1.87 / 4.00).  Returns a (decimal, american_str)
    # pair, with `None` for the side that wasn't supplied.
    def _parse_odd_token(tok: str) -> Tuple[Optional[float], str]:
        if not tok:
            return None, ""
        # Decimal — shape "X.Y..." with no sign
        if "." in tok and tok.replace(".", "").isdigit():
            try:
                d = float(tok)
                if d > 1.0:
                    return round(d, 3), ""
            except ValueError:
                pass
            return None, ""
        # American — leading +/- with digits
        try:
            n = int(tok)
        except ValueError:
            return None, ""
        if n == 0:
            return None, ""
        if n > 0:
            return round(1 + (n / 100.0), 3), tok
        return round(1 + (100.0 / abs(n)), 3), tok

    parsed = []
    for c in cards or []:
        raw = c.get("raw") or ""
        # First two pipe-separated chunks are the team names — Betway
        # uses "Home Team | Away Team | -115 | +280 | +275 | ..." order
        # for American or "Home Team | Away Team | 1.87 | 4.00 | 3.60"
        # for decimal.
        teams: List[str] = []
        odds_tokens: List[str] = []
        for chunk in raw.split("|"):
            chunk = chunk.strip()
            if not chunk:
                continue
            if chunk.lower() in ("home", "draw", "away", "more bets"):
                continue
            # American odds — leading +/- and digits.
            if (
                len(chunk) <= 6
                and chunk[0] in "+-"
                and chunk[1:].lstrip("-+").isdigit()
            ):
                if len(teams) >= 2 and len(odds_tokens) < 3:
                    odds_tokens.append(chunk)
                continue
            # Decimal odds — "X.YZ" with no sign.
            if (
                len(chunk) <= 7
                and "." in chunk
                and chunk.replace(".", "").isdigit()
            ):
                try:
                    d = float(chunk)
                except ValueError:
                    d = 0.0
                if d > 1.0 and len(teams) >= 2 and len(odds_tokens) < 3:
                    odds_tokens.append(chunk)
                    continue
                # If we haven't seen teams yet OR it's < 1.0 (could be a
                # score like "0.5"), skip without treating as a team.
                continue
            if " AM" in chunk or " PM" in chunk:
                continue
            # 24-hour kickoff time like "14:00" → skip
            if (
                ":" in chunk
                and chunk.replace(":", "").isdigit()
                and len(chunk) <= 5
            ):
                continue
            # Plain integer (often a live-score "0" / "1") — skip
            if chunk.isdigit() and len(chunk) <= 2:
                continue
            teams.append(chunk)

        # Convert each token to (decimal, american-or-empty)
        parsed_odds = [_parse_odd_token(t) for t in odds_tokens]
        decimals = [p[0] for p in parsed_odds]
        americans = [p[1] for p in parsed_odds]
        while len(decimals) < 3:
            decimals.append(None)
        while len(americans) < 3:
            americans.append("")
        parsed.append({
            "href": c.get("href") or "",
            "raw": raw,
            "norm": _normalize_team(raw),
            "home": teams[0] if len(teams) > 0 else "",
            "away": teams[1] if len(teams) > 1 else "",
            "home_odds_decimal": decimals[0],
            "draw_odds_decimal": decimals[1],
            "away_odds_decimal": decimals[2],
            "home_odds_american": americans[0],
            "draw_odds_american": americans[1],
            "away_odds_american": americans[2],
        })
    return parsed


async def _discover_betway_leagues(page) -> Dict[str, str]:
    """Scrape Betway's main soccer landing page to find every
    `/grp/soccer/{country}/{league}` link currently published.

    Returns {normalised_league_name: path}.  Used to auto-extend
    `_LEAGUE_URL_MAP` so we cover EVERY league Betway lists, not just
    the ones we hard-coded.

    Resilient — returns {} on any exception.

    2026-02 (ParlayClub-redirect fix) — Betway now 302-redirects
    ``/sports/cat/soccer`` with the ``/all`` suffix to a
    ``ParlayClub`` promo page (seen in production ``en-ca``).  That
    hub is removed from the fallback list because it has stopped
    carrying the league index.  Both remaining hubs are tried; if
    any lands on a ParlayClub / promo page it's logged as a redirect
    error and skipped (instead of silently returning an empty link
    set).
    """
    discovered: Dict[str, str] = {}
    # 2026-02 (country-collision fix) — Parallel list of structured
    # records ``(country_slug, league_slug, path)`` so England,
    # Nigeria and Ukraine Premier League (identical anchor text) all
    # reach ``set_dynamic_league_map_scoped`` as distinct entries.
    scoped_rows: List[Tuple[str, str, str]] = []
    # 2026-11 (discovery URL fix) — try the last hub that worked first,
    # then the rest in priority order.  Stop as soon as one hub returns
    # a real league list; a ParlayClub / promo redirect is an ERROR for
    # that hub and we fall through to the next one.
    preferred = _CACHE.get("discovery_hub")
    hubs = list(_DISCOVERY_HUBS)
    if preferred in hubs:
        hubs.remove(preferred)
        hubs.insert(0, preferred)
    working_hub: Optional[str] = None
    errors: List[str] = []
    for hub in hubs:
        before = len(discovered)
        try:
            await asyncio.wait_for(
                _discover_one_hub(page, hub, discovered, scoped_rows),
                timeout=_DISCOVER_HUB_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            errors.append(f"{hub}: timeout")
            logger.warning(
                f"discover leagues from {hub} timed out after "
                f"{_DISCOVER_HUB_TIMEOUT_S}s (page={page.url}) — skipping hub"
            )
            continue
        except _ParlayClubRedirect as pcr:
            errors.append(f"{hub}: ParlayClub redirect")
            logger.error(
                f"[avail] discovery ERROR: {hub} redirected to "
                f"ParlayClub/promo page ({pcr.landed_url}) — no league list "
                f"served here; trying next league-list URL"
            )
            continue
        except Exception as e:
            if _is_browser_closed_error(e):
                raise
            errors.append(f"{hub}: {e}")
            logger.warning(f"discover leagues from {hub} failed: {e}")
            continue
        found = len(discovered) - before
        logger.info(f"[avail] discovery: {hub} -> {found} league link(s)")
        if found >= _DISCOVERY_MIN_LEAGUES:
            working_hub = hub
            break
    if working_hub:
        if working_hub != preferred:
            logger.info(f"[avail] discovery: working league-list URL is now {working_hub}")
        _CACHE["discovery_hub"] = working_hub
    else:
        logger.warning(
            f"[avail] discovery: no league-list URL returned "
            f">= {_DISCOVERY_MIN_LEAGUES} leagues ({len(discovered)} total); "
            f"errors={errors}"
        )
    if discovered:
        logger.info(f"discovered {len(discovered)} Betway league paths")
        try:
            from betway_automation import (
                set_dynamic_league_map, set_dynamic_league_map_scoped,
            )
            set_dynamic_league_map(discovered)
            # 2026-02 (country-collision fix) — Also feed the SCOPED
            # dynamic URL map so England / Nigeria / Ukraine Premier
            # League all resolve to their own path.  ``country_slug``
            # is translated to a display country name via
            # ``betway_catalog_sync._country_from_slug`` so the shared
            # ``country_match_key`` canonicalises Betway's slugs
            # (``en-gb`` → England, ``south-korea`` → South Korea,
            # etc.) the same way the catalog + whitelist readers do.
            try:
                from betway_catalog_sync import (
                    _country_from_slug as _csf,
                    _prettify_league as _pl,
                )
            except Exception:
                _csf = lambda s: s or ""  # noqa: E731
                _pl = lambda s: s or ""   # noqa: E731
            scoped_tuples: List[Tuple[Optional[str], Optional[str], str]] = []
            _seen_scoped: set = set()
            for country_slug, league_slug, path in scoped_rows:
                if not (league_slug and path):
                    continue
                k = (country_slug, league_slug)
                if k in _seen_scoped:
                    continue
                _seen_scoped.add(k)
                country_display = _csf(country_slug) if country_slug else ""
                league_display = _pl(league_slug)
                scoped_tuples.append((country_display, league_display, path))
            if scoped_tuples:
                try:
                    set_dynamic_league_map_scoped(scoped_tuples)
                    logger.info(
                        f"[avail] discovery: published "
                        f"{len(scoped_tuples)} country-scoped URL(s) "
                        f"to DYNAMIC_SCOPED_URL_MAP"
                    )
                except Exception as _sc_err:
                    logger.warning(
                        f"could not publish scoped discoveries: {_sc_err}"
                    )
            # Expose on the cache so downstream last-seen stamping
            # and tests can read the SAME data the URL map was built
            # from, without re-parsing the URL in a second place.
            _CACHE["discovered_scoped"] = list(scoped_tuples)
        except Exception as pub_err:
            logger.warning(f"could not publish discovered leagues: {pub_err}")
    # Expose the discovery count to the end-of-pass summary log.
    _CACHE["last_discovered_count"] = len(discovered)
    return discovered


class _ParlayClubRedirect(Exception):
    """Raised when a Betway page we expected to contain the league
    index (or a league fixture list) 302-redirects to a ParlayClub /
    promo / registration page that carries no fixtures."""

    def __init__(self, landed_url: str) -> None:
        super().__init__(landed_url)
        self.landed_url = landed_url


# URL fragments that indicate Betway bounced the request to a promo
# landing page instead of serving the sports index/fixtures.  Checked
# after every ``page.goto()`` in discovery and per-league scrape.
_REDIRECT_SENTINELS = (
    "parlayclub",
    "parlay-club",
    "/promo",
    "/promotions",
    "/registration",
    "/account/login",
)


def _looks_like_promo_redirect(url: str, expected_substr: str) -> bool:
    """Return True if ``url`` is clearly a promo/login/registration
    page.  ``expected_substr`` is a stable substring of the URL we
    asked for (e.g. ``"/sports/cat/soccer"`` or ``"/grp/soccer/"``).
    If it is still present we assume Betway served the right page even
    if it also carries promo query params.
    """
    u = (url or "").lower()
    if expected_substr and expected_substr.lower() in u:
        return False
    return any(s in u for s in _REDIRECT_SENTINELS)



_DISCOVER_HUB_TIMEOUT_S = 45
# 2026-02 (country-collision fix) — Discovery previously returned
# ``{anchor_text: path}`` which flattened England / Nigeria / Ukraine
# "Premier League" into one bucket (last write wins).  The JS now
# returns an array of ``{text, path, country_slug, league_slug}``
# records keyed off the UNIQUE Betway URL path, and the Python caller
# feeds both the flat and country-scoped dynamic URL maps.
_DISCOVER_LINKS_JS = """() => {
                        const seen = {};
                        const out = [];
                        for (const a of document.querySelectorAll(
                            "a[href*='/grp/soccer/']"
                        )) {
                            const h = a.getAttribute('href') || '';
                            const m = h.match(
                                /\\/grp\\/soccer\\/([^/?#]+)\\/([^/?#]+)/
                            );
                            if (!m) continue;
                            const country_slug = m[1];
                            const league_slug = m[2];
                            const path = `/sports/grp/soccer/${country_slug}/${league_slug}`;
                            if (seen[path]) continue;
                            seen[path] = true;
                            let txt = (a.innerText || '').trim();
                            if (!txt || txt.length < 2 || txt.length > 80) {
                                txt = league_slug.replace(/-/g, ' ');
                            }
                            out.push({
                                text: txt,
                                path: path,
                                country_slug: country_slug,
                                league_slug: league_slug,
                            });
                        }
                        return out;
                    }"""
# 2026-11 (discovery URL fix) — league-list URLs in priority order.
# Verified 2026-11-10 from Preview:
#   /sports/cat/soccer/all  -> full A-Z league index (26+ links before
#                              expanding countries; no redirect today)
#   /sports/cat/soccer      -> "popular" tab only (~9 links)
#   /g/en/...               -> geo-redirects to en-ca
# Each hub is checked for a ParlayClub / promo redirect, so if Betway
# starts bouncing /all again it is logged as an error and the next URL
# is used.
_DISCOVERY_HUBS = (
    "https://betway.com/g/en-ca/sports/cat/soccer/all",
    "https://betway.com/g/en-ca/sports/cat/soccer",
    "https://betway.com/g/en/sports/cat/soccer/all",
)
_DISCOVERY_MIN_LEAGUES = 15


async def _discover_one_hub(
    page, hub: str, discovered: Dict[str, str],
    scoped_rows: Optional[List[Tuple[str, str, str]]] = None,
) -> None:
    await _discover_one_hub_inner(page, hub, discovered, scoped_rows)


async def _discover_one_hub_inner(
    page, hub: str, discovered: Dict[str, str],
    scoped_rows: Optional[List[Tuple[str, str, str]]] = None,
) -> None:
    if True:
        if True:
            await page.goto(hub, wait_until="domcontentloaded", timeout=25000)
            # 2026-02 (ParlayClub-redirect fix) — bail out loudly instead
            # of returning a silent empty-link set when Betway bounces
            # us to a promo / registration page.
            landed = getattr(page, "url", "") or ""
            _lo = landed.lower()
            if landed and (
                "parlayclub" in _lo or "parlay-club" in _lo
                or _looks_like_promo_redirect(landed, "/sports/cat/soccer")
            ):
                raise _ParlayClubRedirect(landed)
            await asyncio.sleep(1.5)
            await _scrub_overlays(page)
            for _ in range(10):
                try:
                    await page.evaluate("window.scrollBy(0, 1500)")
                except Exception:
                    pass
                await asyncio.sleep(0.3)
            try:
                links_before = await page.evaluate(_DISCOVER_LINKS_JS)
            except Exception:
                links_before = []
            # Iter 90c — Aggressive lazy-load: Betway hides most leagues
            # behind country accordions. Scroll 30x then click every
            # country row so its leagues render.
            for _ in range(30):
                try:
                    await page.evaluate("window.scrollBy(0, 1200)")
                except Exception:
                    pass
                await asyncio.sleep(0.2)
            # Scroll back to top so expand actions have room
            try:
                await page.evaluate("window.scrollTo(0, 0)")
            except Exception:
                pass
            await asyncio.sleep(0.5)
            # Expand every country row.  Country rows on Betway's "all" tab
            # are leaf buttons/divs whose textContent is just a country
            # name — short, no numbers.  We click every top-level
            # expandable row we can find.
            try:
                await page.evaluate("""() => {
                        var all = Array.from(document.querySelectorAll(
                            'button, [role="button"], [aria-expanded]'
                        ));
                        var clicked = 0;
                        for (var i = 0; i < all.length; i++) {
                            var el = all[i];
                            var t = (el.textContent || '').trim();
                            // Never click anything that navigates away from the hub
                            // (links, promo/login buttons) — a navigation mid-discovery
                            // left page.evaluate hanging forever on preview.
                            if (el.closest('a[href]') || el.tagName === 'A' ||
                                /parlay|login|log in|join|register|sign|deposit|promo|bonus|help|app/i.test(t)) continue;
                            if (t && t.length > 1 && t.length < 40 && !/\\d/.test(t)) {
                                try { el.click(); clicked++; } catch (e) {}
                            }
                            if (clicked > 150) break;
                        }
                        return clicked;
                    }"""
                )
            except Exception:
                pass
            await asyncio.sleep(2)
            # Re-scroll to let newly expanded leagues render.
            for _ in range(10):
                try:
                    await page.evaluate("window.scrollBy(0, 1500)")
                except Exception:
                    pass
                await asyncio.sleep(0.2)
            try:
                links = await page.evaluate(_DISCOVER_LINKS_JS)
            except Exception:
                links = []
            # 2026-02 (country-collision fix) — union the two
            # discovery passes by UNIQUE path, not anchor text, so
            # England / Nigeria / Ukraine "Premier League" (identical
            # anchor text, distinct paths) all survive.
            _combined: Dict[str, Dict[str, str]] = {}
            for _rec in list(links_before or []) + list(links or []):
                if not isinstance(_rec, dict):
                    continue
                _p = _rec.get("path") or ""
                if _p and _p not in _combined:
                    _combined[_p] = _rec
            if not _combined:
                # 2026-11 — ParlayClub can also be served in-page (SPA
                # route, URL unchanged).  No league links + ParlayClub
                # content = redirect error, not an empty league list.
                try:
                    txt = await page.evaluate(
                        "() => ((document.title || '') + ' ' + "
                        "((document.body && document.body.innerText) || '').slice(0, 4000))"
                    )
                except Exception:
                    txt = ""
                if "parlayclub" in (txt or "").lower().replace(" ", ""):
                    raise _ParlayClubRedirect(f"{getattr(page, 'url', '')} (ParlayClub page content)")
            for _path, _rec in _combined.items():
                _name = (_rec.get("text") or "").strip()
                if not _name:
                    continue
                key = _normalize_team(_name)
                if key and key not in discovered:
                    discovered[key] = _path
                # 2026-02 (country-collision fix) — Always append the
                # structured record so the caller can publish a
                # country-SCOPED dynamic map (shared identity module)
                # even when two anchors flatten to the same team-norm
                # key.  The scoped map keys off
                # ``(country_match_key, league_match_key)`` so
                # England/Nigeria/Ukraine Premier League can coexist.
                if scoped_rows is not None:
                    scoped_rows.append((
                        _rec.get("country_slug") or "",
                        _rec.get("league_slug") or "",
                        _path,
                    ))


# Concurrency limit when scraping per-league hubs.  Betway is generally
# happy with 3-4 parallel proxy connections; higher tends to trigger
# the WAF.  If proxy capacity is upgraded, raise.
_LEAGUE_SCRAPE_CONCURRENCY = 3


async def _scrape_one_league_with_own_page(
    context, league_name: str, path: str
) -> Tuple[str, List[Dict[str, str]]]:
    """Open a fresh page from the shared context, scrape, close.
    Used by the parallel scrape pool so each worker has its own page.

    2026-11 reliability (spec #2) — if ``context.new_page()`` fails
    with "has been closed", raise :class:`BrowserDiedError`.  The
    refresh pass marks itself dead and every pending worker returns
    immediately instead of banging on a corpse for 30 s each.
    """
    # Early exit if a previous worker already saw a dead browser.
    if _CACHE.get("pass_dead"):
        return league_name, []
    page = None
    try:
        try:
            page = await context.new_page()
        except Exception as e:
            if _is_browser_closed_error(e):
                _CACHE["pass_dead"] = True
                raise BrowserDiedError(
                    f"new_page failed for {league_name!r}: {e}"
                ) from e
            raise
        cards = await _scrape_one_league(page, league_name, path)
        return league_name, cards
    except BrowserDiedError:
        raise
    except Exception as e:
        if _is_browser_closed_error(e):
            _CACHE["pass_dead"] = True
            raise BrowserDiedError(
                f"scrape {league_name!r} saw a closed browser: {e}"
            ) from e
        _u = f"https://betway.com/g/en-ca{path}"
        logger.warning(f"parallel scrape {league_name} ({_u}) failed: {e}")
        _mark_pass_failed(league_name)
        return league_name, []
    finally:
        try:
            if page is not None:
                await asyncio.wait_for(page.close(), timeout=5)
        except BaseException:
            pass


async def _probe_browser(context) -> None:
    """Spec #1 — open one test page after discovery to confirm the
    remote browser is still alive.  Raises :class:`BrowserDiedError`
    when it isn't."""
    probe = None
    try:
        try:
            probe = await context.new_page()
        except Exception as e:
            if _is_browser_closed_error(e):
                raise BrowserDiedError(f"probe new_page failed: {e}") from e
            raise
        try:
            await probe.goto(
                "https://betway.com/g/en-ca/sports",
                wait_until="domcontentloaded",
                timeout=15000,
            )
        except Exception as e:
            if _is_browser_closed_error(e):
                raise BrowserDiedError(f"probe goto failed: {e}") from e
            # Non-fatal — e.g. slow network; browser itself is still alive.
            logger.warning(f"availability probe soft failure: {e}")
    finally:
        if probe is not None:
            try:
                await probe.close()
            except Exception:
                pass


async def _run_pass() -> Tuple[Dict[str, int], Dict[str, List[Dict[str, str]]], Dict[str, str]]:
    """Spec #3/#4 — one bounded, cancellable scrape pass.  Spins up a
    fresh browser, scrapes up to ``MAX_LEAGUES_PER_PASS`` leagues
    starting at the rotating offset, cancels anything that doesn't
    finish inside ``PASS_SOFT_BUDGET_S``.  Returns ``(summary,
    new_leagues, discovered)``.  Raises :class:`BrowserDiedError` if
    the browser dies.
    """
    summary: Dict[str, int] = {}
    new_leagues: Dict[str, List[Dict[str, str]]] = {}
    discovered: Dict[str, str] = {}

    pw, browser, page = await _launch(
        headless=True, slowmo_ms=0, session_timeout_ms=_AVAIL_SESSION_TIMEOUT_MS
    )
    context = page.context
    try:
        # Warm the domain once so cookies are set.
        warmup_err: Optional[Exception] = None
        try:
            await page.goto(
                "https://betway.com/g/en-ca/sports",
                wait_until="domcontentloaded", timeout=25000,
            )
            await asyncio.sleep(1.2)
            await _scrub_overlays(page)
        except Exception as e:
            warmup_err = e

        if warmup_err is not None and (
            context.pages is None or page.is_closed()
        ):
            raise BrowserDiedError(
                f"browser/context died during warm-up: {warmup_err}"
            )

        # Discover every league Betway lists right now.
        try:
            discovered = await _discover_betway_leagues(page)
        except Exception as e:
            discovered = {}
            if _is_browser_closed_error(e):
                raise BrowserDiedError(f"discovery saw dead browser: {e}") from e

        # Spec #1 — if discovery found nothing, probe one page to tell
        # a dead browser from a legitimately empty menu.  Probe
        # raising BrowserDiedError bubbles to refresh_once's retry.
        if not discovered:
            await _probe_browser(context)

        # 2026-11 (hybrid-sources) — run the two network-feed sources
        # in parallel (Calendar + /all) in the same browser context.
        # The results are stashed on ``_CACHE["pass_progress"]`` so
        # refresh_once can both merge them into the cache AND emit
        # per-source metrics.  Failures are logged, never raised: the
        # per-league scraper still runs even if both sources return
        # errors.
        _cal_stats: Dict[str, Any] = {}
        _all_stats: Dict[str, Any] = {}
        try:
            from betway_calendar_feed import (
                capture_calendar_feed as _cap_cal,
                capture_all_tab_feed as _cap_all,
            )
            wl_dict: Dict[str, Any] = {}
            if _db is not None:
                try:
                    from betway_supported_leagues import _load_whitelist as _wl_load
                    # Ticket 303120 — route whitelist read to the loop
                    # Motor is bound to (we're in a background thread).
                    wl_dict = await _db_call(_wl_load(_db))
                except Exception as _wlerr:
                    logger.warning(
                        f"[avail] hybrid: whitelist load failed: {_wlerr}"
                    )
            if wl_dict:
                # 2026-11 — run the two network sources SEQUENTIALLY (not
                # in parallel).  Observed: parallel captures through the
                # Betway proxy IP yielded 0 responses for both, while
                # sequential captures hit 100+ events reliably.  Betway
                # or the proxy throttle duplicate concurrent sessions.
                try:
                    _cal_stats = await _cap_cal(context, wl_dict, db=_db, db_call=_db_call)
                except Exception as _cal_err:
                    logger.warning(f"[avail] hybrid: Calendar crashed: {_cal_err}")
                    _cal_stats = {"error": f"calendar crashed: {_cal_err}"}
                try:
                    _all_stats = await _cap_all(context, wl_dict, db=_db, db_call=_db_call)
                except Exception as _at_err:
                    logger.warning(f"[avail] hybrid: /all crashed: {_at_err}")
                    _all_stats = {"error": f"/all crashed: {_at_err}"}
            else:
                logger.warning(
                    "[avail] hybrid: whitelist empty — skipping Calendar + /all captures"
                )
        except Exception as _hyb_err:
            logger.warning(f"[avail] hybrid: import/setup failed: {_hyb_err}")

        # Normalise errors so downstream consumers can read them.
        if not isinstance(_cal_stats, dict):
            _cal_stats = {"error": f"calendar: {_cal_stats}"}
        if not isinstance(_all_stats, dict):
            _all_stats = {"error": f"all_tab: {_all_stats}"}
        if _cal_stats.get("error"):
            logger.warning(f"[avail] hybrid: Calendar source failed: {_cal_stats['error']}")
        if _all_stats.get("error"):
            logger.warning(f"[avail] hybrid: /all tab source failed: {_all_stats['error']}")

        logger.info(
            f"[avail] hybrid sources — "
            f"calendar: {_cal_stats.get('whitelisted_event_count', 0)} match(es) / "
            f"{_cal_stats.get('league_count', 0)} league(s) "
            f"(filtered_out={_cal_stats.get('filtered_out_event_count', 0)}, "
            f"took={_cal_stats.get('took_s', 0):.1f}s) | "
            f"/all: {_all_stats.get('seen_league_count', 0)} whitelisted league(s) "
            f"(filtered_out={_all_stats.get('filtered_out_league_count', 0)}, "
            f"took={_all_stats.get('took_s', 0):.1f}s)"
        )

        _pass_prog = _CACHE.setdefault("pass_progress", {})
        _pass_prog["calendar_stats"] = _cal_stats
        _pass_prog["all_tab_stats"] = _all_stats

        # Build the merged path-to-keys map: seed first, then
        # discovered (lower priority — only adds NEW paths).
        path_to_keys: Dict[str, List[str]] = {}
        for key, path in _LEAGUE_URL_MAP.items():
            path_to_keys.setdefault(path, []).append(key)
        for key, path in discovered.items():
            if path in path_to_keys:
                if key not in path_to_keys[path]:
                    path_to_keys[path].append(key)
            else:
                path_to_keys[path] = [key]

        # ── 2026-02 resume: pick the next slice of UNCHECKED leagues.
        # Rules (user-approved):
        #   (a) Skip any league scraped SUCCESSFULLY within the last
        #       RECENT_SUCCESS_SKIP_S (30 min).  We already have fresh
        #       data; don't burn a worker slot on it.
        #   (b) Resume from where the previous pass stopped — pick the
        #       first N leagues whose ``league_checked_at`` predates
        #       ``cycle_started_at``.
        #   (c) Once every league has a ``league_checked_at`` inside
        #       the current cycle, open a fresh cycle (reset anchor) so
        #       passes keep covering the full catalog over time.
        _now = time.time()
        _dead = _CACHE.get("dead_paths") or {}
        all_paths = sorted(
            p for p in path_to_keys.keys()
            if _now - _dead.get(p, 0) > DEAD_PATH_TTL_S
        )
        total_paths = len(all_paths)
        if total_paths == 0:
            return summary, new_leagues, discovered

        _checked_at = _CACHE.get("league_checked_at") or {}
        _cycle_start = float(_CACHE.get("cycle_started_at") or 0.0)
        # Cycle init on first-ever pass OR after a full snapshot discard.
        if _cycle_start <= 0:
            _cycle_start = _now
            _CACHE["cycle_started_at"] = _cycle_start

        def _primary(path: str) -> str:
            return (path_to_keys.get(path) or [""])[0]

        # Rule (a) — skip "recently successful" leagues (checked AND
        # yielded at least one card within the last 30 min).
        _leagues_cache = _CACHE.get("leagues") or {}
        def _recently_successful(path: str) -> bool:
            prim = _primary(path)
            ck = float(_checked_at.get(prim) or 0.0)
            if _now - ck > RECENT_SUCCESS_SKIP_S:
                return False
            # "Successful" = has cards in the current cache.  An empty
            # scrape doesn't earn a 30-min skip (we want to re-probe).
            return bool(_leagues_cache.get(prim))

        paths_to_consider = [p for p in all_paths if not _recently_successful(p)]
        skipped_recent = total_paths - len(paths_to_consider)

        # Rule (b)+(c) — "unchecked in this cycle" means `checked_at`
        # is before the cycle anchor.  When the set is empty every
        # league has been visited this cycle, so open a new one.
        def _unchecked_in_cycle(p: str) -> bool:
            prim = _primary(p)
            return float(_checked_at.get(prim) or 0.0) < _cycle_start

        unchecked = [p for p in paths_to_consider if _unchecked_in_cycle(p)]
        if not unchecked:
            _cycle_start = _now
            _CACHE["cycle_started_at"] = _cycle_start
            # 2026-02 (retry-cap) — fresh cycle, every league gets a
            # fresh retry allowance.
            _CACHE["league_retry_count"] = {}
            unchecked = list(paths_to_consider)
            logger.info("[avail] cycle complete — starting new cycle")
        else:
            # 2026-11 (resume fix) — continue with leagues NOT yet tried
            # in this cycle first (in list order), then leagues waiting
            # for a retry (came back empty / timed out / failed).  So a
            # refresh after a timeout picks up from the next league
            # instead of re-walking the ones it just tried.
            # Order = least-recently attempted first (from the per-league
            # progress record); leagues never attempted have time 0.
            _lp = _CACHE.get("league_progress") or {}
            unchecked.sort(key=lambda p: (
                float((_lp.get(_primary(p)) or {}).get("at") or 0.0), p,
            ))

        # 2026-11 (hybrid-sources) — restrict the scrape slice to
        # whitelisted leagues that (i) the /all tab reports as having
        # FixturesCount > 0 AND (ii) the Calendar did NOT already
        # confirm within its 24h window (otherwise Calendar is the
        # authoritative source).  Leagues at retry_count ≥
        # LEAGUE_PRIORITY_RETRY_THRESHOLD are always kept in the slice
        # (priority retry).  Fall back to the unrestricted list if
        # both hybrid sources failed so we never scrape nothing.
        _rc_map = _CACHE.get("league_retry_count") or {}
        all_tab_seen = (_all_stats.get("seen_bw_names") or set()) if isinstance(_all_stats, dict) else set()
        cal_coverage = (_cal_stats.get("coverage") or {}) if isinstance(_cal_stats, dict) else {}

        def _is_whitelisted_and_seen(primary: str) -> bool:
            # Primary keys in _LEAGUE_URL_MAP are lower-case clean
            # names — the same shape capture_all_tab_feed stores.
            return primary.lower() in all_tab_seen

        def _is_calendar_covered(path: str, primary: str) -> bool:
            # 2026-02 (coverage fix) — delegate to the module-level
            # production function so tests and runtime agree on the
            # same decision.  Name-only fallback is removed:
            # unparseable country, missing scope or unproven record
            # all return False (supplementation permitted).
            return is_calendar_covered(path, primary, cal_coverage)

        hybrid_sources_usable = bool(all_tab_seen) and not (_all_stats.get("error") if isinstance(_all_stats, dict) else None)
        if hybrid_sources_usable:
            kept: List[str] = []
            skipped_all_tab = 0
            skipped_calendar = 0
            for p in unchecked:
                prim = _primary(p)
                rc = int(_rc_map.get(prim) or 0)
                if rc >= LEAGUE_PRIORITY_RETRY_THRESHOLD:
                    # Priority retry — always keep.
                    kept.append(p)
                    continue
                if not _is_whitelisted_and_seen(prim):
                    skipped_all_tab += 1
                    continue
                if _is_calendar_covered(p, prim):
                    skipped_calendar += 1
                    continue
                kept.append(p)
            logger.info(
                f"[avail] hybrid filter — kept={len(kept)}/{len(unchecked)} "
                f"skipped_by_all_tab={skipped_all_tab} "
                f"skipped_by_calendar={skipped_calendar}"
            )
            if kept:
                unchecked = kept
            else:
                logger.warning(
                    "[avail] hybrid filter removed every league — "
                    "falling back to unrestricted slice"
                )

        # Priority retry — leagues at retry_count ≥ threshold go first
        # so they get their long-timeout slot before the budget runs out.
        unchecked.sort(key=lambda p: (
            0 if int(_rc_map.get(_primary(p)) or 0) >= LEAGUE_PRIORITY_RETRY_THRESHOLD else 1,
            p,
        ))

        slice_paths = unchecked[:MAX_LEAGUES_PER_PASS]
        start_league = _primary(slice_paths[0]) if slice_paths else None
        _CACHE["pass_start_league"] = start_league
        # Keep rotation_offset / rotation_prev set to the position of the
        # start league in `all_paths` — a few other code paths (dead
        # browser retry, logging) still reference them.
        try:
            start_offset = all_paths.index(slice_paths[0]) if slice_paths else 0
        except ValueError:
            start_offset = 0
        _CACHE["rotation_prev"] = start_offset
        _CACHE["rotation_offset"] = start_offset
        next_offset = (start_offset + len(slice_paths)) % total_paths
        logger.info(
            f"[avail] rotation offset={start_offset}/{total_paths} "
            f"scraping {len(slice_paths)} league(s) this pass "
            f"(cap={MAX_LEAGUES_PER_PASS}, skipped_recent={skipped_recent}, "
            f"start={start_league!r}); next offset={next_offset}"
        )

        # ── Parallel per-league scrape ──────────────────────────
        sem = asyncio.Semaphore(_LEAGUE_SCRAPE_CONCURRENCY)
        _CACHE["pass_dead"] = False
        # Fresh failure set for this pass — pool-shrank guard skips
        # these leagues (their previous fixtures are carried over for
        # up to LEAGUE_STALE_DROP_S = 2 h via the merge below).  The
        # timeout sub-set is used only by the end-of-pass summary log.
        _CACHE["pass_failed_leagues"] = set()
        _CACHE["pass_timeout_leagues"] = set()
        browser_died_in_scrape: Optional[BaseException] = None

        _pass_no = int(_CACHE.get("pass_no") or 0) + 1
        _CACHE["pass_no"] = _pass_no
        # 2026-11 (resume fix) — per-league bookkeeping for this pass.
        #   _not_attempted: never ran (browser already dead) — no retry burnt
        #   _started:       worker began scraping (primary -> path)
        #   _finished:      outcome recorded + saved to Mongo
        _not_attempted: set = set()
        _started: Dict[str, str] = {}
        _finished: set = set()
        # Live view of this pass so refresh_once can still log a summary
        # if the whole session is cancelled mid-pass.
        _CACHE["pass_progress"] = {
            "summary": summary, "new_leagues": new_leagues,
            "not_reached": set(), "pass_no": _pass_no,
            "calendar_stats": _cal_stats, "all_tab_stats": _all_stats,
        }

        def _finish(primary: str, path: str, keys: List[str],
                    cards: List[Dict[str, str]], status: Optional[str] = None) -> None:
            """Record + SAVE one league's outcome the moment it is known,
            so fixtures already collected survive a later timeout / crash."""
            if primary in _finished:
                return
            _finished.add(primary)
            _save_league_progress(
                primary, path, keys, cards, status=status, pass_no=_pass_no,
            )
            summary[primary] = len(cards)
            if cards:
                for k in keys:
                    new_leagues[k] = cards

        async def _worker(path: str, keys: List[str]):
            async with sem:
                primary = keys[0]
                if _CACHE.get("pass_dead"):
                    _not_attempted.add(primary)
                    logger.warning(
                        f"[avail] pass#{_pass_no} league={primary!r} "
                        f"url={_league_url(path)} result=not attempted "
                        f"(browser died) -> NOT checked, retry not counted"
                    )
                    return primary, []
                # 2026-11 (speed) — if a bet placement started mid-pass,
                # yield to it immediately: future leagues in this pass
                # would compete for the single Browserless slot with the
                # live placement. Leftover leagues are picked up on the
                # next 5-min pass; nothing is dropped from the retry queue.
                try:
                    from placement_lock import is_placement_in_progress
                    if is_placement_in_progress():
                        _not_attempted.add(primary)
                        logger.info(
                            f"[avail] pass#{_pass_no} league={primary!r} "
                            "skipped — placement in progress; will re-run next pass"
                        )
                        return primary, []
                except Exception:
                    pass
                _started[primary] = path
                _rc = int((_CACHE.get("league_retry_count") or {}).get(primary) or 0)
                _timeout = (
                    PER_LEAGUE_TIMEOUT_PRIORITY_S
                    if _rc >= LEAGUE_PRIORITY_RETRY_THRESHOLD
                    else PER_LEAGUE_TIMEOUT_S
                )
                try:
                    _, cards = await asyncio.wait_for(
                        _scrape_one_league_with_own_page(
                            context, primary, path
                        ),
                        timeout=_timeout,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        f"parallel scrape {primary} ({_league_url(path)}) timed "
                        f"out after {_timeout}s (retry_count={_rc}) -- skipping"
                    )
                    _mark_pass_failed(primary, timed_out=True)
                    cards = []
                except BrowserDiedError:
                    # Browser died under this league — it is retried by
                    # the relaunch / next pass; don't burn a retry.
                    _started.pop(primary, None)
                    raise
                _finish(primary, path, keys, cards)
                return primary, cards

        tasks = [
            asyncio.create_task(_worker(path, path_to_keys[path]))
            for path in slice_paths
        ]
        # Spec #3 — asyncio.wait with soft budget; cancel the rest and
        # keep whatever already came back.
        try:
            done, pending = await asyncio.wait(
                tasks, timeout=PASS_SOFT_BUDGET_S,
                return_when=asyncio.ALL_COMPLETED,
            )
        except asyncio.CancelledError:
            # 2026-11 (resume fix) — the whole session was cancelled (hard
            # budget / thread watchdog).  Leagues already finished are
            # saved.  Leagues mid-scrape count as timed out (not checked,
            # retried later).  Leagues not yet reached are left untouched
            # so the next refresh starts from them.
            for t in tasks:
                t.cancel()
            for prim, p in list(_started.items()):
                if prim not in _finished:
                    _mark_pass_failed(prim, timed_out=True)
                    _finish(prim, p, path_to_keys.get(p) or [prim], [], status="timeout")
            _nr = [(path_to_keys.get(p) or [""])[0] for p in slice_paths]
            _nr = [x for x in _nr if x and x not in _finished and x not in _not_attempted]
            _CACHE["pass_progress"]["not_reached"] = set(_nr)
            logger.warning(
                f"[avail] pass#{_pass_no} session cancelled mid-pass — "
                f"{len(_finished)} league(s) saved, {len(_nr)} not reached; "
                f"next refresh resumes from {(_nr[0] if _nr else None)!r}"
            )
            raise
        if total_paths > MAX_LEAGUES_PER_PASS:
            # tasks start in slice order, so completed ones form a prefix.
            completed = 0
            for t in tasks:
                if t in done and not t.cancelled():
                    completed += 1
                else:
                    break
            completed = max(1, completed)
            _CACHE["rotation_offset"] = (start_offset + completed) % total_paths
        else:
            _CACHE["rotation_offset"] = 0
        if pending:
            logger.warning(
                f"[avail] soft budget {PASS_SOFT_BUDGET_S}s reached — "
                f"cancelling {len(pending)} unfinished league(s), "
                f"keeping {len(done)} completed"
            )
            _path_of_task = dict(zip(tasks, slice_paths))
            _nr = []
            for t in pending:
                t.cancel()
                _p = _path_of_task[t]
                _ks = path_to_keys.get(_p) or []
                if not _ks:
                    continue
                if _ks[0] in _started:
                    # 2026-11 (retry fix) — cut off mid-scrape by the pass
                    # budget = timed-out attempt (not checked, max 3/cycle).
                    _mark_pass_failed(_ks[0], timed_out=True)
                    _finish(_ks[0], _p, _ks, [], status="timeout")
                else:
                    _nr.append(_ks[0])
            _CACHE["pass_progress"]["not_reached"] = set(_nr)
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True), timeout=15
                )
            except BaseException:
                pass

        for t in done:
            try:
                t.result()
            except BrowserDiedError as e:
                browser_died_in_scrape = e
            except BaseException:
                pass

        if browser_died_in_scrape is not None:
            raise BrowserDiedError(str(browser_died_in_scrape))
    finally:
        try:
            await asyncio.wait_for(browser.close(), timeout=10)
        except BaseException:
            pass
        try:
            await asyncio.wait_for(pw.stop(), timeout=10)
        except BaseException:
            pass

    return summary, new_leagues, discovered


def _log_refresh_summary(summary: Optional[Dict[str, int]], *, outcome: str) -> None:
    """2026-11 — one line per refresh, on EVERY exit path (completed,
    timed out, browser died, crashed): start league, leagues succeeded /
    empty / timed out / failed / not reached, total fixtures found."""
    prog = _CACHE.get("pass_progress") or {}
    if summary is None:
        summary = prog.get("summary") or {}
    failed_set = set(_CACHE.get("pass_failed_leagues") or set())
    timeout_set = set(_CACHE.get("pass_timeout_leagues") or set())
    succeeded = sum(1 for lg, c in summary.items() if c > 0)
    empty = sum(1 for lg, c in summary.items() if c == 0 and lg not in failed_set)
    timed_out = len(timeout_set)
    failed = len(failed_set - timeout_set)
    fixtures = sum(int(c) for c in summary.values())
    not_reached = len(prog.get("not_reached") or ())
    cache_total = sum(len(v) for v in (_CACHE.get("leagues") or {}).values())
    cal = prog.get("calendar_stats") or {}
    alltab = prog.get("all_tab_stats") or {}
    logger.info(
        f"[avail] refresh summary — pass#{prog.get('pass_no', '?')} "
        f"outcome={outcome} start={_CACHE.get('pass_start_league') or '(none)'!r} "
        f"discovered={int(_CACHE.get('last_discovered_count') or 0)} "
        f"succeeded={succeeded} empty={empty} timed_out={timed_out} "
        f"failed={failed} not_reached={not_reached} "
        f"fixtures={fixtures} cache_total={cache_total} "
        f"calendar={cal.get('whitelisted_event_count', 0)}m/"
        f"{cal.get('league_count', 0)}L "
        f"(filtered_out={cal.get('filtered_out_event_count', 0)}) "
        f"all_tab={alltab.get('seen_league_count', 0)}L "
        f"(filtered_out={alltab.get('filtered_out_league_count', 0)})"
    )


async def refresh_once() -> Dict[str, Any]:
    """Perform a single refresh pass across every mapped league.  Safe
    to call directly (e.g. from a cache-warming endpoint).  Returns a
    summary dict of {league: card_count}.

    2026-11 reliability spec implementation:
    - #1: probe + one browser relaunch retry if the browser is dead
    - #3: asyncio.wait with 200 s soft budget; cancel + keep partial
    - #4: ≤30 leagues per pass with rotating start
    - #5: merge into previous cache, drop leagues not seen in 2 h,
          never save a 0-fixture pass
    - #7: ``[avail] leader=True pod=<hostname>`` at start
    """
    if _CACHE["refreshing"]:
        logger.info("availability refresh already in progress — skipping")
        return {"skipped": True}
    _CACHE["refreshing"] = True
    _CACHE["pass_dead"] = False
    t0 = time.monotonic()
    summary: Dict[str, int] = {}
    new_leagues: Dict[str, List[Dict[str, str]]] = {}
    discovered: Dict[str, str] = {}

    # Spec #7 — start-of-pass log line.
    try:
        from leader_lease import is_leader_sync
        leader = bool(is_leader_sync())
    except Exception:
        leader = True
    import socket as _socket
    try:
        hostname = _socket.gethostname()
    except Exception:
        hostname = "unknown"
    logger.info(f"[avail] leader={leader} pod={hostname}")
    # 2026-11 (resume fix) — fixtures are now merged into the cache
    # league-by-league DURING the pass, so snapshot the pre-pass view
    # here for the pool-shrank guard's baseline (behaviour unchanged).
    _prev_leagues_snapshot = dict(_CACHE.get("leagues") or {})
    _prev_ts_snapshot = dict(_CACHE.get("league_updated_at") or {})
    _CACHE["pass_progress"] = {}
    _CACHE["pass_start_league"] = None
    _CACHE["pass_failed_leagues"] = set()
    _CACHE["pass_timeout_leagues"] = set()

    try:
        attempts = 0
        last_dead_error: Optional[BrowserDiedError] = None
        while attempts < 2:
            attempts += 1
            try:
                summary, new_leagues, discovered = await _run_pass()
                break
            except BrowserDiedError as bde:
                last_dead_error = bde
                if attempts == 1:
                    logger.warning(
                        f"[avail] browser died on first attempt "
                        f"({bde}); relaunching once with a fresh browser"
                    )
                    continue
                _CACHE["last_error"] = "browser died"
                _log_refresh_summary(None, outcome="browser died")
                dt = time.monotonic() - t0
                logger.warning(
                    f"availability refresh FAILED after {attempts} attempt(s) "
                    f"in {dt:.1f}s — browser died, previous cache preserved"
                )
                return {
                    "aborted": True,
                    "reason": "browser_died",
                    "attempts": attempts,
                    "error": str(bde),
                }
        else:
            if last_dead_error is not None:
                _CACHE["last_error"] = "browser died"
                logger.warning(
                    "availability refresh FAILED — browser died, "
                    "previous cache preserved"
                )
                return {"aborted": True, "reason": "browser_died"}

        # Spec #5 — never save a 0-fixture pass.
        new_count = sum(len(v) for v in new_leagues.values())
        prev_count = sum(len(v) for v in _CACHE["leagues"].values())
        # Ticket 298874 — keep the pre-merge view for the guard's fresh
        # baseline (the merge below rebinds both dicts, so these stay intact).
        prev_leagues = _prev_leagues_snapshot
        prev_ts = _prev_ts_snapshot

        # 2026-11 (hybrid-sources) — merge Calendar events (Source A)
        # into the per-league scraper's new_leagues before the cache
        # write.  Calendar is authoritative for kickoffs < 24h away
        # when the per-league scraper either didn't run (hybrid filter
        # skipped it) or produced zero cards for that league.
        #
        # 2026-02 (scoped-identity fix) — Preserve the FULL
        # ``(country_key, league_key)`` identity through storage via
        # :func:`identity_cache_key` (versioned string form that Mongo
        # can also accept as a dict key).  Previously the key was
        # flattened to ``betway_name.lower()`` which collapsed
        # Italy/Serie A and Brazil/Serie A into a single bucket and
        # erased the country distinction.  Fixtures are deduplicated
        # purely by authoritative ``betway_event_id`` — never by team
        # names alone — so legitimate repeat fixtures across windows
        # survive and genuine duplicates merge correctly.
        cal_stats = (_CACHE.get("pass_progress") or {}).get("calendar_stats") or {}
        calendar_added_leagues = 0
        calendar_added_events = 0
        if isinstance(cal_stats, dict):
            for scoped_key, cards in (cal_stats.get("events_by_league") or {}).items():
                if not cards:
                    continue
                # Compute composite identity key preserving country +
                # league distinction.  Accept both tuple keys (new
                # format) and legacy string keys (old snapshots).
                cache_key = _scoped_cache_key_from_scoped(scoped_key, cards)
                if not cache_key:
                    continue
                existing = new_leagues.get(cache_key) or []
                if not existing:
                    new_leagues[cache_key] = list(cards)
                    summary[cache_key] = len(cards)
                    calendar_added_leagues += 1
                    calendar_added_events += len(cards)
                else:
                    # Dedupe by authoritative Betway event ID only.
                    # Team-name dedupe is explicitly rejected because
                    # two matches with identical team labels (e.g.
                    # reverse fixtures, re-schedules) are DIFFERENT
                    # authoritative events and must both survive.
                    seen_ids = {
                        c.get("betway_event_id") for c in existing
                        if c.get("betway_event_id") is not None
                    }
                    new_cards = []
                    for c in cards:
                        eid = c.get("betway_event_id")
                        if eid is not None and eid in seen_ids:
                            continue
                        new_cards.append(c)
                        if eid is not None:
                            seen_ids.add(eid)
                    if new_cards:
                        new_leagues[cache_key] = existing + new_cards
                        summary[cache_key] = len(new_leagues[cache_key])
                        calendar_added_events += len(new_cards)
        if calendar_added_events:
            logger.info(
                f"[avail] hybrid merge — Calendar added "
                f"{calendar_added_events} fixture(s) across "
                f"{calendar_added_leagues} league(s) not covered by per-league scrape"
            )
        new_count = sum(len(v) for v in new_leagues.values())

        _log_refresh_summary(summary, outcome="completed")

        if new_count == 0:
            # Total failure (proxy outage etc.) — don't let rotation skip
            # the 30 leagues we just failed to read; retry the same slice.
            if _CACHE.get("rotation_prev") is not None:
                _CACHE["rotation_offset"] = _CACHE["rotation_prev"]
            logger.warning(
                f"availability refresh produced 0 fixtures — NOT updating "
                f"cache timestamp (previous snapshot preserved, "
                f"{prev_count} fixtures)"
            )
            dt = time.monotonic() - t0
            logger.warning(
                f"availability refresh FAILED in {dt:.1f}s — "
                f"0 fixtures across {len(summary)} league(s) scraped"
            )
            return summary

        # Spec #5 — merge new leagues into previous cache, dropping
        # leagues not seen in LEAGUE_STALE_DROP_S (= 2 h).
        now = time.time()
        merged: Dict[str, List[Dict[str, str]]] = {}
        league_ts = dict(_CACHE.get("league_updated_at") or {})
        for name, cards in (_CACHE.get("leagues") or {}).items():
            ts = float(league_ts.get(name) or 0)
            if now - ts <= LEAGUE_STALE_DROP_S:
                merged[name] = cards
        for name, cards in new_leagues.items():
            merged[name] = cards
            league_ts[name] = now
        _CACHE["leagues"] = merged
        _CACHE["league_updated_at"] = league_ts
        _CACHE["updated_at"] = now
        await _persist_cache()

        # 2026-11 (hybrid-sources) — stamp `last_seen_at` for every
        # whitelisted (country, league) pair confirmed via the /all tab
        # (FixturesCount > 0), even if the per-league scraper didn't
        # run for it this pass.  Calendar-confirmed leagues are handled
        # by the fixture-based stamping below (new_leagues merge).
        try:
            alltab_stats = (_CACHE.get("pass_progress") or {}).get("all_tab_stats") or {}
            seen_pairs = alltab_stats.get("seen_pairs") or set()
            if seen_pairs and _db is not None:
                import betway_league_last_seen as _lls_alltab
                # Rehydrate display-case names from the whitelist rather
                # than the lower-case bw_name_lower the capture stores.
                from betway_supported_leagues import _load_whitelist as _wl_load_a
                # Ticket 303120 — whitelist read and last-seen write
                # both run on the Motor loop.  The write is scheduled
                # with _schedule_db_write so its future is drained
                # before the refresh exits.
                _wl_a = await _db_call(_wl_load_a(_db))
                _by_country_a = _wl_a.get("by_country") or {}
                _intl_a = _wl_a.get("intl") or {}
                _pairs_out: List[Tuple[str, str]] = []
                for (ck, bw_lower) in seen_pairs:
                    _row = _by_country_a.get((ck, bw_lower)) or _intl_a.get(bw_lower)
                    if _row is None:
                        continue
                    _pairs_out.append(
                        (_row.get("country") or "", _row.get("betway_name") or "")
                    )
                if _pairs_out:
                    try:
                        _schedule_db_write(_lls_alltab.touch_many(
                            _db, _pairs_out, source="availability_all_tab"))
                        logger.info(
                            f"availability: queued {len(_pairs_out)} league(s) "
                            f"last-seen stamps from /all tab (FixturesCount>0) "
                            f"— will be drained before refresh exits"
                        )
                    except Exception as _lls_a_err:
                        logger.warning(
                            f"availability: /all tab last_seen schedule failed: {_lls_a_err}"
                        )
        except Exception as _alltab_err:
            logger.warning(
                f"availability: /all tab last_seen stamping failed: {_alltab_err}"
            )

        # Stamp `last_seen_at` for every league Betway's menu
        # discovery returned (feeds supported_leagues 48h guard).
        try:
            if discovered and _db is not None:
                import re as _re
                import betway_league_last_seen as _lls
                # 2026-11 (last_seen key fix) — Betway's own menu link text
                # ends in "Betting" (e.g. "Premier League Betting"), which is
                # not part of the league's name and was never stripped before
                # being stored. That suffix made every normalized key here
                # permanently mismatch betway_supported_leagues' clean-name
                # keys, so the 48h "seen" guard rejected every league —
                # including ones correctly on the whitelist and actively
                # confirmed by this very refresh.
                _BETTING_SUFFIX_RE = _re.compile(r"\s+betting$", _re.IGNORECASE)
                # 2026-02 (country-collision fix) — Prefer the SCOPED
                # discovery list so England, Nigeria and Ukraine
                # Premier League each get their own last-seen row
                # (they share anchor text and were collapsed by the
                # flat ``discovered`` map).  Country is passed as the
                # display-case name so ``touch_many`` routes through
                # the shared ``country_match_key`` and lands on the
                # same bucket ``verdict()`` queries from — the same
                # normalisation used by this ledger's lookup index.
                pairs: List[Tuple[str, str]] = []
                scoped_disc = _CACHE.get("discovered_scoped") or []
                if scoped_disc:
                    _seen_pair: set = set()
                    for country_display, league_display, _path in scoped_disc:
                        league_name = _BETTING_SUFFIX_RE.sub(
                            "", (league_display or "")
                        ).strip() or (league_display or "")
                        if not league_name:
                            continue
                        _pk = ((country_display or "").lower(), league_name.lower())
                        if _pk in _seen_pair:
                            continue
                        _seen_pair.add(_pk)
                        pairs.append((country_display or "", league_name))
                else:
                    # Legacy fallback — only reached when the hub returned
                    # the old flat shape (shouldn't happen post-fix but
                    # keeps us safe against partial reloads).
                    for key, path in discovered.items():
                        m = _re.search(r"/grp/soccer/([^/?#]+)/([^/?#]+)", path or "")
                        if not m:
                            continue
                        country_slug, _league_slug = m.group(1), m.group(2)
                        try:
                            from betway_catalog_sync import (
                                _country_from_slug as _csf,
                            )
                            country_display = _csf(country_slug)
                        except Exception:
                            country_display = country_slug
                        league_name = _BETTING_SUFFIX_RE.sub("", key).strip() or key
                        pairs.append((country_display, league_name))
                if pairs:
                    # Ticket 303120 — single path: schedule the write
                    # on Motor's loop and let `_drain_pending_db_writes`
                    # block the refresh exit until it's acknowledged.
                    try:
                        _schedule_db_write(_lls.touch_many(
                            _db, pairs, source="availability_refresh"))
                    except Exception as _sd_err:
                        logger.warning(
                            f"availability: discovery last_seen schedule "
                            f"failed: {_sd_err}"
                        )
        except Exception as _lls_err:
            logger.warning(f"availability: last_seen stamping failed: {_lls_err}")

        # 2026-11 (fixture-based last_seen) — Soccer-menu discovery only
        # returns a handful of leagues (some sessions as few as 4) which
        # left Serie A, Bundesliga, Eredivisie, MLS etc. unseen even
        # though this very refresh had just pulled fixtures from them.
        # Any league whose per-league scrape returned ≥1 fixture is by
        # definition live on Betway right now, so stamp it as seen using
        # the exact (country, betway_name) the whitelist uses — that's
        # what verdict() reads with.
        try:
            if new_leagues and _db is not None:
                import betway_league_last_seen as _lls_fx
                try:
                    from betway_supported_leagues import (
                        _load_whitelist as _wl_load,
                        _key as _wl_key,
                        _country_key as _wl_country_key,
                    )
                except Exception:
                    _wl_load = None  # type: ignore
                    _wl_key = None   # type: ignore
                    _wl_country_key = None  # type: ignore

                wl_by_country: Dict[Tuple[str, str], Dict[str, Any]] = {}
                wl_intl: Dict[str, Dict[str, Any]] = {}
                if _wl_load is not None:
                    try:
                        # Ticket 303120 — whitelist read on Motor's loop.
                        _wl = await _db_call(_wl_load(_db))
                        wl_by_country = _wl.get("by_country") or {}
                        wl_intl = _wl.get("intl") or {}
                    except Exception as _wlerr:
                        logger.debug(
                            f"availability: whitelist load for fixture "
                            f"last_seen failed: {_wlerr}"
                        )

                import re as _re2
                _BETTING_SUFFIX_RE2 = _re2.compile(r"\s+betting$", _re2.IGNORECASE)
                # Keys in new_leagues may come from EITHER the hard-
                # coded ``_LEAGUE_URL_MAP`` (seed) OR Betway's own
                # menu (``discovered``).  Check both so the country
                # slug is always resolvable.
                _path_lookup: Dict[str, str] = {}
                try:
                    _path_lookup.update(_LEAGUE_URL_MAP)
                except Exception:
                    pass
                try:
                    _path_lookup.update(discovered or {})
                except Exception:
                    pass

                fx_pairs: List[Tuple[str, str]] = []
                # Dedupe per (country_norm, name_norm) so a league aliased
                # to several URL-map keys doesn't trigger N redundant
                # upserts.
                seen_keys: set = set()
                for _league_key, _cards in (new_leagues or {}).items():
                    if not _cards:
                        continue
                    # 2026-02 (scoped-identity fix) — Calendar-source
                    # cards land under composite identity keys like
                    # ``"v1::d::italy::seriea"``.  For last-seen
                    # stamping we lift the country + league display
                    # names off the first card's metadata so the
                    # ledger still gets the Betway-faithful strings.
                    _first = _cards[0] if isinstance(_cards[0], dict) else {}
                    _is_scoped = isinstance(_league_key, str) and _league_key.startswith("v")
                    try:
                        from betway_league_identity import parse_cache_key as _parse_ck
                    except Exception:
                        _parse_ck = None  # type: ignore
                    if _is_scoped and _parse_ck is not None and _parse_ck(_league_key):
                        _bw_country = _first.get("betway_country") or ""
                        _bw_league = _first.get("betway_league") or ""
                        _clean = _BETTING_SUFFIX_RE2.sub(
                            "", _bw_league
                        ).strip() or _bw_league
                        _country_slug = ""
                    else:
                        _clean = _BETTING_SUFFIX_RE2.sub(
                            "", _league_key
                        ).strip() or _league_key
                        _path = _path_lookup.get(_league_key) or ""
                        _m = _re2.search(r"/grp/soccer/([^/?#]+)/", _path or "")
                        _country_slug = _m.group(1) if _m else ""
                        _bw_country = ""

                    _row = None
                    if _wl_key is not None and _wl_country_key is not None:
                        _nk = _wl_key(_clean)
                        _ck_path = ""
                        if _is_scoped and _bw_country:
                            _ck_path = _wl_country_key(_bw_country)
                        if not _ck_path:
                            _ck_path = _wl_country_key(_country_slug.replace("-", " "))
                        if _ck_path and _nk:
                            _row = wl_by_country.get((_ck_path, _nk))
                        # Intl fallback — Champions League etc. don't
                        # have a country on the whitelist.
                        if _row is None and _nk and _nk in wl_intl:
                            _row = wl_intl[_nk]

                    if _row is not None:
                        _country_out = _row.get("country") or ""
                        _bname = _row.get("betway_name") or _clean
                        # Stamp the betway_name AND every app_alias so
                        # any provider-side alias (API-Sports often
                        # sends "Jupiler Pro League" where Betway lists
                        # "Pro League") still resolves via the 48h
                        # seen-guard.
                        _candidates: List[str] = [_bname]
                        for _al in (_row.get("app_aliases") or []):
                            if _al and _al not in _candidates:
                                _candidates.append(_al)
                        for _nm_out in _candidates:
                            _dk = (
                                _lls_fx._country_norm(_country_out),
                                _lls_fx._norm(_nm_out),
                            )
                            if not _dk[1] or _dk in seen_keys:
                                continue
                            seen_keys.add(_dk)
                            fx_pairs.append((_country_out, _nm_out))
                        continue
                    else:
                        # Fallback — league not on whitelist (e.g. a new
                        # extension not yet mapped).  Still stamp seen
                        # using URL-slug country so the catalog-sync /
                        # admin page shows it under the right header.
                        if _is_scoped and _bw_country:
                            _country_out = _bw_country
                        else:
                            _country_out = (
                                _country_slug.replace("-", " ")
                                if _country_slug else ""
                            )
                        _name_out = _clean

                    # Dedupe on normalized keys (what we'd actually write)
                    _dk = (
                        _lls_fx._country_norm(_country_out),
                        _lls_fx._norm(_name_out),
                    )
                    if not _dk[1] or _dk in seen_keys:
                        continue
                    seen_keys.add(_dk)
                    fx_pairs.append((_country_out, _name_out))

                if fx_pairs:
                    try:
                        # Ticket 303120 — schedule on Motor's loop so
                        # we can await the batch via
                        # _drain_pending_db_writes at refresh exit.
                        _schedule_db_write(_lls_fx.touch_many(
                            _db, fx_pairs, source="availability_fixtures"))
                        logger.info(
                            f"availability: queued {len(fx_pairs)} league(s) "
                            f"last-seen stamps from fixture scrape "
                            f"— will be drained before refresh exits"
                        )
                    except Exception as _sched_err:
                        logger.warning(
                            f"availability: fixture last_seen schedule "
                            f"failed: {_sched_err}"
                        )
        except Exception as _lls_fx_err:
            logger.warning(
                f"availability: fixture-based last_seen stamping "
                f"failed: {_lls_fx_err}"
            )

        _CACHE["last_error"] = None
        dt = time.monotonic() - t0
        total_new = sum(summary.values())
        total_cached = sum(len(v) for v in _CACHE["leagues"].values())
        logger.info(
            f"availability refresh OK in {dt:.1f}s — scraped {total_new} "
            f"fixtures across {len(summary)} league(s); merged cache "
            f"total: {total_cached} fixtures across "
            f"{len(_CACHE['leagues'])} league(s)"
        )
        empty_leagues = [name for name, cnt in summary.items() if cnt == 0]
        if empty_leagues:
            logger.warning(
                f"availability refresh: {len(empty_leagues)}/{len(summary)} "
                f"league(s) returned 0 fixtures: "
                f"{empty_leagues[:10]}{'…' if len(empty_leagues) > 10 else ''}"
            )

        # 2026-11 (autopilot safeguard) — Flag the refresh as DEGRADED
        # when the pool shrank so much (from the prior cache or in
        # absolute terms) that any grown parlay would be forced to
        # lean on a tiny sample.  The autopilot tick reads this flag
        # at the top of each run and pauses with a clear warning
        # instead of quietly running on an impoverished pool.
        _CACHE["degraded"] = False
        _CACHE["degraded_reason"] = None
        _CACHE["degraded_at"] = None
        new_total = sum(len(v) for v in merged.values())
        # Ticket 298874 — fresh-baseline comparison: leagues scraped this
        # pass that had fresh cards before, and what they returned now.
        # 2026-02 (ticket #failed-league exclusion + kickoff-passed filter)
        #   • Leagues that failed this pass (timeout, goto, JS probe,
        #     browser-generic exception, soft-budget cancellation) are
        #     EXCLUDED from the comparison — their previous fixtures are
        #     already carried over for up to LEAGUE_STALE_DROP_S (2 h) via
        #     the merge above, so treating them as "0 scraped now" would
        #     wrongly flag the pool as shrunk.
        #   • Fixtures whose kickoff has already passed are IGNORED on
        #     both sides of the comparison, so a league that emptied
        #     only because its games went live doesn't look like a drop.
        _fresh_prev = 0
        _fresh_now = 0
        _failed = _CACHE.get("pass_failed_leagues") or set()
        for _lg, _cnt in summary.items():
            if _lg in _failed:
                continue
            _prev_cards = prev_leagues.get(_lg) or []
            if not _prev_cards:
                continue
            if now - float(prev_ts.get(_lg) or 0) > _FRESH_BASELINE_S:
                continue  # carried-over / restored data, not a real baseline
            _pc_future = _future_fixture_count(_prev_cards, now)
            if _pc_future <= 0:
                continue  # everything in the prior sample has kicked off
            _new_cards = new_leagues.get(_lg) or []
            _cn_future = _future_fixture_count(_new_cards, now)
            _fresh_prev += _pc_future
            _fresh_now += _cn_future
        if new_total < _MIN_HEALTHY_FIXTURES:
            _CACHE["degraded"] = True
            _CACHE["degraded_reason"] = (
                f"only {new_total} fixtures across {len(merged)} leagues "
                f"after refresh (minimum healthy = {_MIN_HEALTHY_FIXTURES}); "
                f"Betway page layout likely changed"
            )
            _CACHE["degraded_at"] = now
            logger.warning(f"[avail] DEGRADED: {_CACHE['degraded_reason']}")
        elif _fresh_prev >= _MIN_FRESH_BASELINE and (
            (_fresh_prev - _fresh_now) / max(1, _fresh_prev) >= _DEGRADED_DROP_FRAC
        ):
            drop_pct = (_fresh_prev - _fresh_now) / max(1, _fresh_prev) * 100.0
            _CACHE["degraded"] = True
            _CACHE["degraded_reason"] = (
                f"pool shrank {drop_pct:.0f}% ({_fresh_prev} → {_fresh_now}) "
                f"across leagues re-scraped this refresh; "
                f"Betway page layout may have changed"
            )
            _CACHE["degraded_at"] = now
            logger.warning(f"[avail] DEGRADED: {_CACHE['degraded_reason']}")
    except asyncio.CancelledError:
        # Session hit the hard time budget — progress up to here is
        # already saved league-by-league; log what this refresh did.
        _CACHE["last_error"] = "refresh session timed out (cancelled)"
        _log_refresh_summary(None, outcome="session timed out")
        raise
    except Exception as e:
        _CACHE["last_error"] = str(e)
        _log_refresh_summary(None, outcome=f"failed: {e}")
        logger.exception("availability refresh FAILED (uncaught)")
    finally:
        _CACHE["refreshing"] = False
        _CACHE["pass_dead"] = False
    return summary


_REFRESH_HARD_BUDGET_S = 420  # spec #6 — covers discovery (<=90 s) + 270 s soft budget + teardown slack


def _refresh_thread_body(reason: str = "scheduled") -> None:
    """Run ONE refresh in the calling (background) thread with its own
    asyncio loop, so Playwright never runs on the main FastAPI loop and
    can't block API requests or /api/healthz.

    Ticket 288530 — hard budget below the watchdog.  On timeout the
    cancellation runs refresh_once's `finally`, which closes the remote
    browser, so an abandoned pass can't keep holding a Browserless slot.
    Progress made before the timeout is already saved league-by-league.

    Ticket 303120 — DB writes scheduled during the pass (last-seen
    stamps for discovery, /all tab, and fixture scrape) are routed
    onto Motor's loop via ``_schedule_db_write`` and drained via
    ``_drain_pending_db_writes`` here before the thread exits, so the
    supported-leagues cache invalidation that follows observes the
    fresh writes.
    """
    t_begin = time.time()
    logger.info(
        f"[avail] BEGIN pass at {datetime.now(timezone.utc).isoformat()} "
        f"(trigger={reason}) — running in background thread "
        f"{__import__('threading').current_thread().name!r} with own asyncio loop"
    )

    async def _run_and_drain():
        try:
            await asyncio.wait_for(refresh_once(), timeout=_REFRESH_HARD_BUDGET_S)
        finally:
            # Always drain even on timeout/crash so writes that
            # already made it onto the main loop land before we exit.
            try:
                drain_report = await _drain_pending_db_writes(timeout=30.0)
                if drain_report["total"]:
                    logger.info(
                        f"[avail] drained {drain_report['ok']}/"
                        f"{drain_report['total']} pending DB writes "
                        f"(failed={drain_report['failed']})"
                    )
            except Exception as _drain_err:
                logger.warning(
                    f"[avail] pending DB write drain failed: {_drain_err}"
                )

    try:
        asyncio.run(_run_and_drain())
    except asyncio.TimeoutError:
        logger.warning(
            f"availability refresh exceeded {_REFRESH_HARD_BUDGET_S}s — "
            "cancelled and remote browser closed (progress so far is saved; "
            "next refresh resumes from the next unchecked league)"
        )
    except Exception:
        logger.exception("refresh thread crashed")
    finally:
        # Invalidate the supported-leagues cache AFTER writes have
        # been drained so the next consumer sees the fresh
        # aliases/last-seen rows this refresh just wrote.
        try:
            _invalidate_supported_leagues_cache()
        except Exception as _inv_err:
            logger.warning(
                f"[avail] cache invalidation after refresh failed: {_inv_err}"
            )
        elapsed = int((time.time() - t_begin) * 1000)
        _lg = _CACHE.get("leagues", {}) or {}
        logger.info(
            f"[avail] END pass at {datetime.now(timezone.utc).isoformat()} "
            f"— elapsed {elapsed} ms; cache now holds "
            f"{len(_lg)} leagues / {sum(len(v) for v in _lg.values())} fixtures"
        )


def trigger_background_refresh(reason: str = "manual") -> Dict[str, Any]:
    """2026-11 — start a refresh in a background thread and return
    immediately.  Used by the manual-refresh route and the startup
    prewarm so neither ever runs the scraper on the API's event loop."""
    import threading
    if _CACHE.get("refreshing"):
        return {"queued": False, "reason": "already_refreshing"}
    try:
        from placement_lock import is_placement_in_progress
        if is_placement_in_progress():
            return {"queued": False, "reason": "placement_in_progress"}
    except Exception:
        pass
    t = threading.Thread(
        target=_refresh_thread_body, args=(reason,),
        daemon=True, name=f"betway-refresh-{reason}",
    )
    t.start()
    return {"queued": True, "thread": t.name}


async def _refresh_loop():
    """Background task — runs forever, refreshing every REFRESH_INTERVAL_S.
    Each refresh iteration runs in a separate THREAD with its own
    asyncio loop so Playwright's heavy `page.goto` calls can't starve
    the main FastAPI event loop.

    Iter 115 — Adaptive backoff: when 3 refresh passes in a row return
    0 fixtures (typical signal that the production network can't reach
    betway.com), the next refresh is delayed to 60 min instead of 5
    min.  Eliminates log spam in environments where Betway is firewall-
    blocked.  Resets the counter as soon as a refresh succeeds.

    2026-11 reliability — skips the pass entirely while a betslip
    placement is in progress so we never double-book the single
    Browserless slot.
    """
    import threading
    from placement_lock import is_placement_in_progress
    try:
        from leader_lease import is_leader_sync
    except Exception:  # pragma: no cover
        def is_leader_sync() -> bool:  # type: ignore
            return True

    consecutive_empty = 0
    # 2026-02 (deploy-cache-empty fix) — flag the first iteration so the
    # log makes it obvious that the loop runs a refresh immediately on
    # startup rather than waiting for the 5-min cadence.
    first_iteration = True

    while True:
        # 2026-11 — only the leader runs the refresh.  Follower replicas
        # read the persisted cache from Mongo; running the refresh from
        # both replicas doubles the Betway outbound rate and can trip
        # their anti-bot defences.
        if not is_leader_sync():
            await asyncio.sleep(60)
            continue
        # Never run a refresh while a bet is being placed — the refresh
        # would fight the placement for the single Browserless slot and
        # blow its 225 s budget while waiting on `page.goto`.  Try again
        # in 30 s; the next placement call will release the lock long
        # before the normal 5-min cadence kicks in.
        if is_placement_in_progress():
            logger.info(
                "availability refresh skipped — a betslip placement is in "
                "progress; retrying in 30 s"
            )
            await asyncio.sleep(30)
            continue

        t = threading.Thread(
            target=_refresh_thread_body, args=("scheduled",),
            daemon=True, name="betway-refresh",
        )
        if first_iteration:
            logger.info(
                "[avail] startup — running immediate refresh (will not "
                "wait for the 5-min cadence)"
            )
            first_iteration = False
        t.start()
        deadline = time.time() + _REFRESH_HARD_BUDGET_S + 15  # spec #6 — 300 s hard + 15 s grace
        while t.is_alive() and time.time() < deadline:
            await asyncio.sleep(1)
        if t.is_alive():
            # Iter 93 — Previously this just logged and moved on, leaving
            # the orphaned thread's refresh_once() still running with
            # _CACHE["refreshing"] stuck True forever — every later
            # refresh (scheduled or manual) then saw the lock held and
            # silently skipped, so the availability cache (and anything
            # gated on it, like auto-bet placement) went stale/empty
            # permanently until the pod restarted. The thread itself
            # can't be killed cleanly, but the lock it's holding can be
            # force-released so the NEXT scheduled pass gets a fresh
            # browser instead of being blocked by a dead one forever.
            logger.warning(
                f"refresh thread exceeded {_REFRESH_HARD_BUDGET_S}s — "
                "force-releasing the refreshing lock so future refreshes "
                "aren't blocked by this orphaned thread"
            )
            _CACHE["refreshing"] = False
            _CACHE["last_error"] = f"refresh thread exceeded {_REFRESH_HARD_BUDGET_S}s watchdog — lock force-released"
        # Adaptive backoff after consecutive empty refreshes.
        # Spec #6 — pause for 15 min (not 60) after 3 empties.
        total = sum(len(v) for v in _CACHE.get("leagues", {}).values())
        if total == 0:
            consecutive_empty += 1
        else:
            consecutive_empty = 0
        sleep_for = REFRESH_INTERVAL_S
        if consecutive_empty >= 3:
            sleep_for = max(REFRESH_INTERVAL_S, EMPTY_BACKOFF_SLEEP_S)
            logger.warning(
                f"availability refresh: {consecutive_empty} consecutive empty "
                f"passes — backing off to {sleep_for}s "
                f"(likely network-blocked from Betway)"
            )
        await asyncio.sleep(sleep_for)


def start_background_refresh():
    """Kick off the periodic refresh.  Idempotent — safe to call from
    multiple FastAPI startup handlers."""
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    if getattr(start_background_refresh, "_started", False):
        return
    start_background_refresh._started = True
    loop.create_task(_refresh_loop())
    logger.info("Betway availability refresh loop started (5-min cadence)")


def _country_scoped_league_key(
    league_name: Optional[str], country: Optional[str]
) -> Optional[str]:
    """When both `league_name` and `country` are known, return the
    normalized cache key that corresponds to the correct country-scoped
    Betway URL.  Handles the "Brazil Serie A is not Italy Serie A" case
    by going through `_league_url_path(..., country=...)` to pick the
    right URL and then reverse-looking-up which `_LEAGUE_URL_MAP` key
    owns that URL."""
    if not league_name:
        return None
    from betway_automation import _league_url_path, _LEAGUE_URL_MAP
    scoped_path = _league_url_path(league_name, country=country)
    if not scoped_path:
        return None
    # Reverse lookup: find the first _LEAGUE_URL_MAP key whose URL
    # equals `scoped_path` — the cache is populated under that key.
    for key, path in _LEAGUE_URL_MAP.items():
        if path == scoped_path:
            return key
    return None


def _scoped_identity_cache_key(
    league_name: Optional[str], country: Optional[str]
) -> Optional[str]:
    """2026-02 (scoped-identity fix) — Return the stable composite
    identity cache key (``v{N}::{d|i}::{country_key}::{league_key}``)
    for lookups when both the league and country are known.

    Mirrors :func:`betway_league_identity.identity_cache_key` so that
    writes done by the calendar merge and reads done by
    ``is_match_available`` / ``get_match_href`` land on the same bucket
    even when Italy's and Brazil's "Serie A" share display names.

    Returns ``None`` when either input is missing so the caller can
    fall through to legacy name/path-based lookup.
    """
    if not league_name:
        return None
    try:
        from betway_league_identity import (
            country_match_key, league_match_key,
            is_international_country, identity_cache_key,
        )
    except Exception:
        return None
    lk = league_match_key(league_name)
    if not lk:
        return None
    intl = is_international_country(country) if country else False
    ck = country_match_key(country) if country and not intl else ""
    if intl:
        # International competitions collapse to ("", league_key) so a
        # confederation competition doesn't inherit another country's
        # bucket (mirrors the capture-side rule in calendar_feed).
        ck = ""
    return identity_cache_key(
        country_key=ck, league_key=lk, international=intl,
    )


def _scoped_cache_key_from_scoped(
    scoped_key: Any, cards: List[Dict[str, Any]]
) -> Optional[str]:
    """2026-02 (scoped-identity fix) — Convert a calendar-source
    scoped key (a ``(country_key, league_key)`` tuple or legacy
    ``betway_name.lower()`` string) into the composite identity cache
    key used by :data:`_CACHE["leagues"]`.

    * Tuple keys use :func:`identity_cache_key` so Italy/Serie A and
      Brazil/Serie A never collide.  A blank country_key means the
      event lives in an international bucket (UEFA / FIFA / CONMEBOL
      competitions).
    * Legacy string keys resolve to ``country=`` taken from the first
      card's ``betway_country`` metadata when available — this keeps
      restored snapshots from flattening on reload.
    * Returns ``None`` only when every attempt yields an empty
      league_key (nothing to key on).
    """
    try:
        from betway_league_identity import (
            country_match_key, league_match_key,
            is_international_country, identity_cache_key,
        )
    except Exception:
        return None

    first = (cards[0] if cards else {}) or {}
    if isinstance(scoped_key, tuple) and len(scoped_key) == 2:
        ck, lk = scoped_key
        ck = str(ck or "")
        lk = str(lk or "")
        if not lk:
            lk = league_match_key(
                first.get("betway_league") or first.get("league") or ""
            )
        intl = not bool(ck)
        if intl and first.get("betway_country"):
            # If the card carries a real country string yet the scoped
            # key stripped it (shouldn't happen for domestic), treat
            # as domestic so disambiguation still works.
            resolved_ck = country_match_key(first.get("betway_country"))
            if resolved_ck and not is_international_country(
                first.get("betway_country")
            ):
                ck, intl = resolved_ck, False
        if not lk:
            return None
        return identity_cache_key(
            country_key=ck, league_key=lk, international=intl,
        )

    # Legacy string key: pull country metadata off the first card.
    country = first.get("betway_country")
    league = first.get("betway_league") or str(scoped_key or "")
    return _scoped_identity_cache_key(league, country)


def _lookup_scoped_cards(
    league_name: Optional[str], country: Optional[str]
) -> Optional[List[Dict[str, Any]]]:
    """Return cards from ``_CACHE["leagues"]`` for the scoped
    (league, country) identity, or ``None`` when no entry exists.

    Tries the composite identity cache key FIRST (preserves country
    distinction for same-named leagues) and falls back to the legacy
    URL-based reverse lookup used by ``_country_scoped_league_key``.
    """
    ck = _scoped_identity_cache_key(league_name, country)
    if ck:
        cards = _CACHE["leagues"].get(ck)
        if cards is not None:
            return cards
    legacy = _country_scoped_league_key(league_name, country)
    if legacy:
        return _CACHE["leagues"].get(legacy)
    return None


# Words common across many Betway league keys that don't help disambiguate.
_LEAGUE_STOPWORDS = {
    "league", "competitions", "competition", "betting", "uefa", "soccer",
    "football", "the", "fc", "of",
}


def _tokenize_league(name: str) -> set:
    """Split a normalised league name into a set of distinguishing tokens
    (lowercased, stopwords removed)."""
    return {
        w for w in (name or "").split()
        if len(w) >= 3 and w not in _LEAGUE_STOPWORDS
    }


def _token_overlap_lookup(norm_query: str) -> Optional[List[Dict[str, str]]]:
    """Token-overlap fallback for when contiguous-substring matching
    fails because the cache key has the same words in a different order.
    e.g. query `"conmebol sudamericana"` matches cache key
    `"copa sudamericana conmebol competitions"` because both contain
    {conmebol, sudamericana}.

    Returns the cards for the best-overlapping cache key (must share
    at least 2 distinguishing tokens, or 1 if the query is short),
    or None when no overlap is high enough.
    """
    qtok = _tokenize_league(norm_query)
    if not qtok:
        return None
    min_overlap = 2 if len(qtok) >= 2 else 1
    best_overlap = 0
    best_cards = None
    for key, cards in _CACHE["leagues"].items():
        ktok = _tokenize_league(key)
        if not ktok:
            continue
        # All distinguishing query tokens must be present in the cache
        # key tokens — this prevents cross-matching unrelated leagues
        # that happen to share a single common word.
        if qtok.issubset(ktok):
            overlap = len(qtok)
            if overlap >= min_overlap and overlap > best_overlap:
                best_overlap = overlap
                best_cards = cards
    return best_cards


def is_league_available(league_name: Optional[str], country: Optional[str] = None) -> Optional[bool]:
    """Iter 264 — check whether Betway currently lists ANY fixture for the
    given league.  Returns True/False if the cache is fresh, None if the
    cache is stale/empty (so callers can decide how to handle the
    unknown state).  Used by the GOLD Daily Picks compiler to restrict
    the pick universe to leagues we can actually place bets on.

    Iter 264b — when the live cache is empty (cold boot / Betway
    unreachable), fall back to the hard-coded `_LEAGUE_URL_MAP` seed
    so admins still get a Betway-restricted pick universe.
    """
    if not league_name:
        return False

    norm_league = None
    country_scoped = False
    if country:
        # 2026-02 (scoped-identity fix) — try the composite identity
        # cache key first (preserves Italy vs Brazil Serie A split),
        # then fall back to the legacy URL-based key resolution.
        scoped_cards = _lookup_scoped_cards(league_name, country)
        if scoped_cards is not None:
            return bool(scoped_cards)
        norm_league = _country_scoped_league_key(league_name, country)
        if norm_league:
            country_scoped = True
        # 2026-02 scoping hardening — an EXPLICIT country must never
        # resolve from the name-only cache that could belong to a
        # different country.  If both scoped lookups missed, answer
        # "unknown" (None) rather than fall through to the plain
        # ``_normalize_team(league_name)`` key, which would cross
        # countries (e.g. Nigeria/Premier League resolving to an
        # England-only "premier league" cache bucket).
        if not country_scoped:
            if _CACHE["updated_at"] > 0 and _CACHE.get("leagues"):
                age = time.time() - _CACHE["updated_at"]
                if age <= STALENESS_UNKNOWN_S:
                    return None
            # Cache is cold/stale — fall through to the seed/catalog
            # fallback below, which is itself country-aware.
            norm_league = _normalize_team(league_name)
    if not norm_league:
        norm_league = _normalize_team(league_name)

    # Prefer the live cache when it has content.
    if _CACHE["updated_at"] > 0 and _CACHE.get("leagues"):
        age = time.time() - _CACHE["updated_at"]
        if age <= STALENESS_UNKNOWN_S:
            cards = _CACHE["leagues"].get(norm_league)
            if cards is None and not country_scoped and not country:
                for k, v in _CACHE["leagues"].items():
                    if norm_league in k or k in norm_league:
                        cards = v
                        break
                if cards is None:
                    cards = _token_overlap_lookup(norm_league)
            return bool(cards)

    # Fallback — seed map (Betway's hard-coded whitelist).
    # Iter 265 — check the extended catalog first (it's the fullest known
    # list), then fall back to the Playwright seed map that only lists
    # 43 URL-slugged leagues.
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES
        for entry in BETWAY_KNOWN_LEAGUES:
            entry_country = (entry.get("country") or "").lower()
            entry_name = _normalize_team(entry.get("name") or "")
            if country and entry_country and entry_country != country.lower():
                # Only compare when countries align — avoids ambiguous
                # "Premier League" matches across many nations.
                continue
            if entry_name == norm_league:
                return True
            if entry_name and (entry_name in norm_league or norm_league in entry_name):
                return True
    except Exception:
        pass

    try:
        from betway_automation import (
            _LEAGUE_URL_MAP as _SEED_MAP,
            _COUNTRY_LEAGUE_URL_MAP as _SEED_COUNTRY_MAP,
        )
    except Exception:
        return None
    if country and country.lower() in _SEED_COUNTRY_MAP:
        if norm_league in _SEED_COUNTRY_MAP[country.lower()]:
            return True
    if norm_league in _SEED_MAP:
        return True
    for k in _SEED_MAP.keys():
        if norm_league in k or k in norm_league:
            return True
    return False


def get_betway_league_keys() -> List[str]:
    """Iter 264 — return the normalised league keys Betway currently lists
    live.  Empty when the cache is cold — use `get_betway_seed_leagues`
    for the hard-coded whitelist in that case.
    """
    return list(_CACHE["leagues"].keys())


def get_betway_seed_leagues() -> List[str]:
    """Iter 264b — return the hard-coded Betway league whitelist so the
    Daily Picks compiler + admin UI still work when the live Playwright
    cache is cold / blocked.

    Iter 265 — merges the extended `betway_league_catalog` (170+ entries)
    with the URL-slug seed map (43 leagues) so admins see the union.
    """
    seeds: set = set()
    try:
        from betway_automation import _LEAGUE_URL_MAP as _SEED_MAP
        seeds.update(_SEED_MAP.keys())
    except Exception:
        pass
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES
        for e in BETWAY_KNOWN_LEAGUES:
            n = _normalize_team(e.get("name") or "")
            if n:
                seeds.add(n)
    except Exception:
        pass
    return sorted(seeds)


def get_betway_seed_league_pairs() -> List[Dict[str, str]]:
    """Iter 265 — return (name, country) pairs from the extended
    catalog for admin observability endpoints."""
    try:
        from betway_league_catalog import BETWAY_KNOWN_LEAGUES
        return list(BETWAY_KNOWN_LEAGUES)
    except Exception:
        return []


def get_betway_cache_meta() -> Dict[str, Any]:
    """Iter 264 — small metadata blob for observability endpoints."""
    seed_count = 0
    try:
        from betway_automation import _LEAGUE_URL_MAP as _SEED_MAP
        seed_count = len(set(_SEED_MAP.values()))  # unique URLs
    except Exception:
        pass
    return {
        "updated_at": _CACHE.get("updated_at"),
        "league_count": len(_CACHE.get("leagues") or {}),
        "fixture_count": sum(len(v) for v in (_CACHE.get("leagues") or {}).values()),
        "seed_league_count": seed_count,
        "last_error": _CACHE.get("last_error"),
        # 2026-11 (autopilot safeguard) — surface the degraded flag so
        # /api/autopilot/status and the frontend warning banner can
        # both read it from a single source.
        "degraded": bool(_CACHE.get("degraded")),
        "degraded_reason": _CACHE.get("degraded_reason"),
        "degraded_at": _CACHE.get("degraded_at"),
    }


def is_availability_degraded() -> Tuple[bool, Optional[str]]:
    """Phase 2026-11 (autopilot safeguard) — single-source check the
    autopilot ticks call at the top of each run.  Returns
    ``(True, human_reason)`` when the last refresh produced too few
    fixtures (absolute floor or large %-drop); the autopilot then
    pauses that tick with the returned reason.

    Returns ``(False, None)`` whenever the cache is healthy OR has
    never been populated — we refuse to auto-pause a brand-new
    container that just hasn't scraped yet, because that would mean
    the safeguard pauses itself on every cold start.
    """
    if not _CACHE.get("leagues"):
        return False, None  # cold start — not yet enough data to decide
    if _CACHE.get("degraded"):
        return True, _CACHE.get("degraded_reason") or "availability degraded"
    return False, None


def _resolve_alias_to_canonical(league_name: Optional[str]) -> Optional[str]:
    """Iter 301 — Return the canonical ``betway_name`` for a
    provider-side alias, or ``None`` when the input is already the
    canonical name OR no seed row covers it.

    Scoped to the INTL / CLUBS rows shipped in
    ``betway_leagues_seed`` so we never cross confederations: each
    alias belongs to exactly one row and maps to exactly one
    ``betway_name``.
    """
    if not league_name:
        return None
    try:
        from betway_leagues_seed import INTL
    except Exception:
        return None
    q = _normalize_team(league_name)
    for row in list(INTL):
        canonical = row.get("betway_name") or ""
        if not canonical:
            continue
        if _normalize_team(canonical) == q:
            return None  # already canonical
        for alias in row.get("app_aliases") or []:
            if _normalize_team(alias) == q:
                return canonical
    return None




def is_match_available(
    home_team: str, away_team: str, league_name: Optional[str],
    country: Optional[str] = None,
) -> Optional[bool]:
    """Return True/False if we have a fresh cache entry for the league,
    or None when the league isn't in our map OR the cache is too stale
    to trust.  The frontend treats None as "unknown — don't show a
    badge" so users never see a wrongly-red ✗ during an outage."""
    # Stale / empty cache → None (unknown)
    if _CACHE["updated_at"] == 0:
        return None
    age = time.time() - _CACHE["updated_at"]
    if age > STALENESS_UNKNOWN_S:
        return None
    if not (home_team and away_team and league_name):
        return None

    # Iter 301 — Resolve provider-side aliases to the canonical
    # Betway name BEFORE looking up a cache bucket.  Without this
    # ``is_match_available("Honduras", "Mexico", "CONCACAF Nations
    # League - Qualification", country="World")`` misses because
    # the cache was populated under the canonical "CONCACAF Nations
    # League Qualifying" key.  Keeps UEFA, CONCACAF, CAF and finals
    # vs qualifiers distinct by looking up the row whose
    # ``app_aliases`` matches the query and mapping to that row's
    # ``betway_name`` only — no cross-confederation collapse.
    #
    # Iter 302 — The cache may have been populated under EITHER
    # spelling (canonical OR alias), depending on which one the
    # calendar scraper saw first.  We now try every candidate
    # spelling returned by ``_candidate_league_spellings`` (the
    # original, the canonical, and every known alias of the
    # canonical row) and short-circuit on the first True.  Still
    # scoped to a single seed row — a UEFA alias can never resolve
    # a CONCACAF row.
    _candidate_names = _candidate_league_spellings(league_name)
    for _ln in _candidate_names:
        _res = _is_match_available_single(
            home_team, away_team, _ln, country=country,
        )
        if _res is True:
            return True
        # Remember the first "not listed" verdict as a fallback, but
        # keep probing in case another spelling is actually listed.
    # None of the spellings returned True.  If any spelling found a
    # cached bucket and returned False, return False; otherwise
    # ``None`` ("unknown / stale").
    for _ln in _candidate_names:
        _res = _is_match_available_single(
            home_team, away_team, _ln, country=country,
        )
        if _res is False:
            return False
    return None


def _resolve_cards_once(
    league_name: Optional[str], country: Optional[str],
) -> Optional[List[Dict[str, Any]]]:
    """Iter 303 — resolve ``_CACHE["leagues"]`` cards for ONE league
    spelling.  Preserves all the cross-country protections from
    the previously-duplicated inline logic in ``_find_card``,
    ``get_match_href``, ``get_match_odds`` and
    ``_is_match_available_single``:

    * Scoped-identity cache probed first (country-distinct).
    * Legacy URL-scoped key probed next.
    * With an explicit country, the plain name-only cache is NEVER
      consulted — prevents Nigeria/Premier League hitting England's
      "premier league" bucket.
    * Substring + token-overlap fallbacks only run when NO country
      was supplied (same gate every public function used before).

    Returns the cards list on hit, ``None`` on miss / cross-country
    protection trigger.

    2026-11-II — When the country-scoped bucket resolves but comes
    exclusively from ``calendar_v2`` (null odds + empty href), we
    ALSO pull the same league's legacy name-only bucket (which
    carries the real 1X2 odds parsed from the main soccer page) and
    merge the two.  Dedup keeps whichever copy of a fixture carries
    odds and an href, so odds availability is no longer thrown away
    the moment the user passes a country.
    """
    scoped_cards = _lookup_scoped_cards(league_name, country) if country else None
    norm_league = None
    country_scoped = False
    if country:
        norm_league = _country_scoped_league_key(league_name, country)
        if norm_league:
            country_scoped = True
    if country and scoped_cards is None and not country_scoped:
        return None
    if not norm_league:
        norm_league = _normalize_team(league_name or "")
    cards = scoped_cards if scoped_cards is not None else _CACHE["leagues"].get(norm_league)

    # 2026-11-II — when we have a country-scoped bucket, overlay the
    # legacy bucket for the same league so odds-bearing cards are
    # never hidden behind calendar_v2 shells.  Only runs when a
    # country was supplied (preserves cross-country protection).
    if country and cards:
        legacy_key = _normalize_team(league_name or "")
        legacy_cards = (
            _CACHE["leagues"].get(legacy_key) if legacy_key else None
        )
        if legacy_cards:
            cards = _merge_cards_prefer_odds(cards, legacy_cards)

    if cards is None and not country:
        for k, v in _CACHE["leagues"].items():
            if norm_league in k or k in norm_league:
                cards = v
                break
        if cards is None:
            cards = _token_overlap_lookup(norm_league)
    return cards


def _card_has_odds(c: Dict[str, Any]) -> bool:
    """A card is odds-bearing when at least one 1X2 decimal is set."""
    return any(
        c.get(k) is not None
        for k in ("home_odds_decimal", "draw_odds_decimal",
                   "away_odds_decimal")
    )


def _merge_cards_prefer_odds(
    primary: List[Dict[str, Any]],
    overlay: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Merge two card lists keyed by (normalised home, normalised
    away).  When the same fixture appears in both lists, keep the
    one that has odds + href; otherwise fall back to the primary
    (country-scoped) copy so identity protection wins ties.

    Fixtures that live in only one list are kept verbatim.  Any card
    from ``overlay`` that has no home/away normalisation is appended
    so we don't silently drop legacy entries.
    """
    def _k(c: Dict[str, Any]) -> Tuple[str, str]:
        return (
            _normalize_team(c.get("home") or ""),
            _normalize_team(c.get("away") or ""),
        )

    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    extras: List[Dict[str, Any]] = []
    for c in primary:
        k = _k(c)
        if k == ("", ""):
            extras.append(c)
            continue
        merged[k] = c
    for c in overlay:
        k = _k(c)
        if k == ("", ""):
            extras.append(c)
            continue
        existing = merged.get(k)
        if existing is None:
            merged[k] = c
            continue
        # Prefer the card that actually has odds + href.
        existing_ok = _card_has_odds(existing) and bool(existing.get("href"))
        overlay_ok = _card_has_odds(c) and bool(c.get("href"))
        if overlay_ok and not existing_ok:
            # Take the overlay's odds + href but preserve identity
            # fields the primary (country-scoped) card contributed —
            # kickoff, league / country metadata, and any other
            # fields the scoped bucket owns.
            promoted = dict(c)
            for f in ("kickoff", "start_time", "start",
                       "betway_country", "betway_league",
                       "country", "league"):
                if existing.get(f) and not promoted.get(f):
                    promoted[f] = existing[f]
            merged[k] = promoted
            continue
        # Partial overlay — paste odds / href into the kept card so
        # the caller sees a single row with both identity + odds.
        if _card_has_odds(c) and not _card_has_odds(existing):
            for f in ("home_odds_decimal", "draw_odds_decimal",
                       "away_odds_decimal", "home_odds_american",
                       "draw_odds_american", "away_odds_american"):
                if existing.get(f) is None and c.get(f) is not None:
                    existing[f] = c[f]
        if not existing.get("href") and c.get("href"):
            existing["href"] = c["href"]
    return list(merged.values()) + extras


def _resolve_cards(
    league_name: Optional[str], country: Optional[str],
) -> Optional[List[Dict[str, Any]]]:
    """Iter 303 — alias-aware card resolver.  Iterates every candidate
    spelling for ``league_name`` (original, canonical, every known
    alias of the matching seed row) and AGGREGATES fixtures across
    every non-empty cache group that belongs to the same verified
    competition.  Scoped to ONE seed row so country/confederation
    isolation is preserved: a CONCACAF alias never collects UEFA
    buckets (``_candidate_league_spellings`` returns single-row
    aliases; ``_resolve_cards_once`` enforces the explicit-country
    cross-country protection on each candidate).

    The earlier revision short-circuited on the first non-empty
    bucket.  That failed when the scraper landed both the canonical
    AND the alias URL as separate cache groups: if the target
    fixture only lived in the second group, the first (non-empty
    but unrelated) group masked it and the ``_find_card`` /
    ``get_match_href`` search returned miss.  Aggregating across
    groups lets the caller's own home/away matcher pick the right
    card regardless of which bucket it was scraped into.

    Dedup keyed by (href, normalised home, normalised away) so a
    fixture scraped into both buckets only shows up once.
    """
    aggregated: List[Dict[str, Any]] = []
    seen: set = set()
    for ln in _candidate_league_spellings(league_name):
        cards = _resolve_cards_once(ln, country)
        if not cards:
            continue
        for c in cards:
            k = (
                c.get("href") or "",
                _normalize_team(c.get("home") or ""),
                _normalize_team(c.get("away") or ""),
            )
            if k in seen:
                continue
            seen.add(k)
            aggregated.append(c)
    return aggregated or None


def _candidate_league_spellings(league_name: Optional[str]) -> List[str]:
    """Iter 302 — every spelling we should try when probing the
    availability cache.  Order: original input first, then the
    canonical name, then every alias of that canonical row.
    Scoped to ONE seed row so confederations never cross.
    """
    if not league_name:
        return []
    names: List[str] = [league_name]
    try:
        from betway_leagues_seed import INTL
    except Exception:
        return names
    q = _normalize_team(league_name)
    for row in list(INTL):
        canonical = row.get("betway_name") or ""
        if not canonical:
            continue
        canonical_n = _normalize_team(canonical)
        aliases = row.get("app_aliases") or []
        # Match on canonical OR any alias of this row.
        matched = (canonical_n == q) or any(
            _normalize_team(a) == q for a in aliases
        )
        if not matched:
            continue
        # Add the canonical + every alias — single-row scope.
        if canonical not in names:
            names.append(canonical)
        for a in aliases:
            if a not in names:
                names.append(a)
        break  # one row, no cross-confederation leaks
    return names


def _is_match_available_single(
    home_team: str, away_team: str,
    league_name: Optional[str] = None,
    country: Optional[str] = None,
) -> Optional[bool]:
    """Original single-spelling probe, extracted so the multi-
    spelling wrapper above can iterate."""
    # Iter 303 — delegate card resolution to the shared helper so
    # scoped + alias behaviour matches ``get_match_href`` exactly.
    cards = _resolve_cards_once(league_name, country)
    if not cards:
        return None
    # League is mapped — match the specific fixture against the cards.
    href = get_match_href(home_team, away_team, league_name, country=country)
    return href is not None


def _find_card(home_team: str, away_team: str,
               league_name: str, country: Optional[str] = None):
    """Internal — return the matched fixture card dict (home, away,
    home_odds_decimal, draw_odds_decimal, away_odds_decimal, href) or
    ``None`` if no fresh entry exists."""
    if _CACHE["updated_at"] == 0:
        return None
    age = time.time() - _CACHE["updated_at"]
    if age > STALENESS_UNKNOWN_S:
        return None
    # Iter 303 — alias-aware card resolution (was inline per-spelling).
    cards = _resolve_cards(league_name, country)
    if not cards:
        return None
    nh, na = _normalize_team(home_team), _normalize_team(away_team)
    for c in cards:
        if _normalize_team(c.get("home") or "") == nh \
                and _normalize_team(c.get("away") or "") == na:
            return c
    return None


# 2026-11 reliability — exact market-line pre-check.
#
# The autopilot engine should not just confirm "the fixture is on
# Betway" (``is_match_available``) but also "the exact market *line*
# we plan to pick is listed".  The scraped cache carries the home /
# draw / away odds for every fixture card, so for 1X2-family picks we
# can verify the exact outcome has a quoted price before the slip is
# built; for other markets (OU goals, BTTS, DC, Asian handicap…) the
# cache has no per-line data, so we fall back to the game-level check
# and lean on :mod:`daily_leg_blacklist` to prevent re-picks after a
# first failure.
_1X2_PICK_FIELDS = {
    "home": "home_odds_decimal",
    "1": "home_odds_decimal",
    "home win": "home_odds_decimal",
    "draw": "draw_odds_decimal",
    "x": "draw_odds_decimal",
    "away": "away_odds_decimal",
    "2": "away_odds_decimal",
    "away win": "away_odds_decimal",
}


def is_market_line_available(
    home_team: str, away_team: str, league_name: Optional[str],
    *, market_type: str, pick: str,
    country: Optional[str] = None,
) -> Optional[bool]:
    """Fine-grained Betway listing check.

    * Returns True when the specific market/pick has a quoted price in
      the fresh cache.
    * Returns False when the match card exists but the pick is
      explicitly missing (e.g. a 1X2 outcome's odds slot is blank).
    * Returns None when we can't verify at cache granularity (stale
      cache, league not mapped, or non-1X2 market line we don't
      explicitly store).  Callers should treat None as "unknown";
      the engine's existing availability fallback still gates it.
    """
    if not (home_team and away_team and league_name and market_type and pick):
        return None
    mt = (market_type or "").lower().strip()
    p = (pick or "").lower().strip()
    is_1x2 = (
        "1x2" in mt
        or "match winner" in mt
        or "match result" in mt
        or "full time result" in mt
    )
    card = _find_card(home_team, away_team, league_name, country=country)
    if card is None:
        return None
    if is_1x2:
        field = _1X2_PICK_FIELDS.get(p)
        if field is None:
            # Pick label we don't recognise (e.g. "Home or Draw" DC) —
            # we fall back to game-level truth from the card presence.
            return True
        return bool(card.get(field))
    # Non-1X2 market — card exists, exact line unknown at cache level.
    return None


def get_match_href(
    home_team: str, away_team: str, league_name: Optional[str],
    country: Optional[str] = None,
) -> Optional[str]:
    """Return the Betway event URL for a (home, away, league) tuple from
    the in-memory cache, or None if not found / cache stale.

    When `country` is provided, disambiguates same-named leagues across
    countries (Brazil's "Serie A" vs Italy's "Serie A" both normalize to
    `"serie a"` — without country-awareness we would return the wrong
    country's fixtures).

    Used by the placement bot to navigate STRAIGHT to the event page
    (skipping the league-hub re-scrape + JS event-finder) — which
    eliminates the green-badge-but-bot-fails inconsistency.
    """
    if not home_team or not away_team:
        return None
    age = time.time() - (_CACHE["updated_at"] or 0)
    if _CACHE["updated_at"] == 0 or age > STALENESS_UNKNOWN_S:
        return None
    if not league_name:
        return None
    # Iter 303 — alias-aware card resolution.  Previously duplicated
    # the scoped/legacy/substring lookup inline and only probed the
    # single spelling supplied by the caller; that meant a canonical
    # cache bucket + an alias query (or vice-versa) silently missed.
    cards = _resolve_cards(league_name, country)
    if not cards:
        return None
    best_score = 0
    best_href = None
    for card in cards:
        score = _score_card_for_match(home_team, away_team, card["norm"])
        if score > best_score:
            best_score = score
            best_href = card["href"]
    return best_href if best_score > 0 else None


def get_match_odds(
    home_team: str, away_team: str, league_name: Optional[str],
    country: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return cached 1X2 decimal odds for a fixture.

    Format: ``{matched, home, draw, away, href, kickoff}`` where
    ``matched`` is ``True`` whenever the fixture itself resolved in
    the cache — even if odds couldn't be parsed yet.  Callers can
    distinguish "not on the Betway calendar" (``None`` return) from
    "on calendar but odds missing" (``matched=True, home/draw/away
    may be None``).

    2026-11-II — When the best-scoring card has null odds (typical
    for calendar_v2 shells), we look up the same fixture in the
    league's legacy bucket and overlay its odds / href before
    returning.  Prevents Target Payout / Betslip refresh from
    rejecting a leg as "fixture_not_on_betway_calendar" when it is
    on the calendar but only lacks the quick-odds strip.
    """
    if not (home_team and away_team and league_name):
        return None
    age = time.time() - (_CACHE["updated_at"] or 0)
    if _CACHE["updated_at"] == 0 or age > STALENESS_UNKNOWN_S:
        return None
    # Iter 303 — alias-aware card resolution (matches get_match_href).
    cards = _resolve_cards(league_name, country)
    if not cards:
        return None
    best_score = 0
    best_card = None
    for card in cards:
        score = _score_card_for_match(home_team, away_team, card["norm"])
        if score > best_score:
            best_score = score
            best_card = card
    if not best_card or best_score == 0:
        return None

    # 2026-11-II — If the resolved card has no odds, try the legacy
    # bucket for the same league (country-independent) to pull the
    # odds + href from the richer entry.
    if not _card_has_odds(best_card):
        legacy_key = _normalize_team(league_name or "")
        legacy_cards = (
            _CACHE["leagues"].get(legacy_key) if legacy_key else None
        ) or []
        for lc in legacy_cards:
            if _score_card_for_match(home_team, away_team,
                                       lc.get("norm") or "") > 0:
                if not _card_has_odds(best_card) and _card_has_odds(lc):
                    for f in ("home_odds_decimal", "draw_odds_decimal",
                               "away_odds_decimal", "home_odds_american",
                               "draw_odds_american", "away_odds_american"):
                        if best_card.get(f) is None and lc.get(f) is not None:
                            best_card[f] = lc[f]
                if not best_card.get("href") and lc.get("href"):
                    best_card["href"] = lc["href"]
                break

    return {
        "matched": True,
        "home": best_card.get("home_odds_decimal"),
        "draw": best_card.get("draw_odds_decimal"),
        "away": best_card.get("away_odds_decimal"),
        "home_american": best_card.get("home_odds_american") or "",
        "draw_american": best_card.get("draw_odds_american") or "",
        "away_american": best_card.get("away_odds_american") or "",
        "href": best_card.get("href") or "",
        "kickoff": best_card.get("kickoff")
                    or best_card.get("start_time")
                    or best_card.get("start")
                    or None,
    }


def cache_status() -> Dict[str, Any]:
    age = int(time.time() - _CACHE["updated_at"]) if _CACHE["updated_at"] else None
    # `stale_serving` = True when the in-memory snapshot is older than
    # the normal refresh cadence, AND we're either refreshing right now
    # or about to.  Tells the UI "you're seeing valid badges from a
    # slightly-old snapshot while a fresh scrape runs in the background".
    stale_serving = bool(
        age is not None
        and age > REFRESH_INTERVAL_S
        and age <= STALENESS_UNKNOWN_S
    )
    return {
        "updated_at": _CACHE["updated_at"],
        "age_s": age,
        "leagues": {k: len(v) for k, v in _CACHE["leagues"].items()},
        "refreshing": _CACHE["refreshing"],
        "last_error": _CACHE["last_error"],
        "stale_serving": stale_serving,
    }


def cache_sample(n: int = 3) -> Dict[str, Any]:
    """Debug — return first N cards per league for inspection."""
    return {
        k: [{"href": c["href"], "raw": c["raw"][:120], "norm": c["norm"][:120],
             "home": c.get("home", ""), "away": c.get("away", "")}
            for c in v[:n]]
        for k, v in _CACHE["leagues"].items()
    }


def all_teams() -> Dict[str, List[str]]:
    """Return every distinct team currently scraped on Betway, grouped
    by league.  Used by the alias-learning UI to give the user the
    canonical Betway-side names to map to."""
    out: Dict[str, List[str]] = {}
    for league, cards in _CACHE["leagues"].items():
        names: List[str] = []
        seen = set()
        for c in cards:
            for n in (c.get("home", ""), c.get("away", "")):
                if n and n not in seen:
                    seen.add(n)
                    names.append(n)
        if names:
            out[league] = sorted(names)
    return out


def find_betway_match_for(
    home: str, away: str, league_name: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Best-effort fuzzy lookup that returns the closest Betway card
    for (home, away).  Used by the diff/alias-learning endpoints to
    suggest "did you mean this Betway team?".  Different from
    `get_match_href` which only returns a hit if BOTH teams already
    score positively under the existing matcher."""
    if not (home and away and league_name):
        return None
    age = time.time() - (_CACHE["updated_at"] or 0)
    if _CACHE["updated_at"] == 0 or age > STALENESS_UNKNOWN_S:
        return None
    nl = _normalize_team(league_name)
    cards = _CACHE["leagues"].get(nl)
    if cards is None:
        for k, v in _CACHE["leagues"].items():
            if nl in k or k in nl:
                cards = v
                break
    if not cards:
        return None
    try:
        from team_aliases import teams_similar
    except Exception:
        return None
    best = {"score": 0.0, "card": None, "home_score": 0.0, "away_score": 0.0}
    for c in cards:
        bh = c.get("home", "")
        ba = c.get("away", "")
        if not bh or not ba:
            continue
        _, hs = teams_similar(home, bh, threshold=0.0)
        _, as_ = teams_similar(away, ba, threshold=0.0)
        avg = (hs + as_) / 2
        if avg > best["score"]:
            best = {
                "score": avg, "card": c,
                "home_score": hs, "away_score": as_,
            }
    if best["card"]:
        return {
            "betway_home": best["card"].get("home", ""),
            "betway_away": best["card"].get("away", ""),
            "href": best["card"].get("href", ""),
            "score": round(best["score"], 3),
            "home_score": round(best["home_score"], 3),
            "away_score": round(best["away_score"], 3),
        }
    return None
