"""Iter 74 — Live-only accuracy filter.

The Iter 71 historical-seasons backfill wrote ~415k API-Sports fixtures
into `db.prediction_results` with `origin: "historical_backfill"` and
~22 rows per doc — one row per (market, outcome) pair.  That gives the
profile aggregator the base rates it needs for shrunk_acc / calibration.

But those rows are NOT algorithm picks — they're synthetic market
outcomes.  When mixed into the public accuracy displays they collapsed
every market to its natural base rate:

    1X2 Match Result       33.4%   (1 of 3 outcomes hit)
    Both Teams to Score    50.0%   (1 of 2)
    Double Chance          66.7%   (2 of 3)
    Over/Under 2.5         50.0%
    HT Result              33.4%
    HT BTTS                50.4%

These tests lock the live-only filter that `rebuild_accuracy_summary`
and `get_track_record` now apply, so the numbers on the Accuracy page
represent ALGORITHM hit rate (post-fix DC 70.5%, HT BTTS 70.2%, HT O/U
0.5 65.7%, DNB 61.9%) instead of market base rates.
"""
import asyncio
from datetime import datetime, timezone, timedelta

import pytest


class _FakeCollection:
    def __init__(self, docs):
        self._docs = docs

    def find(self, filt, proj=None):
        # Emulate mongo's `$ne` clause used by the live-only filter.
        origin_filter = (filt or {}).get("origin", {})
        exclude = origin_filter.get("$ne") if isinstance(origin_filter, dict) else None
        settled = (filt or {}).get("settled_at", {})
        settled_gte = settled.get("$gte") if isinstance(settled, dict) else None
        matched = []
        for d in self._docs:
            if exclude is not None and d.get("origin") == exclude:
                continue
            if settled_gte is not None and (d.get("settled_at") or "") < settled_gte:
                continue
            matched.append(d)

        async def _iter():
            for d in matched:
                yield d

        class _Cursor:
            def __init__(self, gen):
                self._gen = gen

            def __aiter__(self):
                return self._gen

        return _Cursor(_iter())


class _FakeDB:
    def __init__(self, docs):
        self.prediction_results = _FakeCollection(docs)
        self.market_settings = _FakeCollection([])
        # Stub `accuracy_summary` for the summary rebuild write step.
        class _Writable:
            async def update_one(self, *a, **k):
                return None

        self.accuracy_summary = _Writable()


def _backfill_doc(fx_num: int, ha=1, aa=0, ht_h=0, ht_a=0):
    """Synthetic historical-backfill doc — same layout as
    `historical_seasons_backfill._write_fixtures_bulk`."""
    winner = "Home Win" if ha > aa else ("Away Win" if ha < aa else "Draw")
    results = []
    # 1X2 — 3 rows, only 1 True
    for pred in ("Home Win", "Draw", "Away Win"):
        results.append({"market_type": "1X2 Match Result", "prediction": pred, "outcome": pred == winner})
    # BTTS — 2 rows, 1 True
    btts = ha > 0 and aa > 0
    results.append({"market_type": "Both Teams to Score (BTTS)", "prediction": "Yes", "outcome": btts})
    results.append({"market_type": "Both Teams to Score (BTTS)", "prediction": "No",  "outcome": not btts})
    # Double Chance — 3 rows, exactly 2 True
    results.append({"market_type": "Double Chance", "prediction": "Home or Draw", "outcome": winner != "Away Win"})
    results.append({"market_type": "Double Chance", "prediction": "Draw or Away", "outcome": winner != "Home Win"})
    results.append({"market_type": "Double Chance", "prediction": "Home or Away", "outcome": winner != "Draw"})
    return {
        "fixture_id": f"hist-{fx_num}",
        "origin": "historical_backfill",
        "settled_at": "2026-08-15T18:00:00+00:00",
        "results": results,
    }


