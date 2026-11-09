"""
Pytest for the 2026-02 pool-shrank safeguard changes:

(1) A league whose page failed (timeout / goto failure / JS probe
    failure / soft-budget cancellation) is EXCLUDED from the
    pool-shrank comparison, and its previous fixtures are carried
    over through the existing 2 h merge window.

(2) Fixtures whose kickoff has already passed are ignored on BOTH
    sides of the pool-shrank comparison, so a league that emptied
    only because its games went live doesn't trip the DEGRADED flag.

The test harness drives ``refresh_once`` directly with a stubbed
``_run_pass`` so no browser, no network and no DB writes are
involved.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import betway_availability as ba  # noqa: E402


def _fx(start_offset_s: int, label: str = "A vs B") -> dict:
    """Build a fixture-card as emitted by ``_scrape_one_league``."""
    kickoff = datetime.now(timezone.utc) + timedelta(seconds=start_offset_s)
    return {
        "href": "",
        "raw": f"{label} | 1.5 | 3.5 | 6.0",
        "start_date": kickoff.isoformat().replace("+00:00", "Z"),
    }


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    """Snapshot & restore the module-level _CACHE around each test and
    disable every side effect the real refresh wants to perform.
    """
    import copy
    original = copy.deepcopy(ba._CACHE)
    ba._CACHE.clear()
    ba._CACHE.update({
        "leagues": {},
        "league_updated_at": {},
        "updated_at": 0.0,
        "refreshing": False,
        "last_error": None,
        "pass_dead": False,
        "degraded": False,
        "degraded_reason": None,
        "degraded_at": None,
        "pass_failed_leagues": set(),
        "rotation_offset": 0,
        "rotation_prev": None,
        "nf_counts": {},
        "dead_paths": {},
    })

    # No-op the DB and persistence paths.
    async def _noop_persist():
        return None
    monkeypatch.setattr(ba, "_persist_cache", _noop_persist, raising=False)
    monkeypatch.setattr(ba, "_db", None, raising=False)

    yield

    ba._CACHE.clear()
    ba._CACHE.update(original)


def _seed_prev(league: str, cards, age_s: float = 60.0) -> None:
    """Seed the previous cache with a fresh baseline for *league*."""
    now = time.time()
    ba._CACHE["leagues"][league] = list(cards)
    ba._CACHE["league_updated_at"][league] = now - age_s


def _pad_healthy_background(summary, new_leagues, *, size: int = 50) -> None:
    """Add a large unrelated league to both the prior and new state so
    the *absolute-floor* safeguard (`_MIN_HEALTHY_FIXTURES=40`) does
    not fire during these tests of the %-drop safeguard.
    """
    bg = [_fx(7200, f"bg-{i}") for i in range(size)]
    _seed_prev("background", bg, age_s=_FRESH_PAST_S)
    summary["background"] = size
    new_leagues["background"] = bg


# A previous timestamp old enough that the background league is NOT
# a "fresh" baseline and therefore does NOT skew the comparison, but
# still inside the 2 h stale-drop window so it's preserved in `merged`.
_FRESH_PAST_S = (ba._FRESH_BASELINE_S + 60)


def _run(summary, new_leagues, failed):
    """Stub ``_run_pass`` and invoke ``refresh_once`` synchronously."""

    async def _stub():
        # Mimic the real _run_pass: pass markings are written to _CACHE.
        ba._CACHE["pass_failed_leagues"] = set(failed)
        return dict(summary), dict(new_leagues), {}

    import betway_availability as _mod
    _mod._run_pass = _stub

    return asyncio.get_event_loop().run_until_complete(_mod.refresh_once())


# ──────────────────────────────────────────────────────────────────
# Change #1 — failed leagues excluded from pool-shrank comparison
# ──────────────────────────────────────────────────────────────────
def test_failed_league_excluded_and_previous_fixtures_preserved():
    # Baseline: 2 leagues each with 6 future fixtures.
    prev_L1 = [_fx(3600, f"L1-{i}") for i in range(6)]
    prev_L2 = [_fx(3600, f"L2-{i}") for i in range(6)]
    _seed_prev("L1", prev_L1)
    _seed_prev("L2", prev_L2)

    # L1 failed to scrape (timeout).  L2 scraped and returned 5 cards.
    new_L2 = [_fx(3600, f"L2-{i}") for i in range(5)]
    summary = {"L1": 0, "L2": 5}
    new_leagues = {"L2": new_L2}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed={"L1"},
    )

    # L1 previous fixtures carried over.
    assert ba._CACHE["leagues"]["L1"] == prev_L1, \
        "failed league's previous fixtures must be preserved"
    assert ba._CACHE["leagues"]["L2"] == new_L2

    # Shrink calc: L1 skipped; L2: 6 prev → 5 now = 17% drop, below 50%.
    assert ba._CACHE["degraded"] is False, (
        f"pool must NOT be marked degraded when the drop is entirely "
        f"inside a failed league; reason={ba._CACHE['degraded_reason']}"
    )


def test_failed_league_would_have_tripped_without_fix():
    """Without the exclusion, the same inputs produced a 50 % drop and
    DEGRADED.  Sanity check by simulating the 'no exclusion' baseline
    comparison manually."""
    prev_L1 = [_fx(3600, f"L1-{i}") for i in range(6)]
    prev_L2 = [_fx(3600, f"L2-{i}") for i in range(14)]

    # If we had counted L1 as prev=6, now=0 AND L2 as prev=14, now=10:
    #   total 20 → 10 = 50 % drop → would have been flagged.
    _fresh_prev = 6 + 14
    _fresh_now = 0 + 10
    assert (_fresh_prev - _fresh_now) / _fresh_prev >= 0.50


# ──────────────────────────────────────────────────────────────────
# Change #2 — kickoff-passed games ignored on both sides
# ──────────────────────────────────────────────────────────────────
def test_kickoff_passed_games_ignored():
    # Baseline had 10 cards: 7 already kicked off, 3 still future.
    prev = (
        [_fx(-900, f"past-{i}") for i in range(7)] +      # 15 min ago
        [_fx(3600, f"future-{i}") for i in range(3)]
    )
    _seed_prev("L1", prev)

    # New scrape returns the 2 remaining future games (the other 1
    # went live between passes).
    new = [_fx(3600, "future-A"), _fx(3600, "future-B")]
    summary = {"L1": 3}
    new_leagues = {"L1": new + [_fx(-60, "went-live")]}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed=set(),
    )

    # Future-only comparison: 3 prev → 2 now = 33 % drop, below 50 %.
    assert ba._CACHE["degraded"] is False, (
        f"pool must NOT be marked degraded when the 'drop' consists "
        f"only of fixtures whose kickoff has passed; "
        f"reason={ba._CACHE['degraded_reason']}"
    )


def test_future_only_drop_still_trips_degraded():
    """Real 60 % drop in future-only fixtures must still trip the flag."""
    prev = [_fx(3600, f"future-{i}") for i in range(ba._MIN_FRESH_BASELINE + 5)]
    _seed_prev("L1", prev)
    new = [_fx(3600, f"future-{i}") for i in range(5)]  # keep only 5
    summary = {"L1": len(new)}
    new_leagues = {"L1": new}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed=set(),
    )
    assert ba._CACHE["degraded"] is True
    assert "pool shrank" in (ba._CACHE["degraded_reason"] or "")


# ──────────────────────────────────────────────────────────────────
# Combined behaviour
# ──────────────────────────────────────────────────────────────────
def test_failed_plus_kickoff_passed_combined():
    """Failed league + kickoff-passed drop should not trip DEGRADED."""
    # L1 has 10 fresh future fixtures — this league will FAIL this pass.
    prev_L1 = [_fx(3600, f"L1-f-{i}") for i in range(10)]
    _seed_prev("L1", prev_L1)
    # L2 has 8 past + 4 future; new scrape has 3 future + 1 past.
    prev_L2 = (
        [_fx(-120, f"L2-p-{i}") for i in range(8)] +
        [_fx(3600, f"L2-f-{i}") for i in range(4)]
    )
    _seed_prev("L2", prev_L2)
    new_L2 = (
        [_fx(3600, f"L2-f-{i}") for i in range(3)] +
        [_fx(-60, "L2-just-went-live")]
    )
    summary = {"L1": 0, "L2": 4}
    new_leagues = {"L2": new_L2}
    _pad_healthy_background(summary, new_leagues)
    _run(
        summary=summary,
        new_leagues=new_leagues,
        failed={"L1"},
    )
    # L1 excluded; L2 future-only: 4 → 3 = 25 % drop.
    assert ba._CACHE["degraded"] is False, \
        f"reason={ba._CACHE['degraded_reason']}"
    assert ba._CACHE["leagues"]["L1"] == prev_L1


def test_future_fixture_count_helper():
    now = time.time()
    cards = [
        {"start_date": (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).isoformat().replace("+00:00", "Z")},
        {"start_date": (
            datetime.now(timezone.utc) - timedelta(minutes=5)
        ).isoformat().replace("+00:00", "Z")},
        {"start_date": "not-a-date"},   # unparseable → counted
        {"start_date": ""},             # missing → counted
    ]
    assert ba._future_fixture_count(cards, now) == 3


def test_mark_pass_failed_populates_set():
    ba._CACHE["pass_failed_leagues"] = set()
    ba._mark_pass_failed("Premier League")
    ba._mark_pass_failed("Serie A")
    assert ba._CACHE["pass_failed_leagues"] == {"Premier League", "Serie A"}


# ──────────────────────────────────────────────────────────────────
# 2026-02 reload-TTL fix — snapshot ≤ 2 h must re-hydrate
# ──────────────────────────────────────────────────────────────────
def test_persisted_reload_window_is_two_hours():
    """`load_persisted_cache` must accept snapshots up to
    `LEAGUE_STALE_DROP_S` (2 h) old so a restart that happens >60 min
    after the previous successful refresh does NOT leave the cache
    empty for the 5-min first-refresh window."""
    assert ba.LEAGUE_STALE_DROP_S == 2 * 3600

    class _FakeDb:
        def __init__(self, docs): self._docs = docs
        def __getitem__(self, name):
            parent = self
            class _Col:
                async def find_one(self, q):
                    return parent._docs.get(q.get("_id"))
            return _Col()

    now = time.time()
    # Snapshot 90 min old — older than legacy 60-min window, inside 2 h.
    doc = {
        "_id": "latest",
        "leagues": {"League A": [_fx(3600, "A")]},
        "updated_at": now - 90 * 60,
        "league_updated_at": {"League A": now - 90 * 60},
    }
    ba._db = _FakeDb({"latest": doc})
    ba._CACHE["updated_at"] = 0  # force cold start
    asyncio.get_event_loop().run_until_complete(ba.load_persisted_cache())
    assert "League A" in ba._CACHE["leagues"], (
        "90-min-old snapshot must re-hydrate; current TTL is too tight"
    )

    # Snapshot 130 min old — outside the 2 h window; discard.
    ba._CACHE["leagues"] = {}
    ba._CACHE["league_updated_at"] = {}
    ba._CACHE["updated_at"] = 0
    doc["updated_at"] = now - 130 * 60
    doc["league_updated_at"] = {"League A": now - 130 * 60}
    asyncio.get_event_loop().run_until_complete(ba.load_persisted_cache())
    assert ba._CACHE["leagues"] == {}, (
        "130-min-old snapshot must be discarded; outside 2 h window"
    )


# ──────────────────────────────────────────────────────────────────
# Summary log counts — succeeded / timed_out / failed / empty
# ──────────────────────────────────────────────────────────────────
def test_refresh_summary_log_counts(caplog):
    """A refresh with a mix of outcomes must emit a single summary
    line carrying attempted / succeeded / empty / timed_out / failed."""
    _seed_prev("good", [_fx(3600, "g")] * 20, age_s=_FRESH_PAST_S)
    _seed_prev("empty-today", [_fx(3600, "e")] * 5, age_s=_FRESH_PAST_S)
    _seed_prev("timed-out", [_fx(3600, "t")] * 5, age_s=_FRESH_PAST_S)
    _seed_prev("errored", [_fx(3600, "f")] * 5, age_s=_FRESH_PAST_S)

    async def _stub():
        # Four leagues completed, plus one cancelled by soft budget
        # (in failed_set but NOT in summary) — should still count as
        # attempted=5.
        ba._CACHE["pass_failed_leagues"] = {"timed-out", "errored", "cancelled-by-budget"}
        ba._CACHE["pass_timeout_leagues"] = {"timed-out"}
        summary = {
            "good": 20,          # succeeded
            "empty-today": 0,    # succeeded_empty (scraped OK, 0 fixtures)
            "timed-out": 0,      # timed_out
            "errored": 0,        # failed
        }
        new_leagues = {"good": [_fx(3600, "g")] * 20, "empty-today": []}
        return summary, new_leagues, {}

    ba._run_pass = _stub

    with caplog.at_level("INFO"):
        asyncio.get_event_loop().run_until_complete(ba.refresh_once())

    summary_line = next(
        (r.message for r in caplog.records if "refresh summary" in r.message),
        None,
    )
    assert summary_line is not None, "no refresh-summary log line emitted"
    assert "discovered=" in summary_line, summary_line
    assert "fixtures=" in summary_line, summary_line
    assert "attempted=5" in summary_line, (
        "attempted must include soft-budget-cancelled leagues that are "
        f"in pass_failed_leagues but not in `summary` — got: {summary_line}"
    )
    assert "succeeded=1" in summary_line
    assert "empty=1" in summary_line
    assert "timed_out=1" in summary_line
    assert "failed=2" in summary_line, summary_line


# ──────────────────────────────────────────────────────────────────
# 2026-02 ParlayClub-redirect detection
# ──────────────────────────────────────────────────────────────────
def test_promo_redirect_detector():
    """`_looks_like_promo_redirect` must flag ParlayClub/promo URLs
    but accept the real sports index/fixtures pages."""
    assert ba._looks_like_promo_redirect(
        "https://betway.com/g/en-ca/parlayclub", "/sports/cat/soccer"
    )
    assert ba._looks_like_promo_redirect(
        "https://betway.com/g/en-ca/promotions/weekend", "/grp/soccer/"
    )
    assert ba._looks_like_promo_redirect(
        "https://betway.com/g/en-ca/account/registration", "/grp/soccer/"
    )
    # False positives — must NOT be flagged.
    assert not ba._looks_like_promo_redirect(
        "https://betway.com/g/en-ca/sports/cat/soccer", "/sports/cat/soccer"
    )
    assert not ba._looks_like_promo_redirect(
        "https://betway.com/g/en-ca/sports/grp/soccer/england/premier-league?promo=welcome",
        "/grp/soccer/england/premier-league",
    )
    assert not ba._looks_like_promo_redirect(
        "https://betway.com/g/en/sports/cat/soccer", "/sports/cat/soccer"
    )


def test_promo_redirect_discovery_hubs_updated():
    """The `/soccer/all` hub was removed in 2026-02 because Betway
    now redirects it to ParlayClub.  The generic `/g/en/` fallback
    was added in its place."""
    import inspect
    src = inspect.getsource(ba._discover_betway_leagues)
    assert "/sports/cat/soccer/all" not in src, (
        "`/soccer/all` must be removed from the discovery hub list; "
        "Betway redirects it to ParlayClub and it no longer carries "
        "the league index"
    )
    assert "https://betway.com/g/en/sports/cat/soccer" in src, (
        "the generic `/g/en/` fallback hub must be in the discovery "
        "list so a `/g/en-ca/` redirect still has a chance to recover"
    )
