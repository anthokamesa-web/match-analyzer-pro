"""Iter 88 — Pytest suite for the Autonomous Betting Engine (Phase F).

Covers:
  - State-machine legality
  - Risk gate: each guardrail triggers reasons correctly
  - Risk gate: happy path lets a bet through
  - Dry-run flag flips during the first N bets
  - Canonical market whitelist + selection resolution
  - Ledger snapshot maths (hit rate, ROI, daily loss)
"""
from datetime import datetime, timedelta, timezone

import pytest

from auto_bet_engine import (
    AutoBetConfig,
    AutoBetState,
    SingleBetRequest,
    build_canonical_envelope,
    can_transition,
    compute_ledger_snapshot,
    dedup_key,
    evaluate_risk_gates,
)


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
def _req(**over) -> SingleBetRequest:
    base = dict(
        match_id="fx-123",
        home_team="Arsenal",
        away_team="Chelsea",
        league="Premier League",
        market_label="Over/Under 2.5 Goals",
        pick="Over",
        odds=1.85,
        stake=20.0,
        quantum_confidence=90.0,
        event_match_confidence=0.95,
        kickoff_utc=None,
        is_live=False,
    )
    base.update(over)
    return SingleBetRequest(**base)


def _cfg(**over) -> AutoBetConfig:
    base = dict(
        enabled=True,
        max_stake_per_bet=50.0,
        daily_loss_stop=200.0,
        min_odds=1.40,
        max_odds=5.00,
        max_open_positions=10,
        min_quantum_confidence=85.0,
        min_event_match_confidence=0.85,
        duplicate_window_hours=24,
        dry_run_first_n=3,
    )
    base.update(over)
    return AutoBetConfig(**base)


# ─────────────────────────────────────────────────────────────
# State machine
# ─────────────────────────────────────────────────────────────
def test_state_machine_happy_path():
    assert can_transition(AutoBetState.DRAFT, AutoBetState.VALIDATED)
    assert can_transition(AutoBetState.VALIDATED, AutoBetState.QUEUED)
    assert can_transition(AutoBetState.QUEUED, AutoBetState.PLACING)
    assert can_transition(AutoBetState.PLACING, AutoBetState.PLACED)
    assert can_transition(AutoBetState.PLACED, AutoBetState.SETTLED)


def test_state_machine_illegal_skips():
    # cannot jump over VALIDATED
    assert not can_transition(AutoBetState.DRAFT, AutoBetState.QUEUED)
    assert not can_transition(AutoBetState.DRAFT, AutoBetState.PLACED)
    # once SETTLED, nothing further
    for s in AutoBetState:
        assert not can_transition(AutoBetState.SETTLED, s)
    for s in AutoBetState:
        assert not can_transition(AutoBetState.REJECTED, s)


def test_state_machine_rejected_from_pre_placement_only():
    # DRAFT/VALIDATED/QUEUED can reject
    for s in (AutoBetState.DRAFT, AutoBetState.VALIDATED, AutoBetState.QUEUED):
        assert can_transition(s, AutoBetState.REJECTED)
    # once PLACING+, failure path is FAILED not REJECTED
    assert not can_transition(AutoBetState.PLACING, AutoBetState.REJECTED)
    assert not can_transition(AutoBetState.PLACED, AutoBetState.REJECTED)


