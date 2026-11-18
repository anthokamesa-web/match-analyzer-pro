"""Iter 297 — slip_leg_missing: distinguish unreadable from empty.

Scenarios:

  1. **Collapsed slip** (no wager-field, no visible cards, no rail) —
     ``_read_slip_state`` returns ``status="empty"`` with
     ``count=0``.
  2. **Delayed rendering** — probe fallback: wager-field hasn't
     hydrated but a visible card is present → we still parse the
     parlay and return ``status="parlay"``.
  3. **Same Game Parlay** actual layout — the comma-separated name
     line is missing; names live under nested ``bet-name`` nodes.
     ``_read_slip_state`` discovers them and returns ``kind="sgp"``
     with the correct ``count`` and ``selection_names``.
  4. **Genuinely missing selections** — wager-field present but
     ``N Pick Parlay`` header missing and no bet-name node →
     ``status="unreadable"`` with ``count=None``.  Previous
     behaviour returned ``count=0`` ("empty"), masking the layout
     drift.
  5. **``_sanitize_slip_diag``** strips PII-adjacent fields and
     keeps structural ones.
  6. **``_wait_slip_settle`` never accepts ``unreadable``** as a
     terminal reading (even when ``expected == 0``).
  7. **Pre-place verifier abort shape** — unreadable readings
     surface a dedicated ``stage == "slip_unreadable"`` message
     distinct from genuine ``slip_verify_failed``, so the operator
     can tell layout drift from pick-missing.

The probe JS is injected into a stub ``page.evaluate`` by swapping
the implementation at run-time; no Playwright / Betway is touched.
"""
from __future__ import annotations

import asyncio
import inspect
import pytest

import betway_automation as ba


class FakePage:
    """Minimum surface ``_read_slip_state`` / ``_wait_slip_settle``
    need.

    Iter 308 — the patched ``_ensure_slip_open`` emits a first
    ``evaluate`` for its is-open probe and (when the control is
    present) one more ``evaluate`` per poll-tick until expansion
    or the poll-timeout.  The test sequences describe what the
    MAIN reader probe returns; we classify each ``evaluate`` call
    by JS fingerprint so sequences stay compact:

      * is-open probe → the first line contains ``roots`` /
        ``visible(r) &&`` — we always return ``False`` so the
        helper tries to open.  (If sequences want to pretend the
        slip was already open they can pass ``True`` as the first
        element.)
      * main reader probe → returns the next queued reading.
    """

    def __init__(self, sequence):
        self._seq = list(sequence)

    async def evaluate(self, js):
        js_lc = js or ""
        # is-open probe fingerprint (from the patched helper).
        # Iter 313 — the main reader probe also contains
        # ``visible = el =>`` so we additionally require tokens
        # that ONLY appear in the _ensure_slip_open probe to
        # avoid mis-classifying the main probe when SKIP_SLIP_
        # EXPAND is on (in which case _ensure_slip_open never
        # fires and the first evaluate IS the main probe).
        is_open_probe = (
            "roots.some" in js_lc
            and "const content" in js_lc
        )
        if is_open_probe:
            # When a sequence starts with ``True`` / ``False`` /
            # ``None``, consume it as the is-open answer;
            # otherwise default to ``False`` so the helper opens.
            if self._seq and isinstance(self._seq[0], (bool, type(None))):
                v = self._seq.pop(0)
                return bool(v) if v is not None else False
            return False
        # Iter 313 — when SKIP_SLIP_EXPAND is on, _ensure_slip_open
        # never fires.  A leading ``True`` / ``False`` / ``None``
        # was there as the is-open answer; consume it silently so
        # the next element (the real reading) is served to the
        # main probe.
        if self._seq and isinstance(self._seq[0], (bool, type(None))):
            self._seq.pop(0)
        # Main reader probe or any other evaluate — return the
        # next queued dict.
        if not self._seq:
            return {
                "count": 0, "selection_names": [],
                "mode": "none", "kind": None, "status": "empty",
                "combined_american": None, "raw_text": "", "diag": {},
            }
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


# ─── 1 + 4) empty vs unreadable distinction ──────────────────────

def test_empty_slip_returns_status_empty():
    reading = {
        "count": 0, "selection_names": [], "mode": "none", "kind": None,
        "status": "empty",
        "combined_american": None, "raw_text": "",
        "diag": {"wager_field": False, "card_candidates": 0,
                 "rail_candidates": 1, "rail_empty_hint": True},
    }
    p = FakePage([False, reading])  # first call = "expand" (no-op), second = probe
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "empty"
    assert out["count"] == 0


def test_unreadable_slip_is_distinct_from_empty():
    """A wager-field or card is present but we couldn't parse the
    layout — status MUST be ``unreadable`` and ``count`` MUST be
    ``None``."""
    reading = {
        "count": None, "selection_names": [], "mode": "none", "kind": None,
        "status": "unreadable",
        "combined_american": None, "raw_text": "Something weird",
        "diag": {"wager_field": True, "card_candidates": 0,
                 "reason": "layout_unrecognised"},
    }
    p = FakePage([False, reading])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "unreadable"
    assert out["count"] is None


# ─── 2) Delayed rendering (visible card without wager-field) ─────

def test_delayed_render_parlay_still_parsed():
    reading = {
        "count": 3, "selection_names": ["Home win", "Over 2.5", "BTTS yes"],
        "mode": "betslip", "kind": "parlay", "status": "parlay",
        "combined_american": "+450", "raw_text": "3 Pick Parlay\n+450\nHome win, Over 2.5, BTTS yes",
        "diag": {"wager_field": False, "card_candidates": 1},
    }
    p = FakePage([False, reading])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "parlay"
    assert out["count"] == 3
    assert len(out["selection_names"]) == 3


