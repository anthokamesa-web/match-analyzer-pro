"""Iter 90 — Phase G: Parlay engine pure-function tests."""
from __future__ import annotations

import pytest

from auto_bet_engine import AutoBetConfig
from parlay_engine import (
    ParlayConfig,
    ParlayLeg,
    ParlayRequest,
    evaluate_parlay,
    new_slip_id,
    parlay_dedup_key,
    to_betway_selections,
)


def _leg(match_id="m-1", home="A", away="B", market="Both Teams to Score (BTTS)",
         pick="Yes", odds=1.80, conf=85.0, emc=0.95):
    return ParlayLeg(
        match_id=match_id, home_team=home, away_team=away, league="UEL",
        market_label=market, pick=pick, odds=odds,
        quantum_confidence=conf, event_match_confidence=emc,
    )


def _parlay_cfg(**over):
    base = dict(enabled=True, min_legs=2, max_legs=5,
                min_combined_odds=1.80, max_combined_odds=25.0,
                min_leg_confidence=70.0, min_slip_confidence=40.0,
                max_stake_per_slip=20.0, daily_slip_loss_stop=100.0,
                duplicate_window_hours=24, allow_same_fixture_legs=False)
    base.update(over)
    return ParlayConfig.from_dict(base)


def _autobet_cfg(**over):
    base = dict(enabled=True, min_odds=1.20, max_odds=15.0,
                min_quantum_confidence=85.0, min_event_match_confidence=0.85,
                allowed_markets=["FT_1X2","FT_OU_GOALS","FT_BTTS","FT_DNB","FT_DOUBLE_CHANCE"],
                duplicate_window_hours=24, dry_run_first_n=0)
    base.update(over)
    return AutoBetConfig.from_dict(base)