# ─────────────────────────────────────────────────────────────
# Risk gates
# ─────────────────────────────────────────────────────────────
def test_happy_path_passes():
    v = evaluate_risk_gates(
        _req(), _cfg(),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert v.ok, v.reasons
    assert v.canonical_market_key == "FT_OU_GOALS"
    assert v.canonical_side == "over"
    assert v.dry_run is False  # past dry_run_first_n


def test_disabled_master_switch_blocks():
    v = evaluate_risk_gates(
        _req(), _cfg(enabled=False),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("disabled" in r.lower() for r in v.reasons)


def test_stake_over_cap_blocks():
    v = evaluate_risk_gates(
        _req(stake=500.0), _cfg(max_stake_per_bet=50.0),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("stake" in r.lower() for r in v.reasons)


def test_zero_or_negative_stake_blocks():
    v = evaluate_risk_gates(
        _req(stake=0.0), _cfg(),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok


def test_odds_below_min_blocks():
    v = evaluate_risk_gates(
        _req(odds=1.20), _cfg(min_odds=1.40),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("below min_odds" in r for r in v.reasons)


def test_odds_above_max_blocks():
    v = evaluate_risk_gates(
        _req(odds=12.0), _cfg(max_odds=5.0),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("above max_odds" in r for r in v.reasons)


def test_daily_loss_stop_blocks():
    v = evaluate_risk_gates(
        _req(), _cfg(daily_loss_stop=100.0),
        open_positions=0, daily_realised_loss=150.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("daily loss stop" in r.lower() for r in v.reasons)


def test_open_positions_cap_blocks():
    v = evaluate_risk_gates(
        _req(), _cfg(max_open_positions=5),
        open_positions=5, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok


def test_low_quantum_confidence_blocks():
    v = evaluate_risk_gates(
        _req(quantum_confidence=60.0), _cfg(min_quantum_confidence=85.0),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("quantum" in r.lower() for r in v.reasons)


def test_low_event_match_confidence_blocks():
    v = evaluate_risk_gates(
        _req(event_match_confidence=0.5), _cfg(min_event_match_confidence=0.85),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("event-match" in r.lower() for r in v.reasons)


def test_unknown_market_label_blocks():
    v = evaluate_risk_gates(
        _req(market_label="Alien Market That Doesn't Exist", pick="Yes"),
        _cfg(),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("canonical taxonomy" in r for r in v.reasons)
    assert v.canonical_market_key is None


def test_disallowed_canonical_market_blocks():
    v = evaluate_risk_gates(
        _req(market_label="Both Teams To Score", pick="Yes"),
        _cfg(allowed_markets=["FT_1X2"]),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("not allowed in config" in r for r in v.reasons)


def test_invalid_side_for_market_blocks():
    v = evaluate_risk_gates(
        _req(market_label="1X2", pick="Over"),  # Over is not a valid 1X2 side
        _cfg(allowed_markets=["FT_1X2"]),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    assert not v.ok
    assert any("valid side" in r for r in v.reasons)


def test_duplicate_blocks():
    v = evaluate_risk_gates(
        _req(), _cfg(),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=True,
    )
    assert not v.ok
    assert any("duplicate" in r.lower() for r in v.reasons)


def test_dry_run_active_during_first_n():
    v = evaluate_risk_gates(
        _req(), _cfg(dry_run_first_n=3),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=0, duplicate_exists=False,
    )
    assert v.ok
    assert v.dry_run is True

    v2 = evaluate_risk_gates(
        _req(), _cfg(dry_run_first_n=3),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=2, duplicate_exists=False,
    )
    assert v2.dry_run is True

    v3 = evaluate_risk_gates(
        _req(), _cfg(dry_run_first_n=3),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=3, duplicate_exists=False,
    )
    assert v3.dry_run is False


def test_multiple_failures_all_surface():
    v = evaluate_risk_gates(
        _req(stake=999.0, odds=20.0, quantum_confidence=10.0),
        _cfg(enabled=False),
        open_positions=99, daily_realised_loss=10000.0,
        placed_bets_count=0, duplicate_exists=True,
    )
    assert not v.ok
    # ensure ≥5 independent reasons
    assert len(v.reasons) >= 5


# ─────────────────────────────────────────────────────────────
# Canonical envelope + dedup
# ─────────────────────────────────────────────────────────────
def test_canonical_envelope_shape():
    v = evaluate_risk_gates(
        _req(), _cfg(),
        open_positions=0, daily_realised_loss=0.0,
        placed_bets_count=10, duplicate_exists=False,
    )
    env = build_canonical_envelope(_req(), v)
    assert env["canonical_market_key"] == "FT_OU_GOALS"
    assert env["canonical_side"] == "over"
    assert env["home_team"] == "Arsenal"
    assert env["match_id"] == "fx-123"


def test_dedup_key_stable():
    k1 = dedup_key("fx-1", "FT_OU_GOALS", "over")
    k2 = dedup_key("fx-1", "FT_OU_GOALS", "over")
    k3 = dedup_key("fx-1", "FT_OU_GOALS", "under")
    assert k1 == k2
    assert k1 != k3


# ─────────────────────────────────────────────────────────────
# Ledger snapshot
# ─────────────────────────────────────────────────────────────
def test_empty_ledger():
    snap = compute_ledger_snapshot([])
    assert snap.total_bets == 0
    assert snap.hit_rate == 0.0
    assert snap.roi_pct == 0.0


def _bet(state, stake=10.0, odds=2.0, verdict=None, payout=0.0, placed_at=None):
    doc = {"state": state, "stake": stake, "odds": odds}
    if placed_at:
        doc["placed_at"] = placed_at.isoformat()
    if verdict:
        doc["settlement"] = {"verdict": verdict, "payout": payout}
    return doc


def test_ledger_hit_rate_and_roi():
    now = datetime.now(timezone.utc)
    bets = [
        _bet("settled", 10, 2.0, "won", 20.0, now - timedelta(hours=1)),
        _bet("settled", 10, 2.0, "won", 20.0, now - timedelta(hours=2)),
        _bet("settled", 10, 2.0, "lost", 0.0, now - timedelta(hours=3)),
        _bet("settled", 10, 2.0, "void", 10.0, now - timedelta(hours=4)),
        _bet("placed", 10, 2.0),  # still open
    ]
    snap = compute_ledger_snapshot(bets, now=now)
    assert snap.total_bets == 5
    assert snap.settled_wins == 2
    assert snap.settled_losses == 1
    assert snap.settled_voids == 1
    assert snap.open_positions == 1
    # 2 wins / 3 graded → 66.67 (wins+losses only; voids excluded)
    assert snap.hit_rate == pytest.approx(66.67, abs=0.1)
    # settled staked = 40, returned = 50 → ROI 25%
    assert snap.roi_pct == pytest.approx(25.0, abs=0.1)
    assert snap.daily_realised_loss == 10.0  # 1 loss in rolling 24h


def test_ledger_daily_loss_window():
    now = datetime.now(timezone.utc)
    bets = [
        _bet("settled", 50, 2.0, "lost", 0.0, now - timedelta(hours=10)),   # within 24h
        _bet("settled", 50, 2.0, "lost", 0.0, now - timedelta(hours=30)),   # outside
    ]
    snap = compute_ledger_snapshot(bets, now=now)
    assert snap.daily_realised_loss == 50.0
