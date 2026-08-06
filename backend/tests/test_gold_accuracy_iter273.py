"""Iter 273 — GOLD Accuracy Tracker: nested by_market inside each league.

Locks in the shape returned by gold_daily_picks.gold_accuracy_overview so
the frontend's per-market expand rows never regress.
"""
import asyncio
import os
import pytest


def _memory_db():
    """Minimal in-memory async-motor-style stub."""

    class _Cursor:
        def __init__(self, docs):
            self._docs = list(docs)

        def __aiter__(self):
            self._i = 0
            return self

        async def __anext__(self):
            if self._i >= len(self._docs):
                raise StopAsyncIteration
            d = self._docs[self._i]
            self._i += 1
            return d

    class _Coll:
        def __init__(self):
            self._docs = []
            self._agg_rows = []  # canned $group output for aggregate()

        def insert_many(self, docs):
            self._docs.extend(docs)

        def find(self, query=None, projection=None):
            return _Cursor(self._docs)

        def aggregate(self, pipeline):
            return _Cursor(self._agg_rows)

    class _DB:
        def __init__(self):
            self._colls = {}

        def __getitem__(self, name):
            if name not in self._colls:
                self._colls[name] = _Coll()
            return self._colls[name]

    return _DB()


@pytest.mark.asyncio
async def test_gold_accuracy_overview_nested_by_market():
    from datetime import datetime, timezone
    from gold_daily_picks import gold_accuracy_overview, COLLECTION

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    db = _memory_db()
    db[COLLECTION].insert_many([{
        "date": today,
        "main_picks": [
            {"league_name": "EPL", "country": "England", "league_id": 39,
             "market_type": "1X2", "outcome": "hit"},
            {"league_name": "EPL", "country": "England", "league_id": 39,
             "market_type": "1X2", "outcome": "miss"},
        ],
        "halftime_picks": [
            {"league_name": "EPL", "country": "England", "league_id": 39,
             "market_type": "HT O/U 1.5", "outcome": "hit"},
        ],
        "double_chance_picks": [
            {"league_name": "La Liga", "country": "Spain", "league_id": 140,
             "market_type": "Double Chance", "outcome": "hit"},
            {"league_name": "La Liga", "country": "Spain", "league_id": 140,
             "market_type": "Double Chance", "outcome": "hit"},
        ],
        "btts_picks": [], "halftime_btts_picks": [],
    }])

    out = await gold_accuracy_overview(db, days=30)

    assert "by_league" in out and len(out["by_league"]) == 2
    league_names = {L["league_name"] for L in out["by_league"]}
    assert league_names == {"EPL", "La Liga"}

    for L in out["by_league"]:
        assert "by_market" in L, "each league row must carry nested by_market"
        for m in L["by_market"].values():
            assert {"hits", "misses", "graded", "hit_rate_pct", "category"} <= set(m)

    epl = next(L for L in out["by_league"] if L["league_name"] == "EPL")
    assert set(epl["by_market"].keys()) == {"1X2", "HT O/U 1.5"}
    assert epl["by_market"]["1X2"]["hit_rate_pct"] == 50.0
    assert epl["by_market"]["1X2"]["graded"] == 2
    assert epl["by_market"]["HT O/U 1.5"]["hit_rate_pct"] == 100.0

    la_liga = next(L for L in out["by_league"] if L["league_name"] == "La Liga")
    assert la_liga["by_market"]["Double Chance"]["hits"] == 2
    assert la_liga["by_market"]["Double Chance"]["hit_rate_pct"] == 100.0

    # Sanity: top-level extras
    assert out["league_count"] == 2
    assert out["global"]["graded"] == 5


@pytest.mark.asyncio
async def test_gold_accuracy_overview_category_filter():
    from datetime import datetime, timezone
    from gold_daily_picks import gold_accuracy_overview, COLLECTION

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    db = _memory_db()
    db[COLLECTION].insert_many([{
        "date": today,
        "main_picks": [{"league_name": "X", "market_type": "1X2", "outcome": "hit"}],
        "halftime_picks": [{"league_name": "Y", "market_type": "HT R", "outcome": "miss"}],
        "double_chance_picks": [], "btts_picks": [], "halftime_btts_picks": [],
    }])

    only_main = await gold_accuracy_overview(db, days=30, category="main")
    assert {L["league_name"] for L in only_main["by_league"]} == {"X"}
    assert only_main["global"]["graded"] == 1
    assert only_main["global"]["hits"] == 1

    only_ht = await gold_accuracy_overview(db, days=30, category="halftime")
    assert {L["league_name"] for L in only_ht["by_league"]} == {"Y"}
    assert only_ht["global"]["hits"] == 0
    assert only_ht["global"]["misses"] == 1


@pytest.mark.asyncio
async def test_gold_accuracy_overview_min_samples_floor():
    from datetime import datetime, timezone
    from gold_daily_picks import gold_accuracy_overview, COLLECTION

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    db = _memory_db()
    docs = [{
        "date": today,
        "main_picks": [
            {"league_name": "Big", "market_type": "1X2", "outcome": "hit"} for _ in range(10)
        ] + [{"league_name": "Small", "market_type": "1X2", "outcome": "hit"}],
        "halftime_picks": [], "double_chance_picks": [],
        "btts_picks": [], "halftime_btts_picks": [],
    }]
    db[COLLECTION].insert_many(docs)

    out = await gold_accuracy_overview(db, days=30, min_samples=5)
    assert {L["league_name"] for L in out["by_league"]} == {"Big"}
    assert out["league_count"] == 1
