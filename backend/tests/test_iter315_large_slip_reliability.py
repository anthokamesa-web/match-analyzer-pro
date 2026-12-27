"""Iter 315 — large-slip reliability fixes.

Tests cover three areas:
  1. The per-leg timeout budget formula in
     ``backend/routes/betway_routes.py``.
  2. The pre-flight leg-availability filter
     (``betway_eligibility.preflight_selections``).
  3. The stuck-bets janitor
     (``betway_stuck_janitor.mark_stuck_running_bets_uncertain``).
"""
from __future__ import annotations

import asyncio
import pathlib

import pytest


BACKEND = pathlib.Path(__file__).resolve().parents[1]


# ─── 1. Timeout budget formula ─────────────────────────────────────

def test_timeout_formula_scales_for_fifteen_legs():
    """The formula ``60 + leg_count * 50`` is the iter-315 contract for a
    plain CDP/Browserless run.

    We assert the EXACT literal appears in the handler so a future
    refactor can't silently regress the budget."""
    src = (BACKEND / "routes" / "betway_routes.py").read_text()
    # The anchor comment pins the iteration; the formula must
    # appear in the same file.
    assert "Iter 315 — budget scaled to match live timings." in src
    assert "_per_leg_s = 50" in src
    assert "timeout_s = 60 + (leg_count * _per_leg_s)" in src
    # Sanity-check the numeric budget for several leg counts.
    def budget(n):
        return 60 + (n * 50)
    assert budget(1) == 110
    assert budget(5) == 310
    assert budget(10) == 560
    assert budget(15) == 810
    # The old cap of 600s is gone — 15 legs now get a real budget.
    assert budget(15) > 600


def test_timeout_formula_gives_bridge_runs_a_bigger_per_leg_budget():
    """Ticket 347646 — a Session Bridge run drives the customer's own
    Betway tab (search box + hub-scan fallback), which is slower per leg
    than the hosted Browserless session the 50s/leg figure was timed
    against.  Bridge-mode users get 90s/leg instead of 50s/leg so one
    hard-to-find leg doesn't eat the whole budget."""
    src = (BACKEND / "routes" / "betway_routes.py").read_text()
    assert "_per_leg_s = 90" in src
    assert "companion_mode(user[\"id\"])" in src
    def budget(n, per_leg):
        return 60 + (n * per_leg)
    assert budget(2, 90) == 240   # vs. 160s under the old flat 50s/leg
    assert budget(2, 50) == 160   # the pre-fix timeout that actually fired


def test_timeout_fits_inside_slot_wait_ceiling():
    """``SLOT_WAIT_HARD_CAP_S`` is still 600s; the whole slot +
    placement wait must fit inside the uvicorn graceful-shutdown
    window.  Fifteen legs = 600 + 810 = 1410s, which is well below
    the async task ceiling (``asyncio.create_task`` has no implicit
    ceiling, so this is a documentation check)."""
    src = (BACKEND / "routes" / "betway_routes.py").read_text()
    assert "SLOT_WAIT_HARD_CAP_S = 600" in src
    # Ensure the wait_for budget uses the sum.
    assert "SLOT_WAIT_HARD_CAP_S + timeout_s" in src


# ─── 2. Pre-flight leg-availability filter ─────────────────────────

class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def __aiter__(self):
        async def _gen():
            for d in self._docs:
                yield d
        return _gen()


class _FakeBetsCollection:
    def __init__(self, docs):
        self._docs = list(docs)

    def find(self, *_, **__):
        return _FakeCursor(self._docs)


