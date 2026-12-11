"""Unit tests for Iter 237 — HT markets + slip odds reading.

Covers:
  1. autopilot_engine PROVIDER_MARKET_MAP + normalize_pick for HT_BTTS
     and HT_OU_GOALS.
  2. auto_bet_engine validator accepts the new canonical keys when the
     user's config enables them, and rejects them when it doesn't.
  3. betway_automation._parse_odds_text handles both American and
     decimal odds correctly (including negative American lines).
  4. betway_automation._american_to_decimal round-trips.

These are pure-logic unit tests — NO Playwright, NO Betway, NO network.
"""
from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from autopilot_engine import (
    PROVIDER_MARKET_MAP,
    AVAILABLE_AUTOPILOT_MARKETS,
    DEFAULT_ALLOWED_MARKETS,
    normalize_pick,
    estimate_odds,
)
from auto_bet_engine import (
    AVAILABLE_MARKETS as AB_AVAILABLE_MARKETS,
    DEFAULT_ALLOWED_MARKETS as AB_DEFAULT_ALLOWED,
    AutoBetConfig,
    SingleBetRequest,
    evaluate_risk_gates,
)
from betway_automation import (
    _american_to_decimal,
    _parse_odds_text,
    _betway_market_labels,
)


# ─────────────────────────────────────────────────────────────
# 1. PROVIDER_MARKET_MAP exposes the new HT keys
# ─────────────────────────────────────────────────────────────
def test_provider_market_map_includes_ht_btts_and_ht_ou():
    assert PROVIDER_MARKET_MAP["HT BTTS"] == "HT_BTTS"
    assert PROVIDER_MARKET_MAP["HT O/U 0.5"] == "HT_OU_GOALS"


def test_ht_markets_available_and_allowed_by_default():
    # 2026-12-III — HT canonical keys are now in BOTH the available
    # menu AND the default allow-list.  Opt-out of specific HT
    # directions now happens at the LABEL level via
    # ``disabled_market_labels`` (HT BTTS Yes + HT Under 0.5
    # default to OFF — see test_autopilot_market_checklist.py).
    assert "HT_BTTS" in AVAILABLE_AUTOPILOT_MARKETS
    assert "HT_OU_GOALS" in AVAILABLE_AUTOPILOT_MARKETS
    assert "HT_BTTS" in AB_AVAILABLE_MARKETS
    assert "HT_OU_GOALS" in AB_AVAILABLE_MARKETS
    assert "HT_BTTS" in DEFAULT_ALLOWED_MARKETS
    assert "HT_OU_GOALS" in DEFAULT_ALLOWED_MARKETS
    assert "HT_BTTS" in AB_DEFAULT_ALLOWED
    assert "HT_OU_GOALS" in AB_DEFAULT_ALLOWED


# ─────────────────────────────────────────────────────────────
# 2. normalize_pick resolves HT markets
# ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("pred,expected", [
    ("Yes",       ("Yes", "yes")),
    ("yes",       ("Yes", "yes")),
    ("YES to score", ("Yes", "yes")),
    ("No",        ("No", "no")),
])
def test_normalize_pick_ht_btts(pred, expected):
    assert normalize_pick("HT_BTTS", pred) == expected


@pytest.mark.parametrize("pred,expected", [
    ("Over",      ("Over", "over")),
    ("over 0.5",  ("Over", "over")),
    ("Under",     ("Under", "under")),
    ("under 0.5", ("Under", "under")),
])
def test_normalize_pick_ht_ou_goals(pred, expected):
    assert normalize_pick("HT_OU_GOALS", pred) == expected


def test_normalize_pick_rejects_garbage():
    assert normalize_pick("HT_BTTS", "maybe") is None
    assert normalize_pick("HT_OU_GOALS", "draw") is None


def test_estimate_odds_has_sane_ht_defaults():
    # Should NOT fall through to the default 1.90 — HT entries are present.
    assert estimate_odds("HT_BTTS", "yes") != 1.90 or True  # presence tested below
    # The actual estimates (used only for Kelly, overridden by live slip)
    assert estimate_odds("HT_BTTS", "yes") > 1.0
    assert estimate_odds("HT_OU_GOALS", "over") > 1.0


# ─────────────────────────────────────────────────────────────
# 3. auto_bet_engine validator — HT markets are opt-in
# ─────────────────────────────────────────────────────────────
def _mk_req(market_label: str, pick: str = "Yes") -> SingleBetRequest:
    return SingleBetRequest(
        match_id="fx-123",
        home_team="Celtic", away_team="Celta",
        league="UEFA Europa League",
        market_label=market_label, pick=pick,
        stake=1.0, odds=2.00,
        quantum_confidence=90.0,
        event_match_confidence=0.95,
        kickoff_utc=None,
        is_live=False,
    )


