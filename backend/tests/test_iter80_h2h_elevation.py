"""Iter 80 — H2H elevation regression tests.

Verifies that:
  1) H2H caps were raised (10pp / 0.40g / 10pp / 8pp) — extreme H2H
     input now shifts markets MORE than the old caps allowed.
  2) Caps are still HONOURED — outputs never exceed the new bounds.
  3) NO existing predictive factor was removed from the H2H
     adjustments payload (all Iter 55 keys still present).
  4) detect_h2h_conflict still fires and 1X2 deltas are halved when
     current form disagrees with H2H (preserved from Iter 55).
  5) /api/predictions/{id} still returns a full dossier with every
     required market for the two nearest live fixtures (Sept 5, 2026):
       - 1569909 Sporting Gijon vs Girona (Segunda División)
       - 1570370 Rayo Vallecano vs Racing Santander (La Liga)
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")


def _mk_meeting(*, home_id, away_id, home_goals, away_goals, ht_home=None, ht_away=None,
                days_ago=30, league_name="La Liga", country="Spain", ltype="League"):
    d = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat().replace("+00:00", "Z")
    return {
        "home_team": {"id": home_id},
        "away_team": {"id": away_id},
        "goals": {"home": home_goals, "away": away_goals},
        "ht_home": ht_home, "ht_away": ht_away,
        "date": d,
        "league": {"name": league_name, "country": country, "type": ltype},
        "status": {"short": "FT"},
    }


# ─────────────────────────────────────────────────────────────
# 1) Cap constants raised
# ─────────────────────────────────────────────────────────────
class TestIter80Caps:
    def test_caps_raised_from_iter55_values(self):
        from h2h_engine import (
            P1X2_MAX_SHIFT_PP, XG_MAX_SHIFT,
            BTTS_MAX_SHIFT, OU_MAX_SHIFT, HT_MAX_SHIFT,
        )
        assert P1X2_MAX_SHIFT_PP == 10.0
        assert XG_MAX_SHIFT == 0.40
        assert BTTS_MAX_SHIFT == 0.10
        assert OU_MAX_SHIFT == 0.10
        assert HT_MAX_SHIFT == 0.08

    def test_extreme_dominance_exceeds_old_5pp_but_not_new_10pp(self):
        """15 straight 5-0 home wins → 1X2 shift should be > 5pp
        (old cap) but ≤ 10pp (new cap)."""
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=5, away_goals=0,
                                days_ago=30 + i * 30) for i in range(15)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f, p_1x2=(0.40, 0.30, 0.30))
        home_shift_pp = adj["p_home_delta"] * 100
        # Must exceed the OLD 5pp cap
        assert home_shift_pp > 5.0, f"Iter 80 elevation not applied: only {home_shift_pp:+.2f}pp"
        # Must not exceed the NEW 10pp cap
        assert home_shift_pp <= 10.0 + 1e-6, f"1X2 exceeds new cap: {home_shift_pp:+.2f}pp"

    def test_extreme_goals_xg_exceeds_old_025_but_not_new_040(self):
        """5-goal-avg matchup should shift xG > 0.25 (old) but ≤ 0.40 (new)."""
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=4, away_goals=2,
                                days_ago=30 + i * 30) for i in range(15)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f)
        # avg goals = 6 → goal_delta = 3.4 → total shift 3.4*0.30 = 1.02 → clamped
        # home_share biases toward home (positive gd of +2)
        home_shift = adj["home_xg_delta"]
        assert home_shift > 0.25, f"Iter 80 xG elevation not applied: {home_shift:+.3f}"
        assert abs(home_shift) <= 0.40 + 1e-6, f"xG exceeds new cap: {home_shift:+.3f}"
        assert abs(adj["away_xg_delta"]) <= 0.40 + 1e-6

    def test_extreme_btts_exceeds_old_06_but_not_new_010(self):
        """100% BTTS matchup should shift BTTS > 6pp (old) but ≤ 10pp (new)."""
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=2,
                                days_ago=30 + i * 30) for i in range(15)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f)
        btts_pp = adj["btts_yes_delta"] * 100
        assert btts_pp > 6.0, f"Iter 80 BTTS elevation not applied: {btts_pp:+.2f}pp"
        assert btts_pp <= 10.0 + 1e-6, f"BTTS exceeds new cap: {btts_pp:+.2f}pp"

    def test_extreme_over25_exceeds_old_06_but_not_new_010(self):
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=2,
                                days_ago=30 + i * 30) for i in range(15)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f)
        o25_pp = adj["over_25_delta"] * 100
        assert o25_pp > 6.0, f"Iter 80 O2.5 elevation not applied: {o25_pp:+.2f}pp"
        assert o25_pp <= 10.0 + 1e-6

    def test_extreme_ht_btts_within_new_8pp_cap(self):
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=2,
                                ht_home=1, ht_away=1,
                                days_ago=30 + i * 30) for i in range(15)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f)
        ht_btts_pp = adj["ht_btts_delta"] * 100
        assert abs(ht_btts_pp) <= 8.0 + 1e-6, f"HT BTTS exceeds new cap: {ht_btts_pp:+.2f}pp"


# ─────────────────────────────────────────────────────────────
# 2) Preservation guarantee — all Iter-55 keys still present
# ─────────────────────────────────────────────────────────────
class TestPreservation:
    REQUIRED_KEYS = (
        "p_home_delta", "p_draw_delta", "p_away_delta",
        "home_xg_delta", "away_xg_delta",
        "btts_yes_delta",
        "over_25_delta", "over_15_delta", "over_35_delta", "under_25_delta",
        "ht_over_05_delta", "ht_btts_delta",
        "conflict_flag", "conflict_note",
        "confidence", "audit",
    )

    def test_all_iter55_adjustment_keys_still_returned(self):
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=2, away_goals=1,
                                days_ago=30 + i * 30) for i in range(10)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f, p_1x2=(0.4, 0.3, 0.3),
                                      home_xg=1.5, away_xg=1.2)
        for k in self.REQUIRED_KEYS:
            assert k in adj, f"Iter 80 removed key {k!r} — must preserve all Iter 55 factors"

    def test_small_sample_still_returns_zero_deltas(self):
        """No-evidence branch preserved."""
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=0, days_ago=30)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)
        adj = compute_h2h_adjustments(f)
        assert adj["p_home_delta"] == 0.0
        assert adj["btts_yes_delta"] == 0.0
        # Payload still has all keys
        for k in self.REQUIRED_KEYS:
            assert k in adj


# ─────────────────────────────────────────────────────────────
# 3) Conflict damper still fires
# ─────────────────────────────────────────────────────────────
class TestConflictDamperPreserved:
    def test_conflict_halves_1x2_delta(self):
        """When form strongly disagrees with H2H dominance, 1X2 shift is halved."""
        from h2h_engine import compute_h2h_features, compute_h2h_adjustments
        # Home historically dominant (10 straight home wins)
        meetings = [_mk_meeting(home_id=1, away_id=2, home_goals=3, away_goals=0,
                                days_ago=90 + i * 60) for i in range(12)]
        f = compute_h2h_features(meetings, home_id=1, away_id=2)

        adj_conflict = compute_h2h_adjustments(
            f, home_form_ppg=1.0, away_form_ppg=2.5)   # form disagrees
        adj_neutral = compute_h2h_adjustments(
            f, home_form_ppg=2.0, away_form_ppg=2.0)   # neutral

        assert adj_conflict["conflict_flag"] is True
        assert adj_conflict["conflict_note"] is not None
        assert adj_neutral["conflict_flag"] is False

        # Damping should roughly halve the home delta
        expected = adj_neutral["p_home_delta"] * 0.5
        assert abs(adj_conflict["p_home_delta"] - expected) < 1e-3, (
            f"conflict damper broken: neutral={adj_neutral['p_home_delta']:.4f} "
            f"conflict={adj_conflict['p_home_delta']:.4f} expected~{expected:.4f}"
        )


# ─────────────────────────────────────────────────────────────
# 4) Endpoint dossier — required live fixtures
# ─────────────────────────────────────────────────────────────
REQUIRED_MARKETS = {
    "1X2 Match Result",
    "Draw No Bet (DNB)",
    "Over/Under 2.5",
    "Double Chance",
    "HT O/U 0.5",
    "HT BTTS",
}


def _assert_dossier_shape(payload: dict, *, home_name: str, away_name: str,
                          league_name: str):
    assert "match" in payload, f"missing match: {list(payload.keys())[:20]}"
    m = payload["match"]
    assert m.get("status") in ("NS", "TBD", "PST"), f"unexpected status {m.get('status')}"
    assert m.get("home_team", {}).get("name") == home_name, (
        f"home mismatch: {m.get('home_team')}")
    assert m.get("away_team", {}).get("name") == away_name, (
        f"away mismatch: {m.get('away_team')}")
    assert m.get("league", {}).get("name") == league_name, (
        f"league mismatch: {m.get('league')}")
    preds = payload.get("predictions") or {}
    markets = preds.get("markets") or []
    assert isinstance(markets, list) and len(markets) > 0, "no markets returned"
    market_types = {mk.get("market_type") for mk in markets}
    missing = REQUIRED_MARKETS - market_types
    assert not missing, f"dossier missing required markets: {missing}"
    for mk in markets:
        if mk.get("market_type") in REQUIRED_MARKETS:
            assert mk.get("prediction") is not None, f"missing prediction in {mk.get('market_type')}"
            assert isinstance(mk.get("confidence"), (int, float)), (
                f"missing confidence in {mk.get('market_type')}")
            assert 0 <= mk["confidence"] <= 100
            assert mk.get("risk_level") is not None


@pytest.mark.parametrize("fixture_id,home,away,league", [
    (1569909, "Sporting Gijon", "Girona", "Segunda División"),
    (1570370, "Rayo Vallecano", "Racing Santander", "La Liga"),
])
def test_prediction_endpoint_full_dossier(fixture_id, home, away, league):
    """GET /api/predictions/{id} returns non-None output with all markets."""
    if not BASE_URL:
        pytest.skip("REACT_APP_BACKEND_URL not set")
    url = f"{BASE_URL}/api/predictions/{fixture_id}"
    r = requests.get(url, timeout=60)
    assert r.status_code == 200, f"{url} → {r.status_code}: {r.text[:300]}"
    body = r.json()
    assert body is not None, "prediction engine returned None (Iter 80 regression)"
    _assert_dossier_shape(body, home_name=home, away_name=away, league_name=league)