class _FakeDB:
    def __init__(self, *, bet_docs=None):
        self.betway_bets = _FakeBetsCollection(bet_docs or [])


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def test_preflight_keeps_everything_when_all_available(monkeypatch):
    from betway_eligibility import preflight_selections

    async def _fake_check(_db, sel, history=None):
        return {"state": "match_listed", "reason": "ok"}

    monkeypatch.setattr(
        "betway_eligibility.check_selection_eligibility", _fake_check
    )
    async def _fake_hist(_db):
        return {}
    monkeypatch.setattr("betway_eligibility.get_history", _fake_hist)

    db = _FakeDB(bet_docs=[])
    selections = [
        {"home_team": "A", "away_team": "B",
         "league": "Premier League", "country": "England",
         "market_type": "Match Result", "pick": "home"},
        {"home_team": "C", "away_team": "D",
         "league": "La Liga", "country": "Spain",
         "market_type": "BTTS", "pick": "yes"},
    ]
    out = _run(preflight_selections(
        db, selections, allow_shorter_slip=False, min_legs=None,
    ))
    assert out["proceed"] is True
    assert len(out["kept"]) == 2
    assert out["skipped"] == []
    assert out["kept_indices"] == [0, 1]


def test_preflight_rejects_slip_when_any_unavailable_and_strict(monkeypatch):
    from betway_eligibility import preflight_selections

    async def _fake_check(_db, sel, history=None):
        if sel.get("league") == "Fake League":
            return {"state": "unavailable", "reason": "league_not_supported"}
        return {"state": "match_listed", "reason": "ok"}

    monkeypatch.setattr(
        "betway_eligibility.check_selection_eligibility", _fake_check
    )
    async def _fake_hist(_db):
        return {}
    monkeypatch.setattr("betway_eligibility.get_history", _fake_hist)

    db = _FakeDB(bet_docs=[])
    selections = [
        {"home_team": "A", "away_team": "B", "league": "Premier League",
         "country": "England", "market_type": "Match Result", "pick": "home"},
        {"home_team": "E", "away_team": "F", "league": "Fake League",
         "country": "Narnia", "market_type": "Match Result", "pick": "home"},
    ]
    out = _run(preflight_selections(
        db, selections, allow_shorter_slip=False, min_legs=None,
    ))
    # Strict mode: drop reported, but ``proceed`` is False.
    assert out["proceed"] is False
    assert len(out["skipped"]) == 1
    assert out["skipped"][0]["reason"] == "league_not_supported"
    assert out["skipped"][0]["index"] == 1


def test_preflight_drops_and_continues_when_allow_shorter_slip_true(monkeypatch):
    from betway_eligibility import preflight_selections

    async def _fake_check(_db, sel, history=None):
        if sel.get("league") == "Dead League":
            return {"state": "unavailable", "reason": "league_auto_disabled"}
        return {"state": "match_listed", "reason": "ok"}

    monkeypatch.setattr(
        "betway_eligibility.check_selection_eligibility", _fake_check
    )
    async def _fake_hist(_db):
        return {}
    monkeypatch.setattr("betway_eligibility.get_history", _fake_hist)

    db = _FakeDB(bet_docs=[])
    selections = [
        {"home_team": "A", "away_team": "B", "league": "Premier League",
         "country": "England", "market_type": "Match Result", "pick": "home"},
        {"home_team": "E", "away_team": "F", "league": "Dead League",
         "country": "Narnia", "market_type": "Match Result", "pick": "home"},
        {"home_team": "G", "away_team": "H", "league": "La Liga",
         "country": "Spain", "market_type": "BTTS", "pick": "yes"},
    ]
    out = _run(preflight_selections(
        db, selections, allow_shorter_slip=True, min_legs=2,
    ))
    assert out["proceed"] is True
    assert len(out["kept"]) == 2
    assert out["kept_indices"] == [0, 2]
    assert len(out["skipped"]) == 1
    assert out["skipped"][0]["reason"] == "league_auto_disabled"
    assert out["min_legs"] == 2


