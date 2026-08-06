"""Iter 207b — extend the no-fabrication pattern to cards_market and
compute_win_probs.

* `cards_market` returns None when neither team has a real
  `defensive_solidity` value.  Previously both defaulted to 50 →
  zero aggression proxy → fabricated card pick driven entirely by
  league baseline + ref multiplier.

* `compute_win_probs` returns None when BOTH teams are missing
  `momentum.momentum_score` AND no real market odds are present.
  Previously both defaulted to 50 → 33/33/33-ish prior + tiny H2H
  skew → fabricated 1X2 pick.
"""
from extended_markets import cards_market
from prediction_math import compute_win_probs


# ── cards_market ────────────────────────────────────────────────────────

def test_cards_market_skips_when_no_defensive_data():
    out = cards_market(
        home_form={},  # no defensive_solidity
        away_form={},
        league_name="Premier League",
        league_baseline={"avg_cards_total": 4.5},
        referee_profile={"card_multiplier": 1.1},
    )
    assert out is None


def test_cards_market_computes_when_at_least_one_side_has_data():
    """Honest single-sided computation — other side uses 50 mid
    baseline, gate above already verified at least one real signal."""
    out = cards_market(
        home_form={"defensive_solidity": 30},
        away_form={},   # no defensive_solidity → mid 50 used
        league_name="Premier League",
        league_baseline={"avg_cards_total": 4.5},
        referee_profile={"card_multiplier": 1.1},
    )
    assert out is not None
    assert out.get("market_type") == "Total Cards" or "Cards" in str(out.get("market_type", ""))
    assert 0 <= out.get("confidence", 0) <= 100


def test_cards_market_full_data_unchanged():
    out = cards_market(
        home_form={"defensive_solidity": 35, "win_percentage": 55},
        away_form={"defensive_solidity": 45, "win_percentage": 40},
        league_name="Premier League",
        league_baseline={"avg_cards_total": 4.5},
        referee_profile={"card_multiplier": 1.1},
    )
    assert out is not None
    assert out.get("prediction")


# ── compute_win_probs ──────────────────────────────────────────────────

def test_compute_win_probs_returns_none_when_no_momentum_and_no_odds():
    out = compute_win_probs(
        home_form={},  # no momentum
        away_form={},
        h2h={"last_5_meetings": {"home_wins": 2, "draws": 1, "away_wins": 2}},
        odds=None,
    )
    assert out is None


def test_compute_win_probs_returns_none_when_no_momentum_and_fake_odds():
    """Fake odds (source != api-sports) must not rescue the function —
    the model needs REAL data."""
    out = compute_win_probs(
        home_form={},
        away_form={},
        h2h={},
        odds={"source": "betfair", "1X2_odds": {"home_win": 2.1, "draw": 3.4, "away_win": 3.2}},
    )
    assert out is None


def test_compute_win_probs_computes_when_real_odds_available():
    """Even without momentum, real api-sports odds should let us
    compute a 1X2 (uses the market-implied probabilities path)."""
    out = compute_win_probs(
        home_form={},
        away_form={},
        h2h={},
        odds={"source": "api-sports", "1X2_odds": {"home_win": 2.0, "draw": 3.5, "away_win": 3.5}},
    )
    assert out is not None
    p_h, p_d, p_a = out
    assert abs(p_h + p_d + p_a - 1.0) < 0.01
    assert p_h > p_a  # home is the favourite per the odds


def test_compute_win_probs_computes_when_one_side_has_momentum():
    out = compute_win_probs(
        home_form={"momentum": {"momentum_score": 70}},
        away_form={},   # missing — uses mid 50 baseline
        h2h={},
        odds=None,
    )
    assert out is not None
    p_h, p_d, p_a = out
    assert abs(p_h + p_d + p_a - 1.0) < 0.01
    assert p_h > p_a  # home with momentum 70 should beat away with 50


def test_compute_win_probs_full_data_unchanged():
    out = compute_win_probs(
        home_form={"momentum": {"momentum_score": 65}},
        away_form={"momentum": {"momentum_score": 45}},
        h2h={"last_5_meetings": {"home_wins": 3, "draws": 1, "away_wins": 1}},
        odds=None,
    )
    assert out is not None
    p_h, p_d, p_a = out
    assert abs(p_h + p_d + p_a - 1.0) < 0.01
