"""
Iter 69 — x5 Odds Elite selector.

Same historical-market-driven Elite engine used by Top 20 Elite, but
restricted to the 3 Double Chance / Halftime markets that power the
existing x5 accumulator (Double Chance, HT BTTS, HT O/U 0.5) and
targeted at a cumulative implied-odds product ≥ 5.0x rather than a
fixed pick count.

Design
──────
- Reuses `top20_elite.compute_market_profiles(db)` for the (league ×
  market × prediction) historical strength store.
- Reuses `top20_elite._composite_score(...)` and `_penalties(...)` so the
  quality scoring, tier bands, red-flag detection and shrinkage logic
  are identical to the Top 20 Elite selector.
- Applies the same progressive-relaxation ladder (A-preferred →
  B-strong → C-acceptable → D-fallback-1/2/3) so we always fill enough
  legs to reach the 5.0x product when the schedule permits.
- 1 leg per fixture, ranked by quality_score DESC.  Stops accumulating
  the moment `product ≥ TARGET_PARLAY_ODDS`.
- Never selects High risk.  Never returns a leg that fails the
  Elite hard floors (75% acc / 72% shrunk / 70% recent-10).

Public API
──────────
    await select_x5_elite(db, day_payload) -> Dict
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Dict, List, Optional

from top20_elite import (
    compute_market_profiles,
    _assign_tier,
    _baselines,
    _build_candidates,
    _norm_pred,
    _penalties,
    _composite_score,
    _flatten_day,
    _apply_betway_league_filter,
    get_settings,
    ASYMMETRIC_DOWNSIDE_MARKETS,
    MIN_SAMPLE_ACCEPTABLE,
    MIN_SAMPLE_LAST_RESORT,
    MIN_SAMPLE_PREFERRED,
    CONFIDENCE_HARD_FLOOR,
)
# Iter 280 — share the canonical model-implied price formula + the
# bookmaker combined-odds helper with `x5_list_builder` so both x5
# paths produce identical model prices (prior code had THREE different
# clamps across x5 list / x5 elite / frontend — see MODEL_PRICE_CLAMP).
from x5_list_builder import (
    model_implied_price,
    bookmaker_combined,
    MODEL_TARGET_PRODUCT,
    MODEL_PRICE_ROUND_DP,
)

logger = logging.getLogger(__name__)

# ── x5 constants ─────────────────────────────────────────────────────────
X5_MARKETS = {"Double Chance", "HT BTTS", "HT O/U 0.5"}
# Iter 280 — model-implied product target (NOT a bookmaker target).
# Reuse the shared constant so there's only one source of truth across
# x5 list builder + x5 elite + the frontend `x5Pricing.js` module.
TARGET_PARLAY_ODDS = MODEL_TARGET_PRODUCT
MAX_LEGS = 25


def _implied_odds(confidence: float) -> float:
    """Legacy alias for :func:`model_implied_price` (Iter 280).

    The historical ``round(100 / clamp(c, 1, 100), 3)`` implementation
    used a DIFFERENT clamp than `x5_list_builder.implied_odds` which
    produced subtly different parlay products on the same pool.  Both
    paths now call the canonical formula.
    """
    return model_implied_price(confidence)


async def select_x5_elite(db, day_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Build the x5-Elite accumulator (DC + HT markets, product ≥ 5.0x)."""
    profiles = await compute_market_profiles(db)
    # Filter today's markets to the x5 subset before feeding the
    # candidate builder so we don't pay to score irrelevant markets.
    markets = [m for m in _flatten_day(day_payload) if m.get("market_type") in X5_MARKETS]

    # Iter 278 — country-aware Betway eligibility gate BEFORE candidate
    # scoring.  Mirrors the Top-20 Elite pipeline (same helper, same
    # `top20_elite_settings.betway_league_filter_enabled` toggle) so a
    # single user policy covers both selectors.  Honours an explicit
    # upstream `betway_eligible=False` (never upgrades it).
    settings = await get_settings(db)
    betway_filter_on = bool(settings.get("betway_league_filter_enabled"))
    if betway_filter_on:
        markets, betway_diag = _apply_betway_league_filter(markets)
    else:
        unique_ids = {m.get("match_id") for m in markets if m.get("match_id")}
        # Even with the catalog gate OFF, upstream explicit False wins:
        # we never erase it — the config toggle covers catalog policy,
        # not already-rendered admin/compiler decisions.
        markets = [m for m in markets if m.get("betway_eligible") is not False]
        kept_ids = {m.get("match_id") for m in markets if m.get("match_id")}
        betway_diag = {
            "matches_before_betway_filter": len(unique_ids),
            "matches_after_betway_filter": len(kept_ids),
            "matches_dropped_betway_filter": len(unique_ids - kept_ids),
            "leagues_in_payload": None,
            "leagues_kept": None,
            "leagues_dropped": None,
            "mode": "explicit_false_only",
        }

    # Progressive relaxation ladder — same 6 stages as Top 20 Elite.
    # Every stage still respects the hard floors baked into
    # `_build_candidates`, so we never accept a sub-75% profile.
    stages = [
        ("A-preferred",   85, MIN_SAMPLE_PREFERRED,   False, True),
        ("B-strong",      82, MIN_SAMPLE_PREFERRED,   False, True),
        ("C-acceptable",  80, MIN_SAMPLE_ACCEPTABLE,  False, True),
        ("D-fallback-1",  78, MIN_SAMPLE_ACCEPTABLE,  True,  True),
        ("D-fallback-2",  76, MIN_SAMPLE_LAST_RESORT, True,  True),
        ("D-fallback-3",  CONFIDENCE_HARD_FLOOR, 0,   True,  False),
    ]

    pool: List[Dict[str, Any]] = []
    seen: set = set()
    stage_counts: Dict[str, int] = {}
    for name, conf, sample, medium, require_profile in stages:
        for c in _build_candidates(markets, profiles, name, conf, sample, medium, require_profile):
            key = (c["match_id"], c["market_type"], _norm_pred(c["prediction"], c["market_type"]))
            if key in seen:
                continue
            seen.add(key)
            pool.append(c)
        stage_counts[name] = len(pool)
        # For x5, we can stop widening as soon as we have plenty of DC/HT
        # legs to hit 5x — but be generous (10x pool) so tier ordering
        # can push cleaner picks up front.
        if len(pool) >= 30:
            break

    pool.sort(key=lambda c: (-c["quality_score"], -float(c.get("confidence") or 0)))

    # Accumulate 1 leg per fixture until product >= TARGET_PARLAY_ODDS.
    used_fixtures: Dict[Any, int] = defaultdict(int)
    legs: List[Dict[str, Any]] = []
    product = 1.0
    for c in pool:
        if len(legs) >= MAX_LEGS:
            break
        if used_fixtures[c["match_id"]] >= 1:
            continue
        odds = _implied_odds(c["confidence"])
        # Iter 280 — stamp canonical model-implied price alongside the
        # legacy `implied_odds` alias (same value, named for clarity).
        legs.append({**c, "implied_odds": odds, "model_implied_price": odds})
        used_fixtures[c["match_id"]] += 1
        product *= odds
        if product >= TARGET_PARLAY_ODDS:
            break

    # Human-readable rationale line per leg (identical style to
    # Top 20 Elite so the two tabs read as siblings).
    for c in legs:
        recent = c.get("recent_20_accuracy") or c.get("recent_10_accuracy") or c.get("recent_30_accuracy")
        parts = [f"Tier {c['tier']}"]
        if c.get("historical_accuracy") is not None:
            parts.append(f"{c['historical_accuracy']:.0f}% historical (n={c['sample_size']})")
        else:
            parts.append("no historical profile yet")
        if recent is not None:
            parts.append(f"recent {recent:.0f}%")
        parts.append(f"confidence {c['confidence']:.0f}%")
        parts.append(f"odds {c['implied_odds']:.2f}")
        c["elite_rationale"] = " · ".join(parts)

    hit_target = product >= TARGET_PARLAY_ODDS
    # Iter 280 — bookmaker combined odds (unavailable unless every leg
    # carries a fresh, valid quote; we never substitute `_implied_odds`).
    book = bookmaker_combined(legs)
    return {
        "count": len(legs),
        # Canonical, explicitly-named model fields (Iter 280).
        "model_product": round(product, MODEL_PRICE_ROUND_DP),
        "model_target_product": TARGET_PARLAY_ODDS,
        "model_target_hit": hit_target,
        # Bookmaker combined odds — NEVER substitutes the model price.
        "bookmaker_product": book["product"],
        "bookmaker_product_available": book["available"],
        "bookmaker_product_reason": book["reason"],
        "bookmaker_product_details": book["details"],
        # Legacy aliases — same values, old names, for backward compat.
        "target_product": TARGET_PARLAY_ODDS,
        "product": round(product, MODEL_PRICE_ROUND_DP),
        "hit_target": hit_target,
        "criteria_version": "iter280-model-vs-bookmaker-split",
        "profile_count": len(profiles),
        "candidates_considered": len(pool),
        "stage_progression": stage_counts,
        "tier_counts": {t: sum(1 for l in legs if l["tier"] == t) for t in ("A", "B", "C", "D")},
        "betway_league_filter_enabled": betway_filter_on,
        "betway_league_filter_diag": betway_diag,
        "picks": legs,
    }