def test_preflight_fails_when_kept_below_min_legs(monkeypatch):
    from betway_eligibility import preflight_selections

    async def _fake_check(_db, sel, history=None):
        if sel.get("league") in ("L1", "L2"):
            return {"state": "unavailable", "reason": "league_not_supported"}
        return {"state": "match_listed", "reason": "ok"}

    monkeypatch.setattr(
        "betway_eligibility.check_selection_eligibility", _fake_check
    )
    async def _fake_hist(_db):
        return {}
    monkeypatch.setattr("betway_eligibility.get_history", _fake_hist)

    db = _FakeDB(bet_docs=[])
    selections = [
        {"home_team": "A", "away_team": "B", "league": "L1",
         "country": "X", "market_type": "Match Result", "pick": "home"},
        {"home_team": "C", "away_team": "D", "league": "L2",
         "country": "X", "market_type": "Match Result", "pick": "home"},
        {"home_team": "E", "away_team": "F", "league": "Premier League",
         "country": "England", "market_type": "Match Result", "pick": "home"},
    ]
    out = _run(preflight_selections(
        db, selections, allow_shorter_slip=True, min_legs=3,
    ))
    assert out["proceed"] is False
    assert len(out["kept"]) == 1  # below floor
    assert len(out["skipped"]) == 2
    assert out["min_legs"] == 3


def test_preflight_drops_ht_leg_when_memo_marks_league_unavailable(monkeypatch):
    """A prior ``betway_bets`` doc with ``skipped_selections[].reason
    == 'ht_subtab_not_found'`` for a league forbids new HT legs in
    that league."""
    from betway_eligibility import preflight_selections
    from datetime import datetime, timezone

    async def _fake_check(_db, sel, history=None):
        return {"state": "match_listed", "reason": "ok"}

    monkeypatch.setattr(
        "betway_eligibility.check_selection_eligibility", _fake_check
    )
    async def _fake_hist(_db):
        return {}
    monkeypatch.setattr("betway_eligibility.get_history", _fake_hist)

    # Seed a prior run that failed HT for Premier League.
    db = _FakeDB(bet_docs=[
        {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "skipped_selections": [
                {"reason": "ht_subtab_not_found",
                 "league": "Premier League", "country": "England"},
            ],
        },
    ])

    selections = [
        {"home_team": "A", "away_team": "B", "league": "Premier League",
         "country": "England", "market_type": "HT Match Result",
         "pick": "home"},
        {"home_team": "C", "away_team": "D", "league": "La Liga",
         "country": "Spain", "market_type": "BTTS", "pick": "yes"},
    ]
    out = _run(preflight_selections(
        db, selections, allow_shorter_slip=True, min_legs=1,
    ))
    assert out["proceed"] is True
    assert len(out["kept"]) == 1
    assert out["kept_indices"] == [1]
    assert len(out["skipped"]) == 1
    assert out["skipped"][0]["reason"] == "ht_subtab_not_found"
    assert out["skipped"][0]["market_label"] == "HT Match Result"


def test_preflight_keeps_non_ht_leg_even_when_league_memoed_ht_bad(monkeypatch):
    """The HT memo only blocks HT markets — a regular Match Result
    leg in the same league stays on the slip."""
    from betway_eligibility import preflight_selections
    from datetime import datetime, timezone

    async def _fake_check(_db, sel, history=None):
        return {"state": "match_listed", "reason": "ok"}

    monkeypatch.setattr(
        "betway_eligibility.check_selection_eligibility", _fake_check
    )
    async def _fake_hist(_db):
        return {}
    monkeypatch.setattr("betway_eligibility.get_history", _fake_hist)

    db = _FakeDB(bet_docs=[
        {
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "skipped_selections": [
                {"reason": "ht_subtab_not_found",
                 "league": "Serie A", "country": "Italy"},
            ],
        },
    ])

    selections = [
        {"home_team": "A", "away_team": "B", "league": "Serie A",
         "country": "Italy", "market_type": "Match Result",
         "pick": "home"},
    ]
    out = _run(preflight_selections(
        db, selections, allow_shorter_slip=False, min_legs=None,
    ))
    assert out["proceed"] is True
    assert len(out["kept"]) == 1
    assert out["skipped"] == []


# ─── 3. Stuck-bets janitor ─────────────────────────────────────────

class _UpdateManyResult:
    def __init__(self, matched: int, modified: int):
        self.matched_count = matched
        self.modified_count = modified


