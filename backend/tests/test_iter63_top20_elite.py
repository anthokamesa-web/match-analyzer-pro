"""Iter 64 — dynamic-scoring Top 20 Elite selector."""
import asyncio
from unittest.mock import MagicMock

import pytest

import top20_elite as te


def _profile(n=30, wins=27, r20_wins=18, r20_n=20, r10_wins=9, r10_n=10, r30_wins=27, r30_n=30):
    acc = wins / n if n else 0
    p = {
        "n": n, "wins": wins, "accuracy": acc,
        "recent_30_wins": r30_wins, "recent_30_n": r30_n,
        "recent_20_wins": r20_wins, "recent_20_n": r20_n,
        "recent_10_wins": r10_wins, "recent_10_n": r10_n,
        "recent_30_acc": (r30_wins/r30_n) if r30_n else None,
        "recent_20_acc": (r20_wins/r20_n) if r20_n else None,
        "recent_10_acc": (r10_wins/r10_n) if r10_n else None,
        "shrunk_acc": (wins + 0.60*15) / (n + 15),
        "consistency_score": 0.85,
        "volatility": 0.05,
    }
    return p


def _seed_cache(profiles_dict, baselines):
    te._PROFILE_CACHE["data"] = profiles_dict
    te._PROFILE_CACHE["baselines"] = baselines
    te._PROFILE_CACHE["stamp"] = 9999999999  # very fresh


# ── Scoring building blocks ────────────────────────────────────────────────
def test_sample_reliability_saturates():
    assert 0.0 == te._sample_reliability(0)
    assert te._sample_reliability(10) < te._sample_reliability(100)
    assert te._sample_reliability(200) == 1.0
    assert te._sample_reliability(100) == pytest.approx(1.0, abs=0.001)


def test_hist_strength_favours_edge_over_baseline():
    _seed_cache({}, {"HT BTTS": 0.85})
    # 92% accuracy in a market where baseline is 85% → high edge
    high_edge = te._hist_strength_score(_profile(n=100, wins=92), "HT BTTS")
    # 92% accuracy in a market where baseline is 95% → weak edge
    _seed_cache({}, {"HT BTTS": 0.95})
    low_edge = te._hist_strength_score(_profile(n=100, wins=92), "HT BTTS")
    assert high_edge > low_edge


def test_confidence_score_maps_expected_range():
    assert te._confidence_score(60) == 0.0
    assert te._confidence_score(100) == 1.0
    assert te._confidence_score(80) == pytest.approx(0.5, abs=0.001)
    assert te._confidence_score(50) == 0.0  # clamped


def test_risk_score_ordering():
    assert te._risk_score("Low") > te._risk_score("Medium") > te._risk_score("High")
    assert te._risk_score("High") == 0.0


def test_composite_high_hist_beats_high_confidence_alone():
    """§16 — 91% conf + 96% historical > 96% conf + 82% historical."""
    _seed_cache({}, {"HT BTTS": 0.75})
    strong_hist = _profile(n=65, wins=62, r20_wins=19)   # 95% historical
    weak_hist   = _profile(n=100, wins=82, r20_wins=17)  # 82% historical
    market_low_conf = {"market_type": "HT BTTS", "confidence": 91, "risk_level": "Low"}
    market_high_conf = {"market_type": "HT BTTS", "confidence": 96, "risk_level": "Low"}
    s_strong, _ = te._composite_score(market_low_conf, strong_hist)
    s_weak,   _ = te._composite_score(market_high_conf, weak_hist)
    assert s_strong > s_weak


# ── Penalty engine ─────────────────────────────────────────────────────────
def test_penalty_recent_slump():
    p = _profile(n=40, wins=36, r20_wins=12)  # 90% hist, 60% recent → slump
    penalty, reasons = te._penalties({"risk_level": "Low"}, p)
    assert penalty > 0
    assert any("slumped" in r.lower() for r in reasons)


def test_penalty_thin_sample():
    p = _profile(n=6, wins=6, r20_wins=6, r20_n=6, r10_wins=6, r10_n=6, r30_wins=6, r30_n=6)
    penalty, reasons = te._penalties({"risk_level": "Low"}, p)
    assert penalty > 0
    assert any(("Thin sample" in r) or ("Small sample" in r) for r in reasons)


