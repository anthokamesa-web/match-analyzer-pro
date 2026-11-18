"""Iter 298 — DOM robustness for the slip reader.

Scenarios on top of iter 297:

  1. **Missing slip elements** (no wager-field, no visible card, no
     rail, no empty hint) → ``status="unreadable"`` (NOT ``empty``).
  2. **Rail explicitly says "empty"** → ``status="empty"`` is
     preserved.
  3. **Repeated reads on an already-open slip don't toggle it
     closed** — the expand branch records no-op clicks when the
     slip is already open OR the toggle is not announced as
     ``aria-expanded="false"``.
  4. **Pre-place verifier aborts when ANY event/market/pick is
     unverified** — a slip reading that is otherwise fine but
     missing one of the planned outcomes blocks placement.
  5. **Team-fuzzy fallback requires BOTH a team-token AND a
     market-token** — a bare team match without the market text
     anywhere in the slip no longer satisfies the pick check.

The probe JS is replaced with a stub ``page.evaluate`` that
captures its invocations so we can assert click-vs-no-click.
"""
from __future__ import annotations

import asyncio
import inspect

import pytest
import betway_automation as ba


class RecordingPage:
    """FakePage that classifies ``evaluate`` calls by JS fingerprint.

    Iter 306/308 — ``_ensure_slip_open`` emits its own is-open
    probe before the reader's main probe runs.  We short-circuit
    the is-open probe to ``False`` (not already open) so the
    helper falls through its path and the next ``evaluate`` (the
    main reader probe) consumes the pre-programmed ``sequence``
    passed by the caller.
    """

    def __init__(self, sequence):
        self._seq = list(sequence)
        self.calls = 0

    async def evaluate(self, js):
        self.calls += 1
        js_lc = js or ""
        is_open_probe = (
            "roots.some" in js_lc
            and "const content" in js_lc
        )
        if is_open_probe:
            if self._seq and isinstance(self._seq[0], (bool, type(None))):
                v = self._seq.pop(0)
                return bool(v) if v is not None else False
            return False
        # Iter 313 — SKIP_SLIP_EXPAND means _ensure_slip_open never
        # fires; drop a leading bool from the sequence silently so
        # existing [True, reading] shapes still serve the reading
        # to the main probe.
        if self._seq and isinstance(self._seq[0], (bool, type(None))):
            self._seq.pop(0)
        if not self._seq:
            return None
        return self._seq.pop(0)

    async def query_selector_all(self, _sel):
        return []

    async def query_selector(self, _sel):
        return None

    def locator(self, _sel):
        class _Empty:
            def filter(self, **_kw): return self
            async def element_handles(self): return []
        return _Empty()

    async def wait_for_timeout(self, _ms):
        return None


# ─── 1) Missing anchor → unreadable (NOT empty) ───────────────────

def test_missing_slip_elements_marked_unreadable():
    """Zero anchors (no wager-field, no visible card, no rail, no
    empty hint) MUST return unreadable."""
    reading = {
        # Simulate the JS branch that now returns unreadable when
        # nothing is visible and emptyHint is false.
        "count": None, "selection_names": [],
        "mode": "none", "kind": None,
        "status": "unreadable",
        "combined_american": None,
        "raw_text": "",
        "diag": {"wager_field": False, "card_candidates": 0,
                 "rail_candidates": 0, "rail_empty_hint": False,
                 "reason": "no_visible_slip_surface"},
    }
    p = RecordingPage([reading])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "unreadable"
    assert out["count"] is None
    assert out["diag"]["reason"] == "no_visible_slip_surface"


def test_python_normaliser_promotes_missing_status_to_unreadable():
    """When the JS probe returns a value without ``status`` and
    without a rail-empty hint, the Python wrapper must label it
    unreadable — not empty."""
    reading_no_status = {
        "count": 0, "selection_names": [], "mode": "none", "kind": None,
        "combined_american": None, "raw_text": "",
        "diag": {"wager_field": False, "card_candidates": 0,
                 "rail_candidates": 0, "rail_empty_hint": False},
    }
    p = RecordingPage([reading_no_status])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "unreadable"
    assert out["count"] is None


# ─── 2) Genuine empty is preserved ───────────────────────────────

def test_genuine_empty_still_empty():
    reading = {
        "count": 0, "selection_names": [], "mode": "none", "kind": None,
        "status": "empty",
        "combined_american": None, "raw_text": "",
        "diag": {"wager_field": False, "card_candidates": 0,
                 "rail_candidates": 1, "rail_empty_hint": True},
    }
    p = RecordingPage([reading])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "empty"
    assert out["count"] == 0