# ────────────────────────────────────────────────────────────
# evaluate_parlay — happy path
# ────────────────────────────────────────────────────────────
def test_happy_path_two_legs_passes():
    req = ParlayRequest(legs=[_leg(match_id="m-1"), _leg(match_id="m-2", home="C", away="D")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg())
    assert v.ok, v.reasons
    assert v.combined_odds == pytest.approx(1.80 * 1.80, abs=1e-4)
    assert v.slip_confidence_pct == pytest.approx(0.85 * 0.85 * 100, abs=0.1)


def test_potential_return_matches_combined_odds():
    # Not computed by the engine but used by routes — assert the math stays sane
    req = ParlayRequest(legs=[_leg(match_id="m-1"), _leg(match_id="m-2", home="C", away="D")], stake=10.0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg())
    assert v.ok
    assert round(req.stake * v.combined_odds, 2) == pytest.approx(32.40, abs=0.1)


# ────────────────────────────────────────────────────────────
# Slip-level rejections
# ────────────────────────────────────────────────────────────
def test_rejects_disabled():
    req = ParlayRequest(legs=[_leg(), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(enabled=False), _autobet_cfg())
    assert not v.ok
    assert any("disabled" in r.lower() for r in v.reasons)


def test_rejects_too_few_legs():
    req = ParlayRequest(legs=[_leg()], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(min_legs=2), _autobet_cfg())
    assert not v.ok
    assert any("at least 2 legs" in r.lower() for r in v.reasons)


def test_rejects_too_many_legs():
    legs = [_leg(match_id=f"m-{i}") for i in range(6)]
    req = ParlayRequest(legs=legs, stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(max_legs=5), _autobet_cfg())
    assert not v.ok
    assert any("max_legs" in r.lower() for r in v.reasons)


def test_rejects_stake_over_slip_cap():
    req = ParlayRequest(legs=[_leg(), _leg(match_id="m-2")], stake=50.0)
    v = evaluate_parlay(req, _parlay_cfg(max_stake_per_slip=20.0), _autobet_cfg())
    assert not v.ok
    assert any("max_stake_per_slip" in r.lower() for r in v.reasons)


def test_rejects_negative_stake():
    req = ParlayRequest(legs=[_leg(), _leg(match_id="m-2")], stake=0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg())
    assert not v.ok


def test_rejects_combined_odds_below_min():
    # Two very short legs → 1.05 * 1.05 = 1.1025 which is < 1.80
    req = ParlayRequest(legs=[_leg(odds=1.05), _leg(match_id="m-2", odds=1.05)], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(min_combined_odds=1.80), _autobet_cfg(min_odds=1.01))
    assert not v.ok
    assert any("combined odds" in r.lower() and "below" in r.lower() for r in v.reasons)


def test_rejects_combined_odds_above_max():
    # 10x10 = 100 > 25
    req = ParlayRequest(legs=[_leg(odds=10), _leg(match_id="m-2", odds=10)], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(max_combined_odds=25.0),
                        _autobet_cfg(max_odds=15.0))
    assert not v.ok


def test_rejects_slip_confidence_below_floor():
    # Two 70% legs → 0.7*0.7 = 49% < 50% floor
    req = ParlayRequest(legs=[_leg(conf=70), _leg(match_id="m-2", conf=70)], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(min_slip_confidence=50.0, min_leg_confidence=70.0),
                        _autobet_cfg())
    assert not v.ok
    assert any("slip confidence" in r.lower() for r in v.reasons)


def test_rejects_daily_loss_stop():
    req = ParlayRequest(legs=[_leg(), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(daily_slip_loss_stop=50.0),
                        _autobet_cfg(), daily_slip_loss=100.0)
    assert not v.ok


def test_rejects_duplicate_slip():
    req = ParlayRequest(legs=[_leg(), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg(), duplicate_slip_exists=True)
    assert not v.ok
    assert any("duplicate slip" in r.lower() for r in v.reasons)


def test_rejects_same_fixture_two_legs():
    req = ParlayRequest(legs=[_leg(match_id="m-same"),
                              _leg(match_id="m-same", market="Over/Under 2.5", pick="Over")],
                        stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(allow_same_fixture_legs=False), _autobet_cfg())
    assert not v.ok
    assert any("duplicate fixture" in r.lower() for r in v.reasons)


def test_allows_same_fixture_when_flag_on():
    req = ParlayRequest(legs=[_leg(match_id="m-same"),
                              _leg(match_id="m-same", market="Over/Under 2.5", pick="Over")],
                        stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(allow_same_fixture_legs=True), _autobet_cfg())
    # Still fails whichever gate — but shouldn't fail on duplicate fixture
    assert not any("duplicate fixture" in r.lower() for r in v.reasons)


# ────────────────────────────────────────────────────────────
# Leg-level rejections
# ────────────────────────────────────────────────────────────
def test_leg_rejects_unknown_market():
    req = ParlayRequest(legs=[_leg(market="Mystery Market"), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg())
    assert not v.ok
    assert not v.leg_verdicts[0].ok
    assert v.leg_verdicts[1].ok


def test_leg_rejects_bad_pick_for_market():
    req = ParlayRequest(legs=[_leg(market="Both Teams to Score (BTTS)", pick="Maybe"),
                              _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg())
    assert not v.ok
    assert not v.leg_verdicts[0].ok


def test_leg_rejects_odds_below_min():
    req = ParlayRequest(legs=[_leg(odds=1.05), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(), _autobet_cfg(min_odds=1.20))
    assert not v.ok
    assert not v.leg_verdicts[0].ok


def test_leg_rejects_confidence_below_min():
    req = ParlayRequest(legs=[_leg(conf=60), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(min_leg_confidence=70.0), _autobet_cfg())
    assert not v.ok
    assert not v.leg_verdicts[0].ok


def test_leg_rejects_market_not_in_allowed():
    req = ParlayRequest(legs=[_leg(), _leg(match_id="m-2")], stake=5.0)
    v = evaluate_parlay(req, _parlay_cfg(),
                        _autobet_cfg(allowed_markets=["FT_1X2"]))
    assert not v.ok
    assert all(not lv.ok for lv in v.leg_verdicts)


# ────────────────────────────────────────────────────────────
# Dedup key — ordering invariant
# ────────────────────────────────────────────────────────────
def test_dedup_key_is_order_invariant():
    req_a = ParlayRequest(legs=[_leg(match_id="m-1"), _leg(match_id="m-2", home="C", away="D")], stake=5.0)
    req_b = ParlayRequest(legs=[_leg(match_id="m-2", home="C", away="D"), _leg(match_id="m-1")], stake=5.0)
    v_a = evaluate_parlay(req_a, _parlay_cfg(), _autobet_cfg())
    v_b = evaluate_parlay(req_b, _parlay_cfg(), _autobet_cfg())
    assert parlay_dedup_key(req_a.legs, v_a.leg_verdicts) == parlay_dedup_key(req_b.legs, v_b.leg_verdicts)


def test_dedup_key_changes_with_different_pick():
    req_a = ParlayRequest(legs=[_leg(match_id="m-1", pick="Yes"), _leg(match_id="m-2")], stake=5.0)
    req_b = ParlayRequest(legs=[_leg(match_id="m-1", pick="No"), _leg(match_id="m-2")], stake=5.0)
    v_a = evaluate_parlay(req_a, _parlay_cfg(), _autobet_cfg())
    v_b = evaluate_parlay(req_b, _parlay_cfg(), _autobet_cfg())
    assert parlay_dedup_key(req_a.legs, v_a.leg_verdicts) != parlay_dedup_key(req_b.legs, v_b.leg_verdicts)


def test_new_slip_id_unique():
    assert new_slip_id() != new_slip_id()


# ────────────────────────────────────────────────────────────
# to_betway_selections shape
# ────────────────────────────────────────────────────────────
def test_to_betway_selections_shape():
    req = ParlayRequest(legs=[_leg()], stake=5.0)
    sel = to_betway_selections(req)
    assert len(sel) == 1
    assert sel[0]["match_id"] == "m-1"
    assert sel[0]["market_label"] == "Both Teams to Score (BTTS)"
    assert sel[0]["pick"] == "Yes"
    assert sel[0]["odds"] == 1.80


# ────────────────────────────────────────────────────────────
# Config round-trip
# ────────────────────────────────────────────────────────────
def test_parlay_config_round_trip():
    cfg = ParlayConfig.from_dict({"enabled": True, "min_legs": 3, "min_leg_confidence": 72.5})
    d = cfg.to_dict()
    cfg2 = ParlayConfig.from_dict(d)
    assert cfg2.enabled is True
    assert cfg2.min_legs == 3
    assert cfg2.min_leg_confidence == 72.5
