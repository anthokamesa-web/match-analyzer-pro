"""
Iter 270 — Pitfall Engine.  Closes the Miss-Analyzer feedback loop.

The Miss Analyzer writes per-(league, market) pitfall notes into
`db.league_pitfalls` when misses cluster around a specific failure
mode.  The predictor was writing them but never READING them, so the
engine kept repeating the same mistake.

This module bridges that gap:

    1. `load_pitfalls(db)` snapshots the current pitfalls into a
       process-level cache (60 s TTL).  Cheap and safe: pitfalls are
       small (<1 KB per league).
    2. `apply_pitfall_adjustments(prediction, league_id)` mutates the
       prediction result — nudging 1X2 probs, applying direction floors
       or reweighting sub-models — before it leaves the predictor.
    3. `apply_pitfall_weight_override(base_weights, league_id, market)`
       is called INSIDE the ensemble step so form/H2H boosts land
       BEFORE the ensemble collapse, not just after.
    4. `push_weight_nudge(db, league_id, market, delta)` writes a
       capped weight delta directly into `league_weights` so the same
       league also learns via the standard adaptive path.

Rules — every mutation is bounded:
    * 1X2 direction floor:      max +6 pp (cap ADJ_CAP_1X2)
    * Sub-model boost per pass: max +8 pp (cap ADJ_CAP_SUB)
    * League-weights nudge:     max +5 pp (cap LEAGUE_WT_CAP)
    * Never lets any weight go below MIN_WEIGHT.

Everything is best-effort.  If Mongo is unreachable or pitfalls are
missing, `predict_all_markets` behaves exactly like before.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

COLLECTION_PITFALLS = "league_pitfalls"
COLLECTION_WEIGHTS = "league_weights"

CACHE_TTL_SECONDS = 60
_cache: Dict[str, Any] = {"loaded_at": 0.0, "by_key": {}}

# Adjustment caps (probability points, not percentages).
ADJ_CAP_1X2 = 0.06        # +6 pp on any 1X2 outcome
ADJ_CAP_SUB = 0.08        # +8 pp shift between sub-models
LEAGUE_WT_CAP = 0.05      # +5 pp per pitfall nudge
MIN_WEIGHT = 0.05


# ─────────────────────────────────────────────────────────────────────
# Pitfall snapshot loader
# ─────────────────────────────────────────────────────────────────────
async def load_pitfalls(db, *, force: bool = False) -> Dict[Tuple[int, str], List[Dict[str, Any]]]:
    """Snapshot every pitfall keyed by (league_id, market_type).

    Cached in-process with a 60 s TTL so hot prediction paths don't
    hammer Mongo.  Callers should NOT mutate the returned dict.
    """
    now = time.time()
    if not force and (now - _cache["loaded_at"]) < CACHE_TTL_SECONDS and _cache["by_key"]:
        return _cache["by_key"]
    by_key: Dict[Tuple[int, str], List[Dict[str, Any]]] = {}
    try:
        cursor = db[COLLECTION_PITFALLS].find({}, {"_id": 0})
        async for row in cursor:
            lg = row.get("league_id")
            mkt = row.get("market_type") or "1X2"
            if lg is None:
                continue
            key = (int(lg), str(mkt))
            by_key.setdefault(key, []).append(row)
    except Exception as e:
        logger.warning("[pitfall] load failed: %s", e)
        return _cache["by_key"] or {}
    _cache["by_key"] = by_key
    _cache["loaded_at"] = now
    return by_key


def invalidate_pitfall_cache() -> None:
    _cache["loaded_at"] = 0.0
    _cache["by_key"] = {}


# ─────────────────────────────────────────────────────────────────────
# Pitfall → sub-model weight override (called BEFORE ensemble)
# ─────────────────────────────────────────────────────────────────────
def apply_pitfall_weight_override(
    base_weights: Dict[str, float],
    pitfalls: List[Dict[str, Any]],
) -> Dict[str, float]:
    """Rebalance the sub-model weight vector based on active pitfalls
    for this league/market pair.

    * `boost_form_h2h_weight` → shift up to +8 pp from `market` +
      `monte_carlo` toward `rule` + `elo`.  These pitfalls are logged
      when the analyzer sees repeated form/H2H conflict misses.
    * `boost_referee_layer` → shift +4 pp from `monte_carlo` toward
      `rule` (referee bias flows through form signals in the current
      engine — a stronger dedicated hook is added in Phase B).
    """
    if not pitfalls:
        return base_weights
    w = dict(base_weights)
    action_counts: Dict[str, int] = {}
    for p in pitfalls:
        a = p.get("action") or ""
        action_counts[a] = action_counts.get(a, 0) + 1

    def _shift(src: str, dst: str, amount: float) -> None:
        take = max(0.0, min(amount, (w.get(src, 0.0) - MIN_WEIGHT)))
        if take <= 0:
            return
        w[src] = w.get(src, 0.0) - take
        w[dst] = w.get(dst, 0.0) + take

    if action_counts.get("boost_form_h2h_weight"):
        _shift("market", "rule", ADJ_CAP_SUB / 2)
        _shift("monte_carlo", "rule", ADJ_CAP_SUB / 2)
        _shift("market", "elo", ADJ_CAP_SUB / 4)
    if action_counts.get("boost_referee_layer"):
        _shift("monte_carlo", "rule", 0.04)

    # Re-normalise defensively.
    total = sum(w.values()) or 1.0
    return {k: v / total for k, v in w.items()}


# ─────────────────────────────────────────────────────────────────────
# Pitfall → post-ensemble probability adjustment
# ─────────────────────────────────────────────────────────────────────
def apply_pitfall_probability_floor(
    p_1x2: Tuple[float, float, float],
    pitfalls: List[Dict[str, Any]],
    *,
    form_home_ppg: Optional[float] = None,
    form_away_ppg: Optional[float] = None,
) -> Tuple[Tuple[float, float, float], List[str]]:
    """Direction-aware floor for the final 1X2 probs.

    If the analyzer flagged repeated form/H2H conflict misses for this
    league and the fixture's team-form gap contradicts the current
    pick direction, we redistribute up to +6 pp toward the form-
    favoured outcome.  Returns the adjusted (h,d,a) triple plus a list
    of applied notes for the audit trail.
    """
    if not pitfalls:
        return p_1x2, []
    if form_home_ppg is None or form_away_ppg is None:
        return p_1x2, []
    predictable = any(
        (p.get("cause") or "") in {"predictable_missed", "form_conflict", "h2h_conflict"}
        or (p.get("action") or "") == "boost_form_h2h_weight"
        for p in pitfalls
    )
    if not predictable:
        return p_1x2, []
    gap = form_home_ppg - form_away_ppg
    if abs(gap) < 0.6:
        return p_1x2, []

    h, d, a = p_1x2
    applied: List[str] = []
    if gap >= 0.6 and h < max(d, a):
        # Home is form-favoured but the model isn't leaning home.
        # Shift up to +6 pp from the leading outcome to Home.
        leader = "d" if d >= a else "a"
        take = min(ADJ_CAP_1X2, max(0.0, (d if leader == "d" else a) - MIN_WEIGHT))
        if leader == "d":
            d -= take
        else:
            a -= take
        h += take
        applied.append(f"floor_home_form_gap:{round(gap,2)}_+{round(take*100,1)}pp")
    elif gap <= -0.6 and a < max(d, h):
        leader = "d" if d >= h else "h"
        take = min(ADJ_CAP_1X2, max(0.0, (d if leader == "d" else h) - MIN_WEIGHT))
        if leader == "d":
            d -= take
        else:
            h -= take
        a += take
        applied.append(f"floor_away_form_gap:{round(gap,2)}_+{round(take*100,1)}pp")

    # Renormalise.
    total = h + d + a
    if total > 0:
        h, d, a = h / total, d / total, a / total
    return (h, d, a), applied


# ─────────────────────────────────────────────────────────────────────
# Direct weight nudge into league_weights (called from the analyzer)
# ─────────────────────────────────────────────────────────────────────
async def push_weight_nudge(
    db,
    *,
    league_id: int,
    market: str,
    boost: Dict[str, float],
) -> Dict[str, Any]:
    """Push a bounded weight delta into `league_weights`.

    `boost` is `{sub_model_key: delta_pp}` where positive delta boosts
    the sub-model.  Deltas are clipped to `LEAGUE_WT_CAP` per call.
    """
    if not league_id or not market or not boost:
        return {"skipped": True}
    from datetime import datetime, timezone
    doc = await db[COLLECTION_WEIGHTS].find_one({"league_id": int(league_id), "market": market})
    if not doc:
        return {"skipped": True, "reason": "no_prior_weights"}
    w = dict(doc.get("weights") or {})
    if not w:
        return {"skipped": True, "reason": "empty_weights"}
    # Clip deltas.
    clipped = {k: max(-LEAGUE_WT_CAP, min(LEAGUE_WT_CAP, v)) for k, v in boost.items()}
    for k, delta in clipped.items():
        w[k] = max(MIN_WEIGHT, w.get(k, MIN_WEIGHT) + delta)
    total = sum(w.values()) or 1.0
    w = {k: v / total for k, v in w.items()}
    await db[COLLECTION_WEIGHTS].update_one(
        {"league_id": int(league_id), "market": market},
        {"$set": {
            "weights": w,
            "last_pitfall_nudge_at": datetime.now(timezone.utc),
            "last_pitfall_nudge_delta": clipped,
        }},
    )
    return {"applied": True, "clipped_delta": clipped, "new_weights": w}
