"""Iter 77 — Per-league veto for BTTS Yes + HT BTTS Yes.

Post-mortem showed the aggregate "BTTS Yes 52.8%" and "HT BTTS Yes 22.2%"
hide dramatic league-level dispersion.  This module drops Yes-side picks
in leagues whose historical live hit rate falls below the market's
veto threshold with enough samples to trust the estimate.
"""
import asyncio

import market_league_veto as mv


class _AggCursor:
    def __init__(self, rows):
        self._rows = rows

    def __aiter__(self):
        async def _it():
            for r in self._rows:
                yield r
        return _it()


class _Coll:
    def __init__(self, aggregate_rows_by_key=None, find_one_doc=None):
        self._rows = aggregate_rows_by_key or {}
        self._find_one_doc = find_one_doc
        self._writes = []

    def aggregate(self, pipeline):
        # Find the market_type filter + the final min_n filter so the
        # fake mirrors the real pipeline's behaviour.
        target_mt = None
        min_n = 0
        for stage in pipeline:
            m = stage.get("$match")
            if not m:
                continue
            if "results.market_type" in m:
                target_mt = m["results.market_type"]
            if "n" in m and isinstance(m["n"], dict) and "$gte" in m["n"]:
                min_n = int(m["n"]["$gte"])
        rows = [r for r in self._rows.get(target_mt, []) if int(r.get("n", 0)) >= min_n]
        return _AggCursor(rows)

    async def find_one(self, *a, **k):
        return self._find_one_doc

    async def delete_many(self, *a, **k):
        self._writes.append(("delete_many", a, k))
        return None

    async def insert_one(self, doc):
        self._writes.append(("insert_one", doc))
        return None


class _FakeDB:
    def __init__(self, prediction_results, market_league_vetoes=None):
        self.prediction_results = prediction_results
        self.market_league_vetoes = market_league_vetoes or _Coll()


def _reset_cache():
    mv._CACHE["stamp"] = 0.0
    mv._CACHE["vetoed"] = set()
    mv._CACHE["detail"] = {}


def test_ht_btts_yes_veto_triggers_under_30_percent_with_min_samples():
    _reset_cache()
    pr = _Coll({
        "HT BTTS": [
            {"_id": "Primera C",         "n": 88, "wins":  5},  #  5.7%   → vetoed
            {"_id": "J2/J3 League",       "n": 18, "wins":  1},  #  5.6%   → vetoed
            {"_id": "Serie A",            "n": 50, "wins": 20},  # 40.0%   → OK
            {"_id": "Small League",       "n":  8, "wins":  0},  # n<15    → OK
        ],
        "Both Teams to Score (BTTS)": [],
    })
    db = _FakeDB(pr)
    # Vetoed
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "Primera C")) is True
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "J2/J3 League")) is True
    # NOT vetoed
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "Serie A")) is False
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "Small League")) is False


def test_btts_yes_veto_triggers_under_40_percent_with_min_samples():
    _reset_cache()
    pr = _Coll({
        "Both Teams to Score (BTTS)": [
            {"_id": "Super League Malawi",   "n": 21, "wins":  4},  # 19.0%   → vetoed
            {"_id": "Torneo Federal A",      "n": 83, "wins": 20},  # 24.1%   → vetoed
            {"_id": "Premier League",        "n": 40, "wins": 22},  # 55.0%   → OK
            {"_id": "Tiny League",           "n": 10, "wins":  0},  # n<20    → OK
        ],
        "HT BTTS": [],
    })
    db = _FakeDB(pr)
    assert asyncio.run(mv.is_yes_side_vetoed(db, "Both Teams to Score (BTTS)", "Super League Malawi")) is True
    assert asyncio.run(mv.is_yes_side_vetoed(db, "Both Teams to Score (BTTS)", "Torneo Federal A")) is True
    assert asyncio.run(mv.is_yes_side_vetoed(db, "Both Teams to Score (BTTS)", "Premier League")) is False
    assert asyncio.run(mv.is_yes_side_vetoed(db, "Both Teams to Score (BTTS)", "Tiny League")) is False


def test_case_insensitive_league_name_match():
    _reset_cache()
    pr = _Coll({
        "HT BTTS": [{"_id": "Primera C", "n": 88, "wins": 5}],
        "Both Teams to Score (BTTS)": [],
    })
    db = _FakeDB(pr)
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "primera c")) is True
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "  Primera C  ")) is True


def test_no_veto_when_league_missing():
    _reset_cache()
    pr = _Coll({"HT BTTS": [], "Both Teams to Score (BTTS)": []})
    db = _FakeDB(pr)
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", None)) is False
    assert asyncio.run(mv.is_yes_side_vetoed(db, "HT BTTS", "")) is False


def test_no_veto_for_unregistered_market():
    _reset_cache()
    pr = _Coll({"HT BTTS": [], "Both Teams to Score (BTTS)": []})
    db = _FakeDB(pr)
    # 1X2 is NOT a Yes-side market — no veto applies
    assert asyncio.run(mv.is_yes_side_vetoed(db, "1X2 Match Result", "Anywhere")) is False


def test_get_veto_detail_returns_snapshot():
    _reset_cache()
    pr = _Coll({
        "HT BTTS": [{"_id": "Primera C", "n": 88, "wins": 5}],
        "Both Teams to Score (BTTS)": [
            {"_id": "Torneo Federal A", "n": 83, "wins": 20},
        ],
    })
    db = _FakeDB(pr)
    detail = asyncio.run(mv.get_veto_detail(db))
    assert detail["count"] == 2
    labels = {(e["market_type"], e["league_name"].lower()) for e in detail["entries"]}
    assert ("HT BTTS", "primera c") in labels
    assert ("Both Teams to Score (BTTS)", "torneo federal a") in labels
    # Thresholds included so admins can eyeball them
    assert detail["thresholds"]["HT BTTS"]["max_rate_pct"] == 30.0
    assert detail["thresholds"]["Both Teams to Score (BTTS)"]["max_rate_pct"] == 40.0