# ─── 3) Same Game Parlay layout ──────────────────────────────────

def test_sgp_layout_parsed_as_kind_sgp():
    reading = {
        "count": 2, "selection_names": ["Home Win", "Over 2.5"],
        "mode": "betslip", "kind": "sgp", "status": "parlay",
        "combined_american": "+260",
        "raw_text": "2 Pick Same Game Parlay\n+260\nHome Win, Over 2.5",
        "diag": {"wager_field": True, "card_candidates": 1,
                 "card_testid": "sgp_arsenal_chelsea",
                 "sgp_selector": "nested-bet-name"},
    }
    p = FakePage([False, reading])
    out = asyncio.get_event_loop().run_until_complete(ba._read_slip_state(p))
    assert out["status"] == "parlay"
    assert out["kind"] == "sgp"
    assert out["count"] == 2


# ─── 5) _sanitize_slip_diag ──────────────────────────────────────

def test_sanitize_slip_diag_keeps_structural_strips_unknown():
    slip = {
        "status": "unreadable", "count": None, "kind": None,
        "mode": "none",
        "selection_names": ["a", "b"], "raw_text": "xx" * 20,
        "combined_american": None,
        "diag": {
            "wager_field": True, "card_candidates": 0,
            "rail_candidates": 1, "rail_empty_hint": False,
            "reason": "layout_unrecognised",
            "_secret_user_wager": "never log me",
        },
    }
    out = ba._sanitize_slip_diag(slip)
    assert out["status"] == "unreadable"
    assert out["count"] is None
    assert out["selection_names_count"] == 2
    assert out["raw_text_len"] == 40
    # Structural fields kept, unknown fields dropped.
    assert "wager_field" in out["diag"]
    assert "reason" in out["diag"]
    assert "_secret_user_wager" not in out["diag"]


# ─── 6) _wait_slip_settle never accepts unreadable ───────────────

def test_wait_slip_settle_retries_past_unreadable():
    unreadable = {
        "count": None, "status": "unreadable", "selection_names": [],
        "mode": "none", "kind": None, "combined_american": None,
        "raw_text": "", "diag": {"reason": "layout_unrecognised"},
    }
    good = {
        "count": 2, "status": "parlay", "selection_names": ["A", "B"],
        "mode": "betslip", "kind": "parlay", "combined_american": "+300",
        "raw_text": "2 Pick Parlay\n+300\nA, B",
        "diag": {"wager_field": True, "card_candidates": 1},
    }

    # Each _read_slip_state call does two evaluate() calls (expand + probe).
    # Build a sequence of (expand, probe) pairs.
    p = FakePage([False, unreadable, False, unreadable, False, good])
    out = asyncio.get_event_loop().run_until_complete(
        ba._wait_slip_settle(p, expected=2, timeout=2.0, interval=0.05)
    )
    assert out["status"] == "parlay"
    assert out["count"] == 2


def test_wait_slip_settle_does_not_accept_unreadable_even_when_expected_zero():
    """A caller passing expected=0 must NOT get an ``unreadable``
    reading mistaken for "settled on empty"."""
    unreadable = {
        "count": None, "status": "unreadable", "selection_names": [],
        "mode": "none", "kind": None, "combined_american": None,
        "raw_text": "", "diag": {"reason": "layout_unrecognised"},
    }
    empty = {
        "count": 0, "status": "empty", "selection_names": [],
        "mode": "none", "kind": None, "combined_american": None,
        "raw_text": "", "diag": {"rail_candidates": 1, "rail_empty_hint": True},
    }
    p = FakePage([False, unreadable, False, empty])
    out = asyncio.get_event_loop().run_until_complete(
        ba._wait_slip_settle(p, expected=0, timeout=2.0, interval=0.05)
    )
    assert out["status"] == "empty"


# ─── 7) Pre-place verifier: unreadable → dedicated stage ─────────

def test_pre_place_verifier_source_distinguishes_unreadable_from_empty():
    src = inspect.getsource(ba._run)
    assert 'slip_status == "unreadable"' in src
    assert 'result["stage"] = (' in src
    # "slip_unreadable" stage is used for layout drift.
    assert '"slip_unreadable"' in src
    # Empty slip is called out with its own message.
    assert "Betway slip is empty" in src


def test_abort_captures_screenshot_before_clear_via_source():
    src = inspect.getsource(ba._run)
    # _pre_clear_shot (the sanitised screenshot) must be captured
    # BEFORE _clear_betslip is invoked in the ABORT path.
    # Iter 308 — the abort block also saves a Mongo artifact
    # (slip outerHTML + screenshot) BETWEEN the screenshot
    # capture and the slip-clear.  Iter 309 widened it further
    # (artifact now runs on EVERY abort + the outerHTML probe
    # grew its visibility helper).  Allow 6500 chars.
    abort_block = src.split("[slip-state] ABORT")[1][:6500]
    # Screenshot captured before _clear_betslip call.
    i_shot = abort_block.find("_pre_clear_shot = await _screenshot_b64")
    i_clear = abort_block.find("_clear_betslip(page)")
    assert i_shot >= 0 and i_clear >= 0, abort_block[:600]
    assert i_shot < i_clear, "screenshot must be taken BEFORE slip clear"


def test_all_or_nothing_still_enforced_via_source():
    src = inspect.getsource(ba._run)
    # require_all_legs + skipped + added>0 guard is unchanged.
    assert "require_all_legs and skipped and added > 0" in src
    assert "incomplete_slip" in src