def _live_doc(fx_num: int, pred_market: str, prediction: str, hit: bool):
    """Synthetic live algo pick — one prediction, one outcome."""
    return {
        "fixture_id": int(fx_num),                       # raw integer, no hist- prefix
        # NB: no `origin` field at all
        "settled_at": "2026-08-20T18:00:00+00:00",
        "results": [{
            "market_type": pred_market,
            "prediction": prediction,
            "outcome": hit,
            "risk_level": "Low",
        }],
    }


def _monkeypatch_market_settings(monkeypatch):
    async def _no_disabled(db, engine):
        return set()
    from market_settings import get_disabled_markets  # noqa: F401
    monkeypatch.setattr("market_settings.get_disabled_markets", _no_disabled)


def test_summary_excludes_historical_backfill(monkeypatch):
    """A pure backfill corpus must produce zero settled totals — the
    algorithm hasn't picked anything, only baseline rows exist."""
    _monkeypatch_market_settings(monkeypatch)
    from accuracy_tracker import rebuild_accuracy_summary

    docs = [_backfill_doc(i) for i in range(100)]
    db = _FakeDB(docs)
    summary = asyncio.run(rebuild_accuracy_summary(db))
    assert summary["total_predictions"] == 0
    assert summary["correct_predictions"] == 0
    # `by_market` should be empty because every doc was filtered out.
    assert summary["by_market"] == {}


def test_summary_counts_only_live_picks(monkeypatch):
    """Mixing 100 backfill docs with 10 live picks (7 hits) should
    report 7/10 = 70% for the live market, and NOTHING from backfill."""
    _monkeypatch_market_settings(monkeypatch)
    from accuracy_tracker import rebuild_accuracy_summary

    docs = [_backfill_doc(i) for i in range(100)]
    for i in range(10):
        docs.append(_live_doc(1_000_000 + i, "Double Chance", "Home Win or Draw", hit=(i < 7)))
    db = _FakeDB(docs)
    summary = asyncio.run(rebuild_accuracy_summary(db))
    assert summary["total_predictions"] == 10
    assert summary["correct_predictions"] == 7
    dc_stats = summary["by_market"].get("Double Chance")
    assert dc_stats == {"total": 10, "correct": 7, "accuracy": 70.0}


def test_track_record_excludes_historical_backfill(monkeypatch):
    """Same guarantee for the rolling track record used by the public
    Accuracy page — historical baseline rows must not collapse the DC
    win rate to 66.7% or the 1X2 win rate to 33.3%."""
    _monkeypatch_market_settings(monkeypatch)
    from accuracy_tracker import get_track_record

    docs = [_backfill_doc(i) for i in range(50)]
    for i in range(20):
        docs.append(_live_doc(2_000_000 + i, "HT BTTS", "No", hit=(i < 14)))    # 14/20 = 70%
    for i in range(10):
        docs.append(_live_doc(3_000_000 + i, "1X2 Match Result", "Home Win", hit=(i < 5)))  # 5/10
    db = _FakeDB(docs)
    tr = asyncio.run(get_track_record(db, days=365))
    assert tr["total_settled"] == 30
    assert tr["won"] == 19
    assert tr["lost"] == 11
    by = tr["by_market"]
    assert by["HT BTTS No"] == {"settled": 20, "won": 14, "win_rate": 70.0}
    assert by["1X2 Match Result"] == {"settled": 10, "won": 5, "win_rate": 50.0}
    # Should NOT contain the backfill-only markets (e.g., Both Teams to Score).
    assert "Both Teams to Score (BTTS)" not in by


def test_track_record_pure_backfill_returns_empty(monkeypatch):
    """If only backfill rows exist, track record shows zero settled —
    NOT the market base rates.  This is the exact regression that
    Iter 74 exists to fix: user was seeing 1X2 33.4%, BTTS 50% etc."""
    _monkeypatch_market_settings(monkeypatch)
    from accuracy_tracker import get_track_record

    docs = [_backfill_doc(i) for i in range(200)]
    db = _FakeDB(docs)
    tr = asyncio.run(get_track_record(db, days=365))
    assert tr["total_settled"] == 0
    assert tr["won"] == 0
    assert tr["by_market"] == {}
    assert tr["win_rate"] == 0
