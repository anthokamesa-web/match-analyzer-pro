"""Iter 145bl — Quantum auto-learning + Kelly stake-sizing pass.

After the raw Quantum ensemble emits its markets, this module:

  1. Pulls per-(market, league) and per-team calibration buckets that
     `quantum_calibration` built from settled outcomes.
  2. Blends the raw confidence toward the historical hit-rate using the
     same `calibrate_confidence` math the Classic engine uses (Wilson
     posterior + isotonic interpolation + team bias).
  3. Computes a Kelly stake fraction per market based on the EDGE
     between calibrated probability and raw model-implied price.
     Quarter Kelly is used (0.25 × full) so the user can flex the
     bankroll-fraction multiplier in the UI later.
  4. Stamps each market with `raw_confidence`, `calibration_pp`,
     `kelly_stake_pct`, and `risk_level`.

The pass is non-destructive — if calibration data is sparse for this
fixture, `calibrate_confidence` returns the raw value and nothing
changes.  Errors are logged and swallowed so a calibration bug never
takes down a prediction.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from calibration import (
    get_calibration_for_market_league,
    get_team_calibration,
    calibrate_confidence,
    calibration_key,
)

logger = logging.getLogger(__name__)

# Quarter-Kelly by default — full Kelly is famously volatile.  Capped
# at 5 % bankroll so a single 90 %-confident pick can never request
# more than 5 % stake.
KELLY_FRACTION = 0.25
KELLY_MAX_PCT = 5.0


def _risk_from_conf(c: float) -> str:
    if c >= 70:
        return "Low"
    if c >= 55:
        return "Medium"
    return "High"


def _kelly_stake_pct(raw_conf: float, calibrated_conf: float) -> float:
    """Fractional Kelly using the raw model price vs the calibrated
    probability as the 'true' edge.

    f* = (b * p - (1 - p)) / b
        where p = calibrated probability
              b = decimal-odds-minus-one inferred from raw confidence
                  (the model's own price before learning kicks in).

    When calibration SHRINKS confidence (overconfident model on a
    market that historically underdelivers) the edge turns negative
    and the stake clamps to 0.  When calibration BOOSTS confidence
    (model historically underrates this bucket), Kelly opens up.
    """
    p = max(0.01, min(0.99, calibrated_conf / 100.0))
    raw_p = max(0.05, min(0.95, raw_conf / 100.0))
    b = (1.0 / raw_p) - 1.0
    if b <= 0:
        return 0.0
    edge = (b * p - (1.0 - p)) / b
    if edge <= 0:
        return 0.0
    return round(min(KELLY_MAX_PCT, edge * 100.0 * KELLY_FRACTION), 2)


async def apply_quantum_calibration(
    db,
    markets: List[Dict[str, Any]],
    *,
    home_team_name: Optional[str],
    away_team_name: Optional[str],
    league_name: Optional[str],
    league_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Mutate `markets` in place, stamping each entry with the
    auto-learning + Kelly fields.  Returns a small summary dict for
    observability (logged at INFO when at least one market shifts)."""
    if not markets:
        return {"applied": 0, "shifted": 0}

    # Pre-fetch team calibration (one query covers both teams).
    try:
        team_table = await get_team_calibration(
            db, home_team_name, away_team_name, engine="quantum",
        )
    except Exception as e:
        logger.debug("[quantum-cal] team-table fetch failed: %s", e)
        team_table = {}

    # Cache per-market market-level tables so we don't re-query for
    # the same market_type within one prediction.
    cal_cache: Dict[str, Dict] = {}
    applied = 0
    shifted = 0
    total_kelly = 0.0
    for m in markets:
        mt_raw = m.get("market_type") or ""
        if not mt_raw:
            continue
        # Iter 209 — direction-aware BTTS calibration (Quantum).
        mt = calibration_key(mt_raw, m.get("prediction"))
        raw_c = float(m.get("confidence") or 0)
        if raw_c <= 0:
            continue
        if mt not in cal_cache:
            try:
                cal_cache[mt] = await get_calibration_for_market_league(
                    db, mt, league_name, engine="quantum", league_id=league_id,
                )
            except Exception as e:
                logger.debug("[quantum-cal] %s table fetch failed: %s", mt, e)
                cal_cache[mt] = {}
        try:
            new_c = calibrate_confidence(
                raw_c, cal_cache[mt],
                league_name=league_name, market_type=mt,
                team_table=team_table,
                home_team=home_team_name, away_team=away_team_name,
                league_id=league_id,
            )
            new_c = max(1.0, min(99.0, float(new_c)))
        except Exception as e:
            logger.debug("[quantum-cal] calibrate_confidence failed (%s): %s", mt, e)
            new_c = raw_c

        m["raw_confidence"] = round(raw_c, 1)
        delta = round(new_c - raw_c, 1)
        m["calibration_pp"] = delta if abs(delta) >= 0.1 else 0.0
        m["confidence"] = round(new_c, 1)
        m["risk_level"] = _risk_from_conf(new_c)

        # Kelly stake using calibrated probability.
        kelly = _kelly_stake_pct(raw_c, new_c)
        m["kelly_stake_pct"] = kelly
        total_kelly += kelly

        applied += 1
        if abs(delta) >= 1.0:
            shifted += 1

    summary = {
        "applied": applied,
        "shifted": shifted,
        "total_kelly_pct": round(total_kelly, 1),
    }
    if shifted:
        logger.info(
            "[quantum-cal] shifted=%d/%d total_kelly=%.1f%% league=%s",
            shifted, applied, total_kelly, league_name,
        )
    return summary
