"""Bayesian belief update — combines prior (statistical model output)
with evidence (xG signal, form momentum, market odds when trustworthy).

We model each market's probability as a Beta distribution
(Beta(alpha, beta) is the conjugate prior for a Bernoulli outcome).
Each piece of evidence updates the distribution; the posterior mean
is the final probability.

This avoids the "70% on every market" trap of un-calibrated stacking.
"""
from __future__ import annotations

import math
from typing import Iterable, Tuple


def _to_alpha_beta(p: float, strength: float) -> Tuple[float, float]:
    """Convert (mean, strength) → Beta(alpha, beta) parameters.

    strength > 0; higher = tighter belief.  strength=10 ≈ "we have
    seen 10 trials worth of this signal".
    """
    p = max(0.001, min(0.999, p))
    strength = max(0.5, strength)
    alpha = p * strength
    beta = (1.0 - p) * strength
    return alpha, beta


def bayesian_update(
    prior_p: float,
    prior_strength: float,
    evidence: Iterable[Tuple[float, float]],
) -> float:
    """Combine prior probability with evidence (p, strength) tuples.

    Returns the posterior probability (Beta mean: a / (a + b)).
    """
    a, b = _to_alpha_beta(prior_p, prior_strength)
    for ev_p, ev_strength in evidence:
        if ev_strength <= 0:
            continue
        ea, eb = _to_alpha_beta(ev_p, ev_strength)
        a += ea - 1.0
        b += eb - 1.0
    a = max(0.1, a)
    b = max(0.1, b)
    return a / (a + b)


def shrink_to_market_average(p_model: float, p_market: float, market_weight: float = 0.25) -> float:
    """Soft-shrink the model's probability toward the market's implied
    probability.  Market odds are noisy but absorb information we
    don't have — using them at weight 0.25 typically beats either
    pure model or pure market.

    market_weight ∈ [0, 1].  0 = trust model, 1 = trust market only.
    """
    market_weight = max(0.0, min(1.0, float(market_weight)))
    return (1.0 - market_weight) * p_model + market_weight * p_market


def implied_prob_from_decimal(odds: float, vig: float = 0.05) -> float:
    """Decimal odds → vig-adjusted implied probability."""
    if odds <= 1.0:
        return 0.99
    raw = 1.0 / odds
    return max(0.001, min(0.999, raw / (1.0 + vig)))


def kelly_fraction(p: float, decimal_odds: float, kelly_frac: float = 0.25) -> float:
    """Fractional Kelly stake — useful for value-edge scoring."""
    if decimal_odds <= 1.0 or p <= 0.0:
        return 0.0
    b = decimal_odds - 1.0
    q = 1.0 - p
    edge = (b * p - q) / b
    return max(0.0, edge * kelly_frac)


def confidence_to_risk_tier(p: float) -> str:
    if p >= 0.80:
        return "Safe"
    if p >= 0.65:
        return "Value"
    if p >= 0.50:
        return "Moderate"
    return "High Risk"


def calibrate_with_historical(p_raw: float, hit_rate: float, samples: int, anchor: int = 30) -> float:
    """Pull the raw probability toward the *actual* historical hit-rate
    for this market+league+bucket.  Tighter pull when we have lots of
    samples, looser when we don't (samples=30 → 50/50 split).
    """
    if samples <= 0:
        return p_raw
    weight = min(1.0, samples / (samples + anchor))
    return (1.0 - weight) * p_raw + weight * hit_rate
