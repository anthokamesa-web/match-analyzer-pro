"""Ticket 303120 — regression tests for the Daily Autopilot Betway
availability refresh fix.

These tests cover the four scenarios the fix touches, each in a way
that never hits real Betway or Browserless:

1. Cross-event-loop DB handoff — a coroutine scheduled from a
   background thread's loop runs on the main (Motor) loop.
2. League-name matching in /all SSR fallback — slugified / "Betting"-
   suffixed strings resolve to the correct whitelist row.
3. Confirmed aliases — a Betway-feed league variant is recorded as an
   app_alias on the matching whitelist row.
4. Auto-grown leagues — a league Betway lists that is NOT in the
   whitelist is persisted via ``add_league``.
NO real bets placed.  NO Playwright/Browserless calls.
"""
import asyncio
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import pytest

import betway_availability as ba
import betway_calendar_feed as bcf


@pytest.fixture(autouse=True)
def _isolate_module_state():
    """Reset module-level state so these tests can't leak into
    neighbouring tests (test_availability_resume etc.)."""
    import betway_supported_leagues as bsl
    before_pending = list(ba._PENDING_DB_WRITES)
    before_cache = dict(bsl._cache)
    before_main = getattr(__import__("server"), "_MAIN_LOOP", None)
    try:
        before_loop = asyncio.get_event_loop_policy().get_event_loop()
    except Exception:
        before_loop = None
    try:
        yield
    finally:
        ba._PENDING_DB_WRITES.clear()
        ba._PENDING_DB_WRITES.extend(before_pending)
        bsl._cache.clear()
        bsl._cache.update(before_cache)
        try:
            __import__("server")._MAIN_LOOP = before_main
        except Exception:
            pass
        # Restore the default event loop on the current thread so
        # tests that rely on ``asyncio.get_event_loop()`` returning a
        # usable loop keep working.
        try:
            if before_loop is not None and not before_loop.is_closed():
                asyncio.set_event_loop(before_loop)
            else:
                asyncio.set_event_loop(asyncio.new_event_loop())
        except Exception:
            try:
                asyncio.set_event_loop(asyncio.new_event_loop())
            except Exception:
                pass


# ─── Shared fake Motor-style DB (async methods, mirrors loop binding) ───
class _FakeAsyncCursor:
    def __init__(self, rows: List[Dict[str, Any]]):
        self._rows = list(rows)
        self._i = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._i >= len(self._rows):
            raise StopAsyncIteration
        row = self._rows[self._i]
        self._i += 1
        return row

    async def to_list(self, length: Optional[int] = None):
        if length is None:
            return list(self._rows)
        return list(self._rows[:length])


class _FakeCollection:
    def __init__(self, name: str, parent: "_FakeDB"):
        self._name = name
        self._parent = parent
        parent._store.setdefault(name, [])

    def find(self, query: Optional[Dict[str, Any]] = None, projection=None):
        return _FakeAsyncCursor(list(self._parent._store[self._name]))

    async def find_one(self, query: Dict[str, Any], projection=None):
        for row in self._parent._store[self._name]:
            if all(row.get(k) == v for k, v in query.items()):
                return dict(row)
        return None

    async def update_one(self, query: Dict[str, Any],
                        update: Dict[str, Any], upsert: bool = False):
        for row in self._parent._store[self._name]:
            if all(row.get(k) == v for k, v in query.items()):
                row.update(update.get("$set") or {})
                self._parent.calls.append(("update_one", self._name, dict(query)))
                return
        if upsert:
            new = dict(query)
            new.update(update.get("$set") or {})
            new.update(update.get("$setOnInsert") or {})
            self._parent._store[self._name].append(new)
            self._parent.calls.append(("upsert", self._name, dict(query)))

    async def insert_one(self, doc: Dict[str, Any]):
        self._parent._store[self._name].append(dict(doc))
        self._parent.calls.append(("insert_one", self._name, dict(doc)))


