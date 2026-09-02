"""Iter 76 — Split BTTS + HT BTTS Yes vs No in the Accuracy dashboard.

Post-Iter-75, "Both Teams to Score (BTTS)" contains a mix of:
    Yes - Both Teams to Score  (Poisson path)  → 56.4% hit
    Yes                        (legacy)         → 49.1% hit
    No - At Least One Team ...  (Poisson path)  → 54.8% hit
    No - Both Teams Won't Score (removed flip)  → 43.1% hit (legacy)
    No                         (legacy)         → 53.4% hit

Aggregating them all under a single "BTTS" row hides the gap.  Iter 76
splits them into four dashboard rows: BTTS Yes / BTTS No / HT BTTS Yes /
HT BTTS No — every other market passes through unchanged.
"""
import asyncio

import accuracy_tracker as at


def test_display_key_btts_yes():
    assert at._display_market_key("Both Teams to Score (BTTS)", "Yes - Both Teams to Score") == "BTTS Yes"
    assert at._display_market_key("Both Teams to Score (BTTS)", "Yes") == "BTTS Yes"


def test_display_key_btts_no():
    assert at._display_market_key("Both Teams to Score (BTTS)", "No - Both Teams Won't Score") == "BTTS No"
    assert at._display_market_key("Both Teams to Score (BTTS)", "No - At Least One Team Fails to Score") == "BTTS No"
    assert at._display_market_key("Both Teams to Score (BTTS)", "No") == "BTTS No"


def test_display_key_ht_btts_yes_no():
    assert at._display_market_key("HT BTTS", "Yes") == "HT BTTS Yes"
    assert at._display_market_key("HT BTTS", "No") == "HT BTTS No"


def test_display_key_other_markets_pass_through():
    """Only BTTS + HT BTTS get split.  Every other market keeps its
    raw label so existing filters, calibration tables and profile
    lookups keep working."""
    assert at._display_market_key("Double Chance", "Home Win or Draw") == "Double Chance"
    assert at._display_market_key("1X2 Match Result", "Home Win") == "1X2 Match Result"
    assert at._display_market_key("Over/Under 2.5", "Over 2.5") == "Over/Under 2.5"
    assert at._display_market_key("Correct Score", "1-1") == "Correct Score"


def test_display_key_unknown_direction_falls_back():
    """A weird prediction that isn't obviously Yes or No keeps the
    generic label — avoids a Yes/No/Unknown three-way split."""
    assert at._display_market_key("Both Teams to Score (BTTS)", "") == "Both Teams to Score (BTTS)"
    assert at._display_market_key("Both Teams to Score (BTTS)", None) == "Both Teams to Score (BTTS)"


# ── End-to-end aggregation ──────────────────────────────────────────

class _FakeCursor:
    def __init__(self, docs):
        self._docs = docs

    def __aiter__(self):
        async def _it():
            for d in self._docs:
                yield d
        return _it()


class _FakeColl:
    def __init__(self, docs):
        self._docs = docs

    def find(self, *_a, **_k):
        return _FakeCursor(self._docs)


class _Writable:
    async def update_one(self, *a, **k):
        return None


class _FakeDB:
    def __init__(self, docs):
        self.prediction_results = _FakeColl(docs)
        self.market_settings = _FakeColl([])
        self.accuracy_summary = _Writable()


def _live_doc(mt, pred, hit):
    return {
        "fixture_id": 1,
        "settled_at": "2026-09-01T18:00:00+00:00",
        "results": [{"market_type": mt, "prediction": pred, "outcome": hit}],
    }


def _monkeypatch_market_settings(monkeypatch):
    async def _no_disabled(db, engine):
        return set()
    monkeypatch.setattr("market_settings.get_disabled_markets", _no_disabled)


def test_summary_splits_btts_yes_and_no(monkeypatch):
    _monkeypatch_market_settings(monkeypatch)
    docs = []
    # 10 Yes picks → 7 hits
    for i in range(10):
        docs.append(_live_doc("Both Teams to Score (BTTS)", "Yes - Both Teams to Score", i < 7))
    # 10 No picks → 3 hits
    for i in range(10):
        docs.append(_live_doc("Both Teams to Score (BTTS)", "No - At Least One Team Fails to Score", i < 3))
    db = _FakeDB(docs)
    summary = asyncio.run(at.rebuild_accuracy_summary(db))
    by = summary["by_market"]
    assert by["BTTS Yes"] == {"total": 10, "correct": 7, "accuracy": 70.0}
    assert by["BTTS No"] == {"total": 10, "correct": 3, "accuracy": 30.0}
    # Legacy single row should NOT appear.
    assert "Both Teams to Score (BTTS)" not in by


def test_track_record_splits_ht_btts_yes_and_no(monkeypatch):
    _monkeypatch_market_settings(monkeypatch)
    docs = []
    # 12 HT BTTS Yes → 5 hits
    for i in range(12):
        docs.append(_live_doc("HT BTTS", "Yes", i < 5))
    # 8 HT BTTS No → 6 hits
    for i in range(8):
        docs.append(_live_doc("HT BTTS", "No", i < 6))
    db = _FakeDB(docs)
    tr = asyncio.run(at.get_track_record(db, days=365))
    by = tr["by_market"]
    assert by["HT BTTS Yes"] == {"settled": 12, "won": 5, "win_rate": round(5/12*100, 1)}
    assert by["HT BTTS No"] == {"settled":  8, "won": 6, "win_rate": 75.0}
    assert "HT BTTS" not in by


def test_other_markets_unchanged_in_summary(monkeypatch):
    _monkeypatch_market_settings(monkeypatch)
    docs = []
    for i in range(5):
        docs.append(_live_doc("Double Chance", "Home Win or Draw", i < 4))
    db = _FakeDB(docs)
    summary = asyncio.run(at.rebuild_accuracy_summary(db))
    assert summary["by_market"]["Double Chance"] == {"total": 5, "correct": 4, "accuracy": 80.0}