# ── Iter 66 regression tests — Sep-1 miss post-mortem ─────────────────────
def test_penalty_cooling_slope_caught():
    """Úrvalsdeild pattern: 83% → 80% → 70% must be flagged as cooling."""
    p = _profile(n=44, wins=37,
                 r30_wins=25, r30_n=30,
                 r20_wins=16, r20_n=20,
                 r10_wins=7, r10_n=10)
    penalty, reasons = te._penalties({"risk_level": "Low", "market_type": "HT O/U 0.5", "prediction": "Over 0.5"}, p)
    # Should be heavily penalised: recent-10 at 70% (borderline) + cooling
    assert penalty >= 8, f"expected heavy penalty, got {penalty} with {reasons}"
    assert any("Cooling trend" in r or "Weak last 10" in r or "cold" in r.lower() for r in reasons)


def test_recent10_below_70_gets_massive_penalty():
    """Anything with r10 < 70% must be hit hard."""
    p = _profile(n=30, wins=24, r30_wins=22, r30_n=30, r20_wins=15, r20_n=20, r10_wins=6, r10_n=10)
    penalty, reasons = te._penalties({"risk_level": "Low"}, p)
    assert penalty >= 10
    assert any("Cold last 10" in r for r in reasons)


def test_asymmetric_market_needs_baseline_edge():
    """HT O/U 0.5 Over must show +5pp edge over its market baseline."""
    te._seed_cache = lambda pd, bl: None  # noqa (keep helper reference stable)
    te._PROFILE_CACHE["baselines"] = {"HT O/U 0.5": 0.82}
    # Profile at 82% — no edge over baseline
    p = _profile(n=30, wins=25, r30_wins=25, r30_n=30, r20_wins=17, r20_n=20, r10_wins=8, r10_n=10)
    p["shrunk_acc"] = 0.82
    market = {"risk_level": "Low", "market_type": "HT O/U 0.5", "prediction": "Over 0.5"}
    penalty, reasons = te._penalties(market, p)
    assert any("Asymmetric" in r or "no edge" in r.lower() for r in reasons)


def test_hard_floor_rejects_69pct_profile():
    """National League 69.2% pattern — must not enter the pool at any stage."""
    te._PROFILE_CACHE["data"] = None
    te._PROFILE_CACHE["baselines"] = {"HT O/U 0.5": 0.80}
    # Reproduce the profile directly.
    profiles = {
        (43, "HT O/U 0.5", "over 0.5"): _profile(
            n=13, wins=9, r30_wins=9, r30_n=13, r20_wins=9, r20_n=13, r10_wins=7, r10_n=10
        )
    }
    profiles[(43, "HT O/U 0.5", "over 0.5")]["shrunk_acc"] = 0.75
    markets = [{
        "match_id": 1, "fixture_id": 1, "league_id": 43,
        "league_name": "National League", "league_country": "England",
        "home": "Halifax", "away": "Hartlepool",
        "kickoff_iso": "2026-09-01T18:00:00+00:00",
        "market_type": "HT O/U 0.5", "prediction": "Over 0.5",
        "confidence": 83.1, "risk_level": "Low", "outcome": None,
        "rationale": "", "betway_eligible": True,
    }]
    # Try the loosest stage — hard floors should STILL reject it.
    out = te._build_candidates(
        markets, profiles, "D-fallback-3",
        min_confidence=70, min_sample=0, allow_medium_risk=True, require_profile=True,
    )
    assert out == [], f"hard floor should have rejected but got {out}"


# ── Tier bands ─────────────────────────────────────────────────────────────
def test_tier_bands():
    assert te._assign_tier(85) == "A"
    assert te._assign_tier(72) == "B"
    assert te._assign_tier(64) == "C"
    assert te._assign_tier(50) == "D"


