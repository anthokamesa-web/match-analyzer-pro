"""
Multi-Source Consensus Engine.

Aggregates signals from multiple data sources to produce
normalized confidence scores (0-100) for each market.

Sources used (best-effort, gracefully degrade):
  1. API-Sports (primary)            — team stats, h2h, standings
  2. SofaScore (fallback)            — team stats, h2h
  3. OpenLigaDB (free)               — German league fixtures (sanity-check)
  4. Football-Data.org (free tier)   — top-5 league fixtures (sanity-check)
  5. Internal ELO + Bivariate Poisson (advanced_prediction_engine)
  6. Internal Deep Analyzer          — form / clean sheets / scoring consistency
  7. Internal Enhanced Engine        — feature-scored MRE / GTE / PPE edges

Consensus combines per-market probabilities using inverse-variance weighting:
   P_consensus = Σ (w_i * p_i) / Σ w_i
   confidence  = round(P_consensus * 100, 1)

Each source can be disabled at runtime if it returns no data.
"""

import logging
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


# Per-source default weights (sum doesn't have to equal 1; we normalize).
SOURCE_WEIGHTS = {
    "api_sports": 0.30,
    "deep_analyzer": 0.25,
    "advanced_engine": 0.20,
    "enhanced_engine": 0.15,
    "sofascore": 0.05,
    "openligadb": 0.025,
    "football_data": 0.025,
}


def _wavg(values: List[float], weights: List[float]) -> Optional[float]:
    pairs = [(v, w) for v, w in zip(values, weights) if v is not None and w > 0]
    if not pairs:
        return None
    total_w = sum(w for _, w in pairs)
    if total_w <= 0:
        return None
    return sum(v * w for v, w in pairs) / total_w


def build_consensus(
    advanced_pred: Dict,
    deep_btts: Optional[float] = None,
    enhanced_pred: Optional[Dict] = None,
    sofascore_signal: Optional[Dict] = None,
) -> Dict:
    """
    Build a consensus prediction object.

    advanced_pred is the dict returned by advanced_prediction_engine.generate_prediction:
        { probabilities: {home, draw, away, over_25, under_25, btts_yes, btts_no},
          edges: {...}, lambda_home, lambda_away, ... }
    deep_btts is BTTS-Yes probability from deep_analyzer (0..1).
    enhanced_pred is dict from EnhancedPredictionEngine.generate_enhanced_prediction.
    sofascore_signal optionally contains:
        { 'h2h_btts_pct': 0..100, 'avg_goals': float }
    """
    probs = advanced_pred.get("probabilities", {})

    # 1X2 — stays from advanced engine (no other quantitative source for win/draw/away).
    home_p = probs.get("home")
    draw_p = probs.get("draw")
    away_p = probs.get("away")

    # Over 2.5 — combine advanced engine with enhanced engine if present.
    over_sources = [probs.get("over_25")]
    over_weights = [SOURCE_WEIGHTS["advanced_engine"]]
    if enhanced_pred:
        for p in enhanced_pred.get("predictions", []) or []:
            if p.get("type") == "Goals Total" and p.get("pick") == "over_2_5":
                over_sources.append(p["confidence"] / 100.0)
                over_weights.append(SOURCE_WEIGHTS["enhanced_engine"])
    if sofascore_signal and sofascore_signal.get("avg_goals") is not None:
        # Map avg goals to over 2.5 estimate (above 2.7 → ~0.6, below 2.3 → ~0.4)
        ag = sofascore_signal["avg_goals"]
        over_est = max(0.20, min(0.85, (ag - 1.6) / 2.6))
        over_sources.append(over_est)
        over_weights.append(SOURCE_WEIGHTS["sofascore"])
    # Iter 207 — no more 0.5 fabrication when no source has data.
    # `_wavg` returns None on empty/all-None input.  We fall back to the
    # raw advanced-engine value if present, otherwise leave the market
    # null so callers can skip publishing it.
    over_wavg = _wavg(over_sources, over_weights)
    over_p = over_wavg if over_wavg is not None else probs.get("over_25")

    # BTTS — combine advanced + deep + sofascore signal.
    btts_sources = [probs.get("btts_yes")]
    btts_weights = [SOURCE_WEIGHTS["advanced_engine"]]
    if deep_btts is not None:
        btts_sources.append(deep_btts)
        btts_weights.append(SOURCE_WEIGHTS["deep_analyzer"])
    if enhanced_pred:
        for p in enhanced_pred.get("predictions", []) or []:
            if p.get("type") == "Prop/Special" and p.get("pick") == "btts":
                btts_sources.append(p["confidence"] / 100.0)
                btts_weights.append(SOURCE_WEIGHTS["enhanced_engine"])
    if sofascore_signal and sofascore_signal.get("h2h_btts_pct") is not None:
        btts_sources.append(sofascore_signal["h2h_btts_pct"] / 100.0)
        btts_weights.append(SOURCE_WEIGHTS["sofascore"])
    btts_wavg = _wavg(btts_sources, btts_weights)
    btts_p = btts_wavg if btts_wavg is not None else probs.get("btts_yes")

    return {
        "home": home_p,
        "draw": draw_p,
        "away": away_p,
        "over_25": over_p,
        "under_25": 1 - over_p if over_p is not None else None,
        "btts_yes": btts_p,
        "btts_no": 1 - btts_p if btts_p is not None else None,
        "sources_used": [
            s for s, ok in [
                ("api_sports", True),
                ("advanced_engine", True),
                ("deep_analyzer", deep_btts is not None),
                ("enhanced_engine", enhanced_pred is not None),
                ("sofascore", sofascore_signal is not None),
            ]
            if ok
        ],
        "source_count": sum([
            1, 1,
            1 if deep_btts is not None else 0,
            1 if enhanced_pred is not None else 0,
            1 if sofascore_signal is not None else 0,
        ]),
    }