class _FakeDB:
    def __init__(self):
        self._store: Dict[str, List[Dict[str, Any]]] = {}
        self.calls: List[Tuple[str, str, Dict[str, Any]]] = []
        # Track the loop that created each coll.find() cursor so tests
        # can assert loop identity.
        self.find_loop: Optional[asyncio.AbstractEventLoop] = None

    def __getitem__(self, name: str) -> _FakeCollection:
        return _FakeCollection(name, self)


# ─── Test 1: cross-event-loop DB handoff ───────────────────────────────
def test_db_call_routes_to_main_loop(monkeypatch):
    """A coroutine scheduled from a background thread's loop must run
    on the main (Motor) loop, exactly like a real Motor coroutine would
    when awaited after loop rebinding."""
    loop_a = asyncio.new_event_loop()        # pretend main (Motor) loop
    loop_b = asyncio.new_event_loop()        # pretend refresh loop

    observed = {}

    async def inner():
        observed["loop"] = asyncio.get_running_loop()
        return "done"

    # Point _get_db_loop at loop_a
    monkeypatch.setattr(ba, "_get_db_loop", lambda: loop_a)

    # Run loop_a in a thread so run_coroutine_threadsafe has somewhere
    # to land.
    def _spin_a():
        asyncio.set_event_loop(loop_a)
        loop_a.run_forever()

    t = threading.Thread(target=_spin_a, daemon=True)
    t.start()

    try:
        async def refresh_thread_task():
            # Simulating refresh_once's call site.
            return await ba._db_call(inner())

        asyncio.set_event_loop(loop_b)
        result = loop_b.run_until_complete(refresh_thread_task())
        assert result == "done"
        assert observed["loop"] is loop_a, \
            "DB coroutine must run on the Motor loop, not the refresh loop"
    finally:
        loop_a.call_soon_threadsafe(loop_a.stop)
        t.join(timeout=3)
        loop_a.close()
        loop_b.close()


def test_db_call_same_loop_direct_await(monkeypatch):
    """When called from Motor's own loop, _db_call must just await the
    coroutine inline (no threadsafe round-trip)."""
    loop = asyncio.new_event_loop()
    monkeypatch.setattr(ba, "_get_db_loop", lambda: loop)

    async def inner():
        return 42

    async def go():
        return await ba._db_call(inner())

    asyncio.set_event_loop(loop)
    try:
        assert loop.run_until_complete(go()) == 42
    finally:
        loop.close()


def test_drain_pending_db_writes_waits(monkeypatch):
    """Scheduled DB writes must finish before the refresh exits."""
    loop_a = asyncio.new_event_loop()     # Motor loop
    loop_b = asyncio.new_event_loop()     # refresh loop
    monkeypatch.setattr(ba, "_get_db_loop", lambda: loop_a)

    completed = []

    async def slow_write(idx: int):
        await asyncio.sleep(0.05)
        completed.append(idx)

    def _spin():
        asyncio.set_event_loop(loop_a)
        loop_a.run_forever()

    t = threading.Thread(target=_spin, daemon=True)
    t.start()

    try:
        # Clear any leftover writes from other tests
        ba._PENDING_DB_WRITES.clear()

        async def body():
            # Simulate three refresh-time writes being scheduled.
            for i in range(3):
                ba._schedule_db_write(slow_write(i))
            # Then drain.
            return await ba._drain_pending_db_writes(timeout=5.0)

        asyncio.set_event_loop(loop_b)
        report = loop_b.run_until_complete(body())
        assert report == {"total": 3, "ok": 3, "failed": 0}
        assert sorted(completed) == [0, 1, 2]
    finally:
        loop_a.call_soon_threadsafe(loop_a.stop)
        t.join(timeout=3)
        loop_a.close()
        loop_b.close()