# ── End-to-end selector — should reach 20 via graceful degradation ─────────
# ── Iter 281 — FakeDB upgrade ──────────────────────────────────────────────
# The original FakeDB only mocked `prediction_results`, but the Top-20
# Elite production path now also touches:
#   • db.elite_market_profiles_cache  — persisted profile cache
#     (find_one / update_one / delete_one, see Iter 68)
#   • db.prediction_results.estimated_document_count — cache-staleness
#     check (see top20_elite.compute_market_profiles)
#   • db[top20_elite_settings]       — subscriptable DB access + settings
#     doc for the Iter 85 Betway-league filter toggle
#
# Previous FakeDB was missing all three, which caused the three end-to-
# end selector tests to fail with TypeError / AttributeError long after
# the real production code was updated.  The repair below keeps the
# test *intent* unchanged (no weakened floors, no forced 20) — it only
# adds the plumbing the selector now expects AND seeds the settings
# collection with the deliberate filter state these tests need.
#
# Intended filter state for these tests: BETWAY LEAGUE FILTER = OFF.
# These tests use synthetic league names (L1000, L1001, …) that aren't
# on the real Betway catalog, so leaving the default-ON gate active
# would drop every market before scoring and mask real selector bugs.
# We disable the gate deliberately — the selector math is what's under
# test, not the Betway catalog.


class FakeCursor:
    def __init__(self, docs):
        self.docs = docs
    def sort(self, *_a, **_kw):
        return self
    def __aiter__(self):
        self._i = 0
        return self
    async def __anext__(self):
        if self._i >= len(self.docs):
            raise StopAsyncIteration
        d = self.docs[self._i]; self._i += 1
        return d


class FakeCollection:
    """Minimum collection surface the selector + settings paths need.

    Not a full Mongo mock — only the ops top20_elite actually calls.
    Everything is in-memory and resets between tests.
    """
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find(self, *_a, **_kw):
        return FakeCursor(self.docs)

    async def find_one(self, query=None, projection=None):
        query = query or {}
        for d in self.docs:
            if all(d.get(k) == v for k, v in query.items()):
                return dict(d)
        return None

    async def estimated_document_count(self):
        return len(self.docs)

    async def update_one(self, query, update, upsert=False):
        query = query or {}
        for d in self.docs:
            if all(d.get(k) == v for k, v in query.items()):
                set_block = (update or {}).get("$set") or {}
                d.update(set_block)
                return {"matched": 1, "modified": 1}
        if upsert:
            new_doc = dict(query)
            new_doc.update((update or {}).get("$set") or {})
            self.docs.append(new_doc)
            return {"matched": 0, "modified": 0, "upserted": True}
        return {"matched": 0, "modified": 0}

    async def delete_one(self, query):
        query = query or {}
        for i, d in enumerate(self.docs):
            if all(d.get(k) == v for k, v in query.items()):
                del self.docs[i]
                return {"deleted": 1}
        return {"deleted": 0}


class FakeDB:
    """Dict-of-collections mock with attribute + subscript access.

    New in Iter 281: supports `db[<name>]` subscript for the settings
    code path AND auto-creates missing collections so the test file
    stays declarative about which collections it pre-seeds.
    """
    def __init__(self, results_docs, *, betway_league_filter_enabled=False):
        self._cols = {
            "prediction_results": FakeCollection(results_docs),
            "elite_market_profiles_cache": FakeCollection(),
            # Seed the settings doc deliberately — these tests
            # exercise the selector math on synthetic leagues, so
            # the Betway catalog gate must stay OFF.
            "top20_elite_settings": FakeCollection([{
                "scope": "global",
                "betway_league_filter_enabled": betway_league_filter_enabled,
            }]),
        }

    # Attribute access (legacy).
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._cols.setdefault(name, FakeCollection())

    # Subscript access (new in Iter 281).
    def __getitem__(self, name):
        return self._cols.setdefault(name, FakeCollection())


def _mk_result_doc(league_id, market, prediction, outcome, ts="2026-09-01T00:00:00+00:00"):
    return {
        "league_id": league_id,
        "settled_at": ts,
        "results": [{"market_type": market, "prediction": prediction, "outcome": outcome}],
    }


def _mk_market(match_id, league_id, market_type, prediction, confidence, risk="Low", betway=True):
    return {
        "match_id": match_id, "fixture_id": match_id, "league_id": league_id,
        "league_name": f"L{league_id}", "league_country": "Test",
        "home": f"H{match_id}", "away": f"A{match_id}",
        "kickoff_iso": "2026-09-01T18:00:00+00:00",
        "market_type": market_type, "prediction": prediction,
        "confidence": confidence, "risk_level": risk,
        "outcome": None, "rationale": "", "betway_eligible": betway,
    }