class _JanitorBets:
    """Minimal Mongo collection stub recording the last update_many call."""

    def __init__(self):
        self.last_query = None
        self.last_update = None
        self._matched = 0
        self._modified = 0

    async def update_many(self, query, update):
        self.last_query = query
        self.last_update = update
        return _UpdateManyResult(self._matched, self._modified)


class _JanitorDB:
    def __init__(self, *, matched=0, modified=0):
        self.betway_bets = _JanitorBets()
        self.betway_bets._matched = matched
        self.betway_bets._modified = modified


def test_janitor_reaps_running_bets_older_than_threshold():
    from betway_stuck_janitor import (
        mark_stuck_running_bets_uncertain,
        STUCK_THRESHOLD_MINUTES,
        UNCERTAIN_MESSAGE,
    )

    db = _JanitorDB(matched=3, modified=3)
    summary = _run(mark_stuck_running_bets_uncertain(db))
    assert summary["matched"] == 3
    assert summary["modified"] == 3
    assert summary["threshold_minutes"] == STUCK_THRESHOLD_MINUTES
    # Query targets stuck running bets.
    q = db.betway_bets.last_query
    assert q["status"] == {"$in": ["running"]}
    assert "updated_at" in q and "$lt" in q["updated_at"]
    # Update flips to uncertain with the exact message.
    u = db.betway_bets.last_update
    set_payload = u["$set"]
    assert set_payload["status"] == "uncertain"
    assert set_payload["message"] == UNCERTAIN_MESSAGE
    assert set_payload["progress"]["detail"] == UNCERTAIN_MESSAGE
    assert set_payload["stage"] == "stuck_run_reaped"
    assert "reaped_at" in set_payload


def test_janitor_threshold_is_twenty_minutes():
    from betway_stuck_janitor import STUCK_THRESHOLD_MINUTES
    assert STUCK_THRESHOLD_MINUTES == 20


def test_janitor_message_matches_spec():
    """Iter 315 spec: ``Previous run was interrupted - check Betway
    before resubmitting``."""
    from betway_stuck_janitor import UNCERTAIN_MESSAGE
    assert UNCERTAIN_MESSAGE == (
        "Previous run was interrupted - check Betway before resubmitting"
    )


def test_janitor_swallows_mongo_errors_and_returns_summary():
    from betway_stuck_janitor import mark_stuck_running_bets_uncertain

    class _BrokenBets:
        async def update_many(self, *_, **__):
            raise RuntimeError("Mongo unreachable")

    class _BrokenDB:
        def __init__(self):
            self.betway_bets = _BrokenBets()

    summary = _run(mark_stuck_running_bets_uncertain(_BrokenDB()))
    assert summary["matched"] == 0
    assert summary["modified"] == 0
    assert "error" in summary


# ─── 4. Payload schema has the new fields ──────────────────────────

def test_payload_schema_exposes_allow_shorter_slip_and_min_legs():
    from routes.betway_routes import BetwayParlayIn
    fields = BetwayParlayIn.model_fields
    assert "allow_shorter_slip" in fields
    assert "min_legs" in fields
    # Defaults preserve existing behaviour.
    assert fields["allow_shorter_slip"].default is False
    assert fields["min_legs"].default is None


def test_payload_action_accepts_preview_and_verify_only():
    from routes.betway_routes import BetwayParlayIn
    from pydantic import ValidationError

    # Build a minimal valid payload for each action alias.
    base = dict(
        stake=1.0, bet_type="accumulator",
        selections=[{
            "home_team": "A", "away_team": "B",
            "market_label": "Match Result", "pick": "home",
            "league": "L", "country": "C",
        }],
        accepted_disclaimer=True,
    )
    for action in ("place", "booking_code", "verify_only", "preview"):
        p = BetwayParlayIn(**base, action=action)
        assert p.action == action
    with pytest.raises(ValidationError):
        BetwayParlayIn(**base, action="bogus_action")