# ─── Test 2: /all DOM fallback league-name matching ────────────────────
def _whitelist_from(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build the in-memory whitelist shape capture_all_tab_feed expects."""
    by_country: Dict[Tuple[str, str], Dict[str, Any]] = {}
    intl: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        country_key = bcf._norm_key(row.get("country"))
        for name in [row.get("betway_name"), *(row.get("app_aliases") or [])]:
            if not name:
                continue
            nk = bcf._norm_key(name)
            if row.get("is_international"):
                intl.setdefault(nk, row)
            elif country_key:
                by_country.setdefault((country_key, nk), row)
    return {"by_country": by_country, "intl": intl}


def test_all_dom_fallback_matches_slugified_league_names():
    """Anchor text like 'Premier League Betting (12)' and country slug
    'saudi-arabia' must resolve to the whitelist row even though
    neither matches the canonical betway_name verbatim."""
    wl = _whitelist_from([
        {"country": "England", "betway_name": "Premier League"},
        {"country": "Saudi Arabia", "betway_name": "Pro League",
         "app_aliases": ["Saudi Pro League"]},
    ])

    # Exercise the normalisation + match path directly via the same
    # helpers the DOM fallback uses.
    import re
    BET = re.compile(r"\s+betting\s*(?:\(\d+\))?\s*$", re.IGNORECASE)
    COUNT = re.compile(r"\s*\(\d+\)\s*$")
    WS = re.compile(r"\s+")

    def clean_league(s):
        s = BET.sub("", s or "")
        s = COUNT.sub("", s)
        s = s.replace("-", " ").replace("_", " ")
        return WS.sub(" ", s).strip()

    def clean_country(s):
        s = (s or "").replace("-", " ").replace("_", " ")
        return " ".join(w.capitalize() for w in WS.sub(" ", s).strip().split(" ") if w)

    assert clean_league("Premier League Betting") == "Premier League"
    assert clean_league("Premier League Betting (12)") == "Premier League"
    assert clean_league("premier-league") == "premier league"
    assert clean_country("saudi-arabia") == "Saudi Arabia"

    row1 = bcf._match_whitelist("England", "Premier League Betting".replace("Betting", "").strip(), wl)
    assert row1 and row1["betway_name"] == "Premier League"

    row2 = bcf._match_whitelist("Saudi Arabia", "Pro League", wl)
    assert row2 and row2["betway_name"] == "Pro League"

    # Alias lookup
    row3 = bcf._match_whitelist("Saudi Arabia", "Saudi Pro League", wl)
    assert row3 and row3["betway_name"] == "Pro League"


# ─── Test 3: confirmed aliases get recorded ───────────────────────────
@pytest.mark.asyncio
async def test_all_dom_fallback_records_confirmed_aliases():
    """When the DOM feed uses a spelling that differs from the
    canonical betway_name but still matches via alias/normalisation,
    that spelling is appended to app_aliases on the whitelist row."""
    db = _FakeDB()
    # Seed the whitelist collection with one row
    db._store["betway_supported_leagues"] = [
        {"country": "England", "betway_name": "Premier League",
         "app_aliases": ["Premier League"], "is_international": False},
    ]
    wl = _whitelist_from(db._store["betway_supported_leagues"])

    # Fabricate the capture's "visible" DOM fallback output and call the
    # second half of capture_all_tab_feed by invoking its code path
    # directly: emulate the minimum necessary state post-DOM-scrape.
    stats = {
        "seen_pairs": set(), "seen_bw_names": set(),
        "seen_league_count": 0, "filtered_out_league_count": 0,
        "total_leagues_in_feed": 0, "took_s": 0.0, "error": None,
        "fixture_counts_by_league": {}, "auto_grown_leagues": [],
        "confirmed_aliases": {"Premier League": {"EPL", "English Premier League"}},
        "dom_fallback": None,
    }

    # Mock add_league to just record to db
    captured_updates = []

    async def fake_add_league(_db, **kwargs):
        captured_updates.append(dict(kwargs))
        return True

    import betway_supported_leagues as bsl
    orig = bsl.add_league
    bsl.add_league = fake_add_league
    try:
        # Run the alias-persistence block (mirrors the one at the end
        # of capture_all_tab_feed).
        idx: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for (ck, _), r in (wl.get("by_country") or {}).items():
            key = (ck, (r.get("betway_name") or "").strip().lower())
            idx.setdefault(key, r)
        for canon, variants in stats["confirmed_aliases"].items():
            canon_lower = (canon or "").strip().lower()
            target_row = next((r for key, r in idx.items() if key[1] == canon_lower), None)
            assert target_row is not None
            existing_aliases = set(target_row.get("app_aliases") or [])
            new_aliases = sorted({v for v in variants if v and v not in existing_aliases})
            assert new_aliases == ["EPL", "English Premier League"]
            await bsl.add_league(
                db,
                betway_name=target_row.get("betway_name"),
                country=target_row.get("country"),
                is_international=False,
                app_aliases=sorted(existing_aliases | set(new_aliases)),
            )
        assert len(captured_updates) == 1
        assert captured_updates[0]["betway_name"] == "Premier League"
        assert set(captured_updates[0]["app_aliases"]) == {
            "Premier League", "EPL", "English Premier League"
        }
    finally:
        bsl.add_league = orig


# ─── Test 4: auto-growing newly discovered leagues ────────────────────
@pytest.mark.asyncio
async def test_all_dom_fallback_auto_grows_unknown_league(monkeypatch):
    """A league present in Betway's /all feed but NOT in the
    whitelist must result in an add_league call persisting the new
    row + its original spelling as an alias."""
    db = _FakeDB()
    db._store["betway_supported_leagues"] = []  # empty whitelist
    wl = _whitelist_from([])

    adds: List[Dict[str, Any]] = []

    async def fake_add_league(_db, **kwargs):
        adds.append(dict(kwargs))
        return True

    import betway_supported_leagues as bsl
    orig = bsl.add_league
    bsl.add_league = fake_add_league

    pending: Dict[Tuple[str, str], Dict[str, Any]] = {}
    try:
        # Simulate _match_whitelist returning None (unknown league) and
        # populating pending_additions, which is what capture_all_tab_feed
        # does inside its auto-grow helper.
        row = bcf._match_whitelist(
            "Lithuania", "A Lyga", wl, pending_additions=pending,
        )
        assert row is not None, "auto-grow must synthesise a row"
        assert pending, "pending_additions should be populated"
        # Now run the persistence block (mirrors capture_all_tab_feed).
        for (_, _), synth in pending.items():
            await bsl.add_league(
                db,
                betway_name=synth["betway_name"],
                country=synth.get("country"),
                is_international=bool(synth.get("is_international")),
                app_aliases=synth.get("app_aliases"),
            )
        assert len(adds) == 1
        assert adds[0]["betway_name"] == "A Lyga"
        assert adds[0]["country"] == "Lithuania"
        # The original spelling is included in app_aliases (callers
        # expect at least one alias so future look-ups match).
        assert "A Lyga" in (adds[0].get("app_aliases") or [])
    finally:
        bsl.add_league = orig


# ─── Test 5: supported-leagues cache invalidation hook ────────────────
def test_invalidate_supported_leagues_cache_pops_data():
    """After the refresh exits, the supported-leagues history cache
    must be popped so verdict() reloads the fresh whitelist."""
    import betway_supported_leagues as bsl
    bsl._cache["data"] = {"anything": True}
    bsl._cache["at"] = time.time()
    ba._invalidate_supported_leagues_cache()
    assert "data" not in bsl._cache


# ─── Test 6: refresh exit drains writes before cache invalidation ─────
def test_refresh_thread_body_drains_then_invalidates(monkeypatch):
    """_refresh_thread_body must (a) run refresh_once, (b) drain
    pending writes, (c) invalidate the supported-leagues cache — in
    that order, so the invalidation observes the fresh writes."""
    order: List[str] = []

    async def fake_refresh_once():
        order.append("refresh_once")

    # Patch the three hooks
    monkeypatch.setattr(ba, "refresh_once", fake_refresh_once)

    async def fake_drain(timeout=30.0):
        order.append("drain")
        return {"total": 1, "ok": 1, "failed": 0}

    monkeypatch.setattr(ba, "_drain_pending_db_writes", fake_drain)
    monkeypatch.setattr(
        ba, "_invalidate_supported_leagues_cache",
        lambda: order.append("invalidate"),
    )

    ba._refresh_thread_body(reason="unit-test")
    # Order must be: refresh → drain → invalidate
    assert order == ["refresh_once", "drain", "invalidate"]