def _payload_from_markets(markets):
    """Group flat markets back into the schedule payload shape."""
    leagues = {}
    for m in markets:
        lg = leagues.setdefault(m["league_id"], {
            "league_id": m["league_id"], "league_name": m["league_name"],
            "league_country": m["league_country"], "betway_eligible": True,
            "fixtures": {},
        })
        f = lg["fixtures"].setdefault(m["match_id"], {
            "match_id": m["match_id"], "fixture_id": m["fixture_id"],
            "home_team": {"name": m["home"]}, "away_team": {"name": m["away"]},
            "kickoff_iso": m["kickoff_iso"], "has_prediction": True,
            "markets": [],
        })
        f["markets"].append({
            "market_type": m["market_type"], "prediction": m["prediction"],
            "confidence": m["confidence"], "risk_level": m["risk_level"],
            "outcome": None, "rationale": "",
        })
    return {"leagues": [{**lg, "fixtures": list(lg["fixtures"].values())} for lg in leagues.values()]}


def test_selector_hits_exactly_20_via_graceful_degradation():
    """A schedule with 30 varied fixtures must yield exactly 20 picks.

    Iter 72 — Test uses Double Chance (non-HT market) so the new HT
    hardening floors (n≥25, acc≥82%, r20≥80%) don't apply.  The intent
    of this test remains: given a healthy 30-market pool, the selector
    must always return exactly 20.
    """
    # Reset cache so the FakeDB drives the profiles.
    te._PROFILE_CACHE.update({"stamp": 0.0, "data": None, "baselines": None})

    results_docs = []
    markets = []
    for i in range(30):
        league_id = 1000 + i
        # Every profile: 24 wins / 30 tries = 80% for Double Chance
        for outcome in [True] * 24 + [False] * 6:
            results_docs.append(_mk_result_doc(league_id, "Double Chance", "Home Win or Draw", outcome,
                                                ts=f"2026-09-01T{(i%23):02d}:00:00+00:00"))
        # Today's market — varying confidence
        conf = 92 if i < 5 else 85 if i < 15 else 78
        markets.append(_mk_market(i, league_id, "Double Chance", "Home Win or Draw", conf, "Low"))

    payload = _payload_from_markets(markets)
    db = FakeDB(results_docs)

    result = asyncio.run(te.select_top20_elite(db, payload))
    assert result["count"] == 20, f"expected 20, got {result['count']}"
    # Higher-composite picks must come first.
    scores = [p["quality_score"] for p in result["picks"]]
    assert scores == sorted(scores, reverse=True)


def test_selector_returns_available_when_pool_smaller():
    """A schedule with only 8 markets — return all 8 (never fabricate)."""
    te._PROFILE_CACHE.update({"stamp": 0.0, "data": None, "baselines": None})
    results_docs = []
    markets = []
    for i in range(8):
        for outcome in [True] * 25 + [False] * 5:
            results_docs.append(_mk_result_doc(2000 + i, "Double Chance", "Home Win or Draw", outcome))
        markets.append(_mk_market(i, 2000 + i, "Double Chance", "Home Win or Draw", 88, "Low"))
    payload = _payload_from_markets(markets)
    db = FakeDB(results_docs)
    result = asyncio.run(te.select_top20_elite(db, payload))
    assert result["count"] == 8


def test_high_risk_never_selected():
    te._PROFILE_CACHE.update({"stamp": 0.0, "data": None, "baselines": None})
    results_docs = []
    markets = []
    for i in range(25):
        for outcome in [True] * 25 + [False] * 5:
            results_docs.append(_mk_result_doc(3000 + i, "Double Chance", "Home Win or Draw", outcome))
        # ALL markets today are High risk
        markets.append(_mk_market(i, 3000 + i, "Double Chance", "Home Win or Draw", 92, "High"))
    payload = _payload_from_markets(markets)
    db = FakeDB(results_docs)
    result = asyncio.run(te.select_top20_elite(db, payload))
    assert result["count"] == 0