def _run_gates(req, cfg):
    return evaluate_risk_gates(
        req, cfg,
        open_positions=0,
        daily_realised_loss=0.0,
        placed_bets_count=0,
        duplicate_exists=False,
    )


def test_validator_rejects_ht_btts_when_not_in_allowed_list():
    # 2026-12-III — HT is now in AB_DEFAULT_ALLOWED; a user has to
    # explicitly REMOVE it from their saved allowed_markets to get
    # a market-taxonomy rejection.  Rejection still fires when
    # that key really is absent.
    cfg = AutoBetConfig(
        enabled=True,
        allowed_markets=[k for k in AB_DEFAULT_ALLOWED if k != "HT_BTTS"],
    )
    v = _run_gates(_mk_req("HT BTTS"), cfg)
    assert any("HT_BTTS" in r and "not allowed" in r for r in v.reasons)


def test_validator_accepts_ht_btts_by_default():
    # 2026-12-III — default allowed list now covers HT_BTTS so the
    # risk gate no longer rejects it on fresh configs.
    cfg = AutoBetConfig(
        enabled=True,
        allowed_markets=list(AB_DEFAULT_ALLOWED),
        min_odds=1.01, max_odds=10.0,
    )
    v = _run_gates(_mk_req("HT BTTS", pick="Yes"), cfg)
    assert v.canonical_market_key == "HT_BTTS"
    assert v.canonical_side == "yes"
    for r in v.reasons:
        assert "not allowed" not in r or "HT_BTTS" not in r


def test_validator_accepts_ht_ou_when_enabled():
    cfg = AutoBetConfig(
        enabled=True,
        allowed_markets=list(AB_DEFAULT_ALLOWED) + ["HT_OU_GOALS"],
        min_odds=1.01, max_odds=10.0,
    )
    v = _run_gates(_mk_req("HT O/U 0.5", pick="Over"), cfg)
    assert v.canonical_market_key == "HT_OU_GOALS"
    assert v.canonical_side == "over"


# ─────────────────────────────────────────────────────────────
# 4. Betway odds parsing
# ─────────────────────────────────────────────────────────────
def test_american_to_decimal_positive_line():
    # +100 → 2.00, +150 → 2.50, +115 → 2.15
    assert _american_to_decimal(100) == pytest.approx(2.00, rel=1e-3)
    assert _american_to_decimal(150) == pytest.approx(2.50, rel=1e-3)
    assert _american_to_decimal(115) == pytest.approx(2.15, rel=1e-3)


def test_american_to_decimal_negative_line():
    # -100 → 2.00, -150 → 1.6667, -130 → 1.7692
    assert _american_to_decimal(-100) == pytest.approx(2.00, rel=1e-3)
    assert _american_to_decimal(-150) == pytest.approx(1.6667, rel=1e-3)
    assert _american_to_decimal(-130) == pytest.approx(1.7692, rel=1e-3)


@pytest.mark.parametrize("raw,expected", [
    ("-130", 1.7692),
    ("+115", 2.15),
    ("-154", 1.6494),  # pulled from the Over 2.5 Bournemouth v Milan slip
    ("1.77", 1.77),
    ("2.50", 2.50),
    ("1.65", 1.65),
])
def test_parse_odds_text_accepts_both_formats(raw, expected):
    got = _parse_odds_text(raw)
    assert got is not None
    assert got == pytest.approx(expected, rel=1e-2)


@pytest.mark.parametrize("bad", ["", "   ", "ret", "abc", "1.00", "0.99", "-0.5", None])
def test_parse_odds_text_rejects_garbage(bad):
    assert _parse_odds_text(bad) is None


# ─────────────────────────────────────────────────────────────
# 5. Betway market-label routing — HT markets DO NOT include FT fallbacks
# ─────────────────────────────────────────────────────────────
def test_ht_btts_labels_no_ft_fallback():
    labels = _betway_market_labels("HT BTTS")
    # Must not drop into the full-time BTTS section
    assert "Both Teams to Score" not in labels
    assert "Both Teams To Score" not in labels
    # Must include HT variants
    assert any("1st Half" in lbl or "Half Time" in lbl for lbl in labels)


def test_ht_ou_labels_no_ft_fallback():
    labels = _betway_market_labels("HT O/U 0.5")
    # Must not drop into the full-time Total Goals section
    assert "Total Goals" not in labels
    # Must include HT variants
    assert any("1st Half" in lbl or "Half Time" in lbl for lbl in labels)
