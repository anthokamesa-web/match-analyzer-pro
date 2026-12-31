"""Iter 83 — Daily Double now runs every HT-BTTS-No candidate through
the Top-20-Elite (NEW) hardening + scoring engine before it can enter
the 2.02× combination search.  Spirit of the Daily Double is preserved
(HT-only, HT BTTS No only, 2 legs, [2.00, 3.00] combined band).

These tests exercise `_candidate_picks` end-to-end using an in-memory
fake db + monkey-patched Elite profile bundle.  We deliberately do NOT
touch Mongo so the suite is fast and hermetic.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List

import pytest

import daily_double_compiler as ddc
import top20_elite as elite


# ────────────────────────────────────────────────────────────────
# Test doubles
# ────────────────────────────────────────────────────────────────
class _FakeCursor:
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = docs

    def __aiter__(self):
        return self._it()

    async def _it(self):
        for d in self._docs:
            yield d


class _FakeCollection:
    def __init__(self, docs: List[Dict[str, Any]]):
        self._docs = docs

    async def find_one(self, filt, projection=None):  # noqa: ARG002
        key = (filt or {}).get("cache_key")
        for d in self._docs:
            if d.get("cache_key") == key:
                return {k: v for k, v in d.items() if k != "_id"}
        return None


class _FakeDB:
    def __init__(self, cache_docs: List[Dict[str, Any]]):
        self.prediction_cache = _FakeCollection(cache_docs)


def _leg(mt="HT BTTS", pr="No", conf=90.0, risk="Low", fid=1, lid=100, home="Home", away="Away"):
    return {
        "match": {
            "fixture_id": fid,
            "id": fid,
            "date": "2099-01-01T18:00:00+00:00",
            "home_team": {"name": home},
            "away_team": {"name": away},
            "league": {"id": lid, "name": "Test League"},
        },
        "top_predictions": [{
            "market_type": mt,
            "prediction": pr,
            "confidence": conf,
            "risk_level": risk,
            "odds": 1.35,
            "bookmaker": "Bet365",
        }],
    }


def _elite_profile(n=50, acc=0.90, shrunk=0.88, r20=0.85, r10=0.85):
    """Return a profile dict that clears every Elite HT hard floor."""
    return {
        "n": n, "wins": int(round(n * acc)),
        "accuracy": acc, "shrunk_acc": shrunk,
        "recent_10_acc": r10, "recent_20_acc": r20, "recent_30_acc": r20,
        "recent_10_n": min(n, 10), "recent_20_n": min(n, 20), "recent_30_n": min(n, 30),
        "consistency_score": 0.9, "volatility": 0.05,
    }


def _install_profiles(monkeypatch, profiles):
    async def fake_compute(db, ttl_seconds=None):  # noqa: ARG001
        return profiles
    monkeypatch.setattr(ddc, "_elite_compute_profiles", fake_compute)


# ────────────────────────────────────────────────────────────────
# Tests
# ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_leg_clearing_all_elite_floors_is_kept(monkeypatch):
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "HT BTTS", "no"): _elite_profile(),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert len(picks) == 1
    assert picks[0]["elite_score"] >= ddc.MIN_ELITE_COMPOSITE
    assert picks[0]["historical_accuracy"] is not None


@pytest.mark.asyncio
async def test_leg_below_ht_sample_floor_is_rejected(monkeypatch):
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        # n=10 is below HT_MIN_SAMPLE_HARD_FLOOR (=25).
        (100, "HT BTTS", "no"): _elite_profile(n=10),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_leg_below_ht_shrunk_acc_floor_is_rejected(monkeypatch):
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        # shrunk_acc = 0.75 < HT_MIN_SHRUNK_ACC_FLOOR (=0.80).
        (100, "HT BTTS", "no"): _elite_profile(shrunk=0.75),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_leg_below_recent_20_floor_is_rejected(monkeypatch):
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        # r20 = 0.70 < HT_MIN_RECENT_20_FLOOR (=0.80).
        (100, "HT BTTS", "no"): _elite_profile(r20=0.70, r10=0.70),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_leg_without_any_recent_form_is_rejected(monkeypatch):
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "HT BTTS", "no"): _elite_profile(r20=None, r10=None),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_ft_markets_still_filtered_out_even_when_elite_grade_a(monkeypatch):
    """Spirit-of-Daily-Double check: FT markets must never enter, even
    if their Elite profile is perfect."""
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(mt="Match Winner", pr="Home Win", fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "Match Winner", "home win"): _elite_profile(),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_ht_over_05_still_banned(monkeypatch):
    """Spirit-of-Daily-Double check: HT O/U 0.5 Over stays banned
    outright (Iter 145bp policy) — Elite grade is irrelevant."""
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(mt="HT O/U 0.5", pr="Over 0.5", fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "HT O/U 0.5", "over 0.5"): _elite_profile(),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_leg_confidence_below_new_80_floor_is_rejected(monkeypatch):
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(conf=70.0, fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "HT BTTS", "no"): _elite_profile(),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


@pytest.mark.asyncio
async def test_picks_sorted_by_elite_score_desc(monkeypatch):
    """The candidate pool must come back sorted by Elite composite
    score DESC so the combination search sees the strongest legs
    first."""
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [
            _leg(fid=1, lid=100, conf=85.0, home="LowElite"),
            _leg(fid=2, lid=200, conf=95.0, home="HighElite"),
        ],
    }])
    _install_profiles(monkeypatch, {
        # League 100: barely clears every floor.
        (100, "HT BTTS", "no"): _elite_profile(n=25, acc=0.82, shrunk=0.80, r20=0.80),
        # League 200: aces every floor.
        (200, "HT BTTS", "no"): _elite_profile(n=200, acc=0.95, shrunk=0.94, r20=0.95),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert len(picks) == 2
    assert picks[0]["home_team"]["name"] == "HighElite"
    assert picks[0]["elite_score"] > picks[1]["elite_score"]


@pytest.mark.asyncio
async def test_combination_picker_prefers_higher_elite_min(monkeypatch):
    """`_pick_combination` should refuse to pair the low-elite leg
    (elite_score 72) even when doing so lands closer to the target
    band — the higher-min-elite combos are preferred."""
    legs = [
        # High-elite legs.
        {"fixture_id": 1, "confidence": 88.0, "elite_score": 90.0, "odds": 1.40},
        {"fixture_id": 2, "confidence": 88.0, "elite_score": 90.0, "odds": 1.50},
        # Low-elite leg — must be excluded from the picked combo.
        {"fixture_id": 3, "confidence": 82.0, "elite_score": 72.0, "odds": 1.30},
        {"fixture_id": 4, "confidence": 95.0, "elite_score": 95.0, "odds": 1.55},
    ]
    picked = ddc._pick_combination(legs)
    picked_fids = {l["fixture_id"] for l in picked["legs"]}
    assert 3 not in picked_fids, f"low-elite leg 3 must be excluded, got {picked_fids}"
    # Every leg in the picked combo must clear the Elite Tier B (70) bar
    # AND come from the high-elite bucket (>= 90 in this fixture).
    for l in picked["legs"]:
        assert l["elite_score"] >= 90.0


@pytest.mark.asyncio
async def test_no_league_id_leg_is_rejected(monkeypatch):
    """No league id → no way to key an Elite profile → must be
    rejected (never bet without hardening context)."""
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [{
            "match": {
                "fixture_id": 1, "id": 1,
                "date": "2099-01-01T18:00:00+00:00",
                "home_team": {"name": "H"}, "away_team": {"name": "A"},
                "league": {"name": "No ID"},
            },
            "top_predictions": [{
                "market_type": "HT BTTS", "prediction": "No",
                "confidence": 90.0, "risk_level": "Low",
                "odds": 1.35, "bookmaker": "Bet365",
            }],
        }],
    }])
    _install_profiles(monkeypatch, {})
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert picks == []


# ────────────────────────────────────────────────────────────────
# Iter 83b — HT market whitelist expansion tests
# ────────────────────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_ht_o_u_15_under_now_accepted(monkeypatch):
    """Iter 83b broadened the accepted HT markets — HT Under 1.5 now
    qualifies when it clears the Elite hardening gate."""
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(mt="HT O/U 1.5", pr="Under 1.5", fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "HT O/U 1.5", "under 1.5"): _elite_profile(),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert len(picks) == 1
    assert picks[0]["market"] == "HT O/U 1.5"
    assert picks[0]["prediction"] == "Under 1.5"


@pytest.mark.asyncio
async def test_ht_result_home_now_accepted(monkeypatch):
    """HT Result Home is elite-hardened HT — accepted post Iter 83b."""
    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(mt="HT Result", pr="Home Win", fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        # top20_elite._norm_pred("Home Win", "HT Result") → "home win"
        (100, "HT Result", "home win"): _elite_profile(),
    })
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert len(picks) == 1


@pytest.mark.asyncio
async def test_ht_btts_yes_accepted_when_elite_hardened_and_switched_on(monkeypatch):
    """HT BTTS Yes is hidden platform-wide by default; when an admin
    switches it back on, elite hardening admits it again."""
    import hidden_picks as hp

    db = _FakeDB([{
        "cache_key": "predictions_today_2099-01-01",
        "predictions": [_leg(mt="HT BTTS", pr="Yes", fid=1, lid=100)],
    }])
    _install_profiles(monkeypatch, {
        (100, "HT BTTS", "yes"): _elite_profile(),
    })
    monkeypatch.setitem(hp._state, "hidden", set(hp.PICKS))
    assert await ddc._candidate_picks(db, "2099-01-01") == []
    monkeypatch.setitem(hp._state, "hidden", set(hp.PICKS) - {"ht_btts_yes"})
    picks = await ddc._candidate_picks(db, "2099-01-01")
    assert len(picks) == 1


@pytest.mark.asyncio
async def test_min_leg_odds_lowered_to_105(monkeypatch):
    """Iter 83b lowered MIN_LEG_ODDS from 1.10 → 1.05.  Confirm the
    constant is now 1.05 so ultra-safe elite legs (odds ≈ 1.05–1.09)
    can qualify."""
    assert ddc.MIN_LEG_ODDS <= 1.05 + 1e-9, (
        f"MIN_LEG_ODDS should be ≤ 1.05 after Iter 83b; got {ddc.MIN_LEG_ODDS}"
    )
