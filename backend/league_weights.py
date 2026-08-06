"""
Iter 249 · Phase B — Per-league adaptive weights for the ensemble engine.

The Ensemble Engine (ensemble_engine.py) combines outputs from four
sub-models — rule-based, Poisson-xG, ELO, market-anchored — using a
weighted average.  This module owns those weights.

Design principles
-----------------
1. **Per (league_id, market) granularity** — Premier League home-away
   dynamics don't match, say, MLS.  Each market gets its own weight
   vector too (BTTS is xG-dominated; 1X2 is form + market dominated).

2. **Bayesian slow update** — after each settled fixture we compute each
   sub-model's Brier score for that market.  We then reduce the weight
   of the worst performer by a small multiplicative factor and boost
   the best.  Smoothing coefficient α = 0.05 (20-match half-life) so a
   single lucky bounce doesn't rewrite the weights.

3. **Global fallback** — new (league, market) pairs inherit the global
   average weights until they've accumulated 30+ observations, at
   which point they diverge.

Mongo collection: `league_weights`
    {
      "_id": ObjectId,
      "league_id": int,
      "market":   str,        # "1X2" | "BTTS" | "OU_2_5" | ...
      "weights":  { "rule": .., "poisson": .., "elo": .., "market": .. },
      "n":        int,        # # of observations behind this vector
      "brier_ema": float,     # EMA of the ensemble Brier score
      "last_update": datetime,
    }
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Dict, Optional

logger = logging.getLogger("league_weights")

# Default (bootstrap) weights per market.  These are informed priors
# from the Iter 248 audit — market anchoring gets the most weight, then
# Poisson (grounded in xG), then rule-based form, then Elo (which is
# useful but very slow-moving on a season timescale).
DEFAULT_WEIGHTS = {
    "1X2":     {"rule": 0.20, "poisson": 0.20, "elo": 0.15, "market": 0.45},
    "DNB":     {"rule": 0.20, "poisson": 0.20, "elo": 0.15, "market": 0.45},
    "DC":      {"rule": 0.25, "poisson": 0.15, "elo": 0.15, "market": 0.45},
    "BTTS":    {"rule": 0.15, "poisson": 0.55, "elo": 0.05, "market": 0.25},
    "OU_2_5":  {"rule": 0.10, "poisson": 0.60, "elo": 0.05, "market": 0.25},
    "OU_1_5":  {"rule": 0.10, "poisson": 0.60, "elo": 0.05, "market": 0.25},
    "OU_3_5":  {"rule": 0.10, "poisson": 0.60, "elo": 0.05, "market": 0.25},
    "HT_RES":  {"rule": 0.20, "poisson": 0.30, "elo": 0.15, "market": 0.35},
}

SMOOTHING_ALPHA = 0.05           # 20-match half-life
MIN_WEIGHT = 0.05                # a single sub-model can never fall below 5% influence
BRIER_EMA_ALPHA = 0.10           # ~10-match half-life for the health metric


def _normalise(weights: Dict[str, float]) -> Dict[str, float]:
    total = sum(weights.values())
    if total <= 0:
        return DEFAULT_WEIGHTS["1X2"].copy()
    return {k: v / total for k, v in weights.items()}


def _brier(prob: float, outcome: int) -> float:
    """Binary Brier score — (prob - outcome)^2."""
    return (float(prob) - float(outcome)) ** 2


class LeagueWeights:
    """
    Async CRUD wrapper.  Instantiated once with the Motor `db` handle.
    """

    def __init__(self, db):
        self.db = db
        self.col = db["league_weights"]

    async def get(self, league_id: Optional[int], market: str) -> Dict[str, float]:
        """
        Return the per-league-per-market weight vector, falling back to
        `DEFAULT_WEIGHTS[market]` for cold-start pairs.
        """
        default = DEFAULT_WEIGHTS.get(market) or DEFAULT_WEIGHTS["1X2"]
        if league_id is None:
            return default.copy()
        doc = await self.col.find_one({"league_id": int(league_id), "market": market})
        if not doc or int(doc.get("n", 0)) < 30:
            return default.copy()
        w = doc.get("weights") or default
        return _normalise({**default, **w})

    async def observe(
        self,
        *,
        league_id: int,
        market: str,
        submodel_probs: Dict[str, float],
        ensemble_prob: float,
        outcome: int,
    ) -> None:
        """
        Called after a fixture settles with the sub-model probabilities
        and the actual outcome (1/0).  Applies a soft Bayesian update:
        the sub-model with the LOWEST Brier score gets a boost; the
        highest Brier gets a haircut.

        α = 0.05 → each observation shifts a weight by at most
        (best-worst)*α ≈ 0.05 · 0.6 ≈ 0.03 raw before renormalisation.
        """
        default = DEFAULT_WEIGHTS.get(market) or DEFAULT_WEIGHTS["1X2"]
        cur = await self.col.find_one({"league_id": int(league_id), "market": market})
        weights = dict(cur["weights"]) if cur and cur.get("weights") else default.copy()
        n = int(cur.get("n", 0)) if cur else 0
        brier_ema = float(cur.get("brier_ema", 0.25)) if cur else 0.25

        # Brier for each sub-model and for the ensemble as a whole
        b_sub = {k: _brier(p, outcome) for k, p in submodel_probs.items()}
        b_ens = _brier(ensemble_prob, outcome)

        if b_sub:
            best_key = min(b_sub, key=lambda k: b_sub[k])
            worst_key = max(b_sub, key=lambda k: b_sub[k])
            # Shift a small fraction of the worst's mass to the best,
            # bounded by MIN_WEIGHT.
            shift = SMOOTHING_ALPHA * (b_sub[worst_key] - b_sub[best_key])
            takeable = max(0.0, weights.get(worst_key, 0.0) - MIN_WEIGHT)
            shift = min(shift, takeable)
            weights[worst_key] = weights.get(worst_key, 0.0) - shift
            weights[best_key] = weights.get(best_key, 0.0) + shift

        weights = _normalise(weights)
        brier_ema = (1 - BRIER_EMA_ALPHA) * brier_ema + BRIER_EMA_ALPHA * b_ens

        await self.col.update_one(
            {"league_id": int(league_id), "market": market},
            {
                "$set": {
                    "weights": weights,
                    "brier_ema": brier_ema,
                    "last_update": datetime.now(timezone.utc),
                },
                "$inc": {"n": 1},
            },
            upsert=True,
        )
        logger.debug(
            "[weights] league=%s market=%s outcome=%s brier_ens=%.3f "
            "best=%s worst=%s → %s",
            league_id, market, outcome, b_ens, best_key, worst_key, weights,
        )

    async def snapshot_all(self, limit: int = 100) -> Dict:
        cursor = self.col.find({}).limit(limit)
        out = []
        async for doc in cursor:
            out.append({
                "league_id": doc.get("league_id"),
                "market": doc.get("market"),
                "n": doc.get("n"),
                "brier_ema": round(float(doc.get("brier_ema", 0.25)), 4),
                "weights": {
                    k: round(v, 3) for k, v in (doc.get("weights") or {}).items()
                },
                "last_update": doc.get("last_update"),
            })
        return {"count": len(out), "rows": out, "defaults": DEFAULT_WEIGHTS}