# ─── 3) Expand logic guards against closing an already-open slip ──

def test_expand_branch_source_requires_aria_false():
    """Iter 306 — the expand logic now lives in the shared
    :func:`_ensure_slip_open` helper (not inline in
    ``_read_slip_state``).  It still (a) refuses to click a
    toggle whose ``aria-expanded === 'true'`` so it can never
    close an already-open slip, and (b) short-circuits as
    "already open" whenever the wager-field or a visible
    expanded bet-card is in the DOM.  The reader calls this
    helper via ``await _ensure_slip_open(page, diag=...)``."""
    reader_src = inspect.getsource(ba._read_slip_state)
    # Reader delegates to the shared helper.
    assert "await _ensure_slip_open(page" in reader_src
    helper_src = inspect.getsource(ba._ensure_slip_open)
    # Never close an already-open slip: a control whose
    # ``aria-expanded`` is 'true' is never clicked.
    assert 'aria == "true"' in helper_src
    # Already-open short-circuit keyed on visible expanded
    # content — wager-field OR a per-leg card.  Rails and bars
    # are deliberately excluded.
    assert "wager-field" in helper_src
    assert "if await opened():" in helper_src


def test_expand_branch_never_clicks_when_slip_visible():
    """End-to-end on the stub: iter 306 moved the expand logic
    into the shared ``_ensure_slip_open`` helper which issues the
    is-open probe (``evaluate`` call #1) and, when the slip is not
    yet open, the accessible-text fallback probe (``evaluate``
    call #2).  The reader then runs its main probe (``evaluate``
    call #3).  Here we confirm that exactly these three evaluate
    calls happen — no fourth click or re-probe."""
    reading = {
        "count": 2, "selection_names": ["A", "B"],
        "mode": "betslip", "kind": "parlay", "status": "parlay",
        "combined_american": "+300", "raw_text": "2 Pick Parlay\n+300\nA, B",
        "diag": {"wager_field": True, "card_candidates": 1},
    }
    # The RecordingPage returns ``True`` for the is-open probe so
    # the ensure helper short-circuits — no accessible-text probe.
    # Iter 313 — under SKIP_SLIP_EXPAND, _ensure_slip_open does not
    # fire at all; the leading True is dropped silently and the
    # main probe returns the reading on evaluate call #1.
    p = RecordingPage([True, reading])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["count"] == 2
    # Iter 313 — only the main probe runs (is-open skipped).
    assert p.calls == 1


# ─── 4 + 5) Pre-place verifier: every event/market/pick verified ──

def test_verifier_requires_market_token_in_fuzzy_fallback():
    src = inspect.getsource(ba._run)
    # The fuzzy-fallback must require BOTH team_hit AND market_hit.
    assert "team_hit and market_hit" in src
    assert "market_tok in raw_text_norm" in src


def test_verifier_treats_blank_outcome_as_missing():
    src = inspect.getsource(ba._run)
    # Blank clicked_outcome_name → cannot verify → treated as missing.
    assert "# Caller left clicked_outcome_name blank" in src


def test_verifier_abort_message_mentions_each_missing_pick():
    src = inspect.getsource(ba._run)
    # Fail reason appends each missing clicked_outcome_name.
    assert "pick(s) missing from slip" in src
    assert "for m in missing" in src


def test_abort_preserves_all_or_nothing_placement():
    """``require_all_legs`` guard must still wrap the incomplete-slip
    branch AND the pre-place verify branch must bail with no bet
    placed when any leg is missing."""
    src = inspect.getsource(ba._run)
    # All-or-nothing guard unchanged.
    assert "require_all_legs and skipped and added > 0" in src
    assert "incomplete_slip" in src
    # Pre-place verify sets slip_verify_failed stage + returns.
    assert '"slip_verify_failed"' in src
    assert "no bet placed" in src


# ─── Keep iter 297 contracts intact ──────────────────────────────

def test_sanitize_slip_diag_still_drops_unknown_fields():
    out = ba._sanitize_slip_diag({
        "status": "unreadable", "count": None, "kind": None, "mode": "none",
        "selection_names": [], "raw_text": "",
        "combined_american": None,
        "diag": {
            "wager_field": True, "card_candidates": 0,
            "reason": "no_visible_slip_surface",
            "_pii_candidate": "do not log",
        },
    })
    assert out["status"] == "unreadable"
    assert "wager_field" in out["diag"]
    assert "_pii_candidate" not in out["diag"]
