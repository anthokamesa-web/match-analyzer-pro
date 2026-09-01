"""
Iter 63 — Top 20 Elite selector.

Implements the 16-rule specification for selecting up to 20 elite football
picks per day.  A pick must clear BOTH:
  1. Historical reliability — the specific (league × market × prediction)
     combination has strong, sample-backed accuracy in our
     `prediction_results` corpus.
  2. Current-match strength — today's market carries high confidence at
     acceptable risk.

Key ideas
─────────
- Historical accuracy is computed at the (league_id, market_type,
  prediction) level, never league-only or market-only.
- Statistical shrinkage pulls small samples toward a neutral prior so a
  2/2 record cannot masquerade as elite.
- Recency ratios (last 10, last 20) are computed independently and
  downgrade profiles that have decayed.
- 3-tier candidate build (ELITE → VERY STRONG → STRONG); Tier 3 fills
  only when Tier 1/2 run out.
- 1 pick per fixture by default (diversification), relaxed only when
  the pool is too thin.
- Willingly returns fewer than 20 picks when the corpus doesn't support
  more.

Public API
──────────
    await select_top20_elite(db, day_payload) -> Dict
        day_payload is the raw `/api/schedule/day` response.

The response includes each pick's tier, historical accuracy, sample
size, recent accuracy, and a human-readable rationale line.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Constants (defined explicitly so operators can tune without touching logic)
# ────────────────────────────────────────────────────────────────────────────
CONFIDENCE_MIN_DEFAULT = 82           # rule §1 minimum
CONFIDENCE_MIN_PREFERRED = 85         # rule §1 preferred
SHRINKAGE_PRIOR_RATE = 0.60           # neutral prior
SHRINKAGE_PRIOR_STRENGTH = 15         # pseudo-count k for shrinkage
RECENT_WINDOW_LARGE = 20
RECENT_WINDOW_SMALL = 10
MAX_PER_FIXTURE_TIGHT = 1             # diversification default
MAX_PER_FIXTURE_RELAXED = 2           # only when we run short

# In-memory cache for market profiles (recomputed every 30 min).
_PROFILE_CACHE: Dict[str, Any] = {"stamp": 0.0, "data": None}
_PROFILE_TTL_SECONDS = 30 * 60


# ────────────────────────────────────────────────────────────────────────────
# 1. Historical profile aggregation
# ────────────────────────────────────────────────────────────────────────────
def _norm_pred(pred: Any) -> str:
    """Normalise a prediction string for grouping."""
    if not pred:
        return ""
    return str(pred).strip().lower()


async def compute_market_profiles(db, ttl_seconds: int = _PROFILE_TTL_SECONDS) -> Dict[Tuple[int, str, str], Dict[str, Any]]:
    """Aggregate `prediction_results` into per (league, market, prediction) profiles.

    Returns a dict keyed by `(league_id, market_type, prediction_norm)`:
        {
            "wins": int, "n": int, "accuracy": float,
            "recent_20_wins": int, "recent_20_n": int, "recent_20_acc": float,
            "recent_10_wins": int, "recent_10_n": int, "recent_10_acc": float,
            "shrunk_acc": float,   # rule §10 shrinkage
        }
    """
    now = time.time()
    if _PROFILE_CACHE["data"] is not None and (now - _PROFILE_CACHE["stamp"]) < ttl_seconds:
        return _PROFILE_CACHE["data"]

    # We stream through prediction_results.results ordered by settled_at DESC so
    # the "recent N" windows fall out naturally without extra sorting.
    profiles: Dict[Tuple[int, str, str], Dict[str, Any]] = defaultdict(lambda: {
        "wins": 0, "n": 0,
        "recent_20_wins": 0, "recent_20_n": 0,
        "recent_10_wins": 0, "recent_10_n": 0,
        "_seen": 0,
    })

    cursor = db.prediction_results.find(
        {"results": {"$exists": True, "$ne": []}},
        {"results": 1, "league_id": 1, "settled_at": 1},
    ).sort("settled_at", -1)

    async for doc in cursor:
        league_id = doc.get("league_id")
        if league_id is None:
            continue
        for r in doc.get("results") or []:
            outcome = r.get("outcome")
            if outcome not in (True, False):
                continue  # skip pending/void
            mt = r.get("market_type")
            pred = _norm_pred(r.get("prediction"))
            if not mt or not pred:
                continue
            key = (int(league_id), str(mt), pred)
            p = profiles[key]
            p["n"] += 1
            if outcome:
                p["wins"] += 1
            # Recent windows — since we iterate DESC, the first RECENT_WINDOW
            # rows per profile are the most recent.
            if p["_seen"] < RECENT_WINDOW_LARGE:
                p["recent_20_n"] += 1
                if outcome:
                    p["recent_20_wins"] += 1
            if p["_seen"] < RECENT_WINDOW_SMALL:
                p["recent_10_n"] += 1
                if outcome:
                    p["recent_10_wins"] += 1
            p["_seen"] += 1

    # Finalise ratios + shrunk accuracy.
    for key, p in profiles.items():
        n = p["n"]
        p["accuracy"] = (p["wins"] / n) if n else 0.0
        p["recent_20_acc"] = (p["recent_20_wins"] / p["recent_20_n"]) if p["recent_20_n"] else None
        p["recent_10_acc"] = (p["recent_10_wins"] / p["recent_10_n"]) if p["recent_10_n"] else None
        # James-Stein-ish shrinkage toward the neutral prior.
        p["shrunk_acc"] = (
            (p["wins"] + SHRINKAGE_PRIOR_RATE * SHRINKAGE_PRIOR_STRENGTH)
            / (n + SHRINKAGE_PRIOR_STRENGTH)
        )
        p.pop("_seen", None)

    _PROFILE_CACHE["stamp"] = now
    _PROFILE_CACHE["data"] = dict(profiles)
    logger.info("[top20-elite] profiles built: %d league×market×pred combos over %d results",
                len(profiles), sum(p["n"] for p in profiles.values()))
    return _PROFILE_CACHE["data"]


# ────────────────────────────────────────────────────────────────────────────
# 2. Tier classification (rules §4, §13)
# ────────────────────────────────────────────────────────────────────────────
def _classify_tier(profile: Dict[str, Any], confidence: float, risk: str) -> Optional[str]:
    """Return 'ELITE' / 'VERY_STRONG' / 'STRONG' / None."""
    n = profile.get("n", 0)
    acc = profile.get("accuracy", 0.0)
    recent = profile.get("recent_20_acc") if profile.get("recent_20_n", 0) >= 10 else None
    # Rule §5 recency downgrade — if recent is dramatically worse, refuse ELITE.
    recency_ok_elite = recent is None or recent >= 0.85
    recency_ok_vs   = recent is None or recent >= 0.80
    recency_ok_str  = recent is None or recent >= 0.75

    if (
        acc >= 0.92 and n >= 20 and confidence >= 88
        and risk == "Low" and recency_ok_elite
    ):
        return "ELITE"
    if (
        acc >= 0.88 and n >= 20 and confidence >= 85
        and risk != "High" and recency_ok_vs
    ):
        return "VERY_STRONG"
    if (
        acc >= 0.85 and n >= 30 and confidence >= 85
        and risk == "Low" and recency_ok_str
    ):
        return "STRONG"

    # Rule §3 exceptional-recent path.
    if (
        n >= 10 and acc >= 0.90 and confidence >= 90 and risk == "Low"
        and (recent is None or recent >= 0.85)
    ):
        return "VERY_STRONG"

    return None


# ────────────────────────────────────────────────────────────────────────────
# 3. Quality score (rule §10)
# ────────────────────────────────────────────────────────────────────────────
def _quality_score(profile: Dict[str, Any], confidence: float, risk: str) -> float:
    """Composite 0–100 score.

    Weights per rule §10:
        35% historical (shrunk) accuracy
        20% sample reliability (log-scaled saturating at ~60)
        15% recent accuracy (falls back to shrunk when unavailable)
        20% current confidence
         5% risk level
         5% current-match consistency (approx = risk agreement w/ shrunk_acc)
    """
    shrunk = profile.get("shrunk_acc", 0.60)
    n = profile.get("n", 0)
    # Sample reliability: 0 at n=0, ~1.0 at n>=60. log-based curve.
    import math
    sample_score = min(1.0, math.log10(max(n, 1) + 1) / math.log10(61))
    recent = profile.get("recent_20_acc")
    if recent is None:
        recent = profile.get("recent_10_acc")
    if recent is None:
        recent = shrunk

    risk_score = {"Low": 1.0, "Medium": 0.5, "High": 0.0}.get(risk, 0.5)

    # "Current-match consistency": if the model's own confidence is well
    # above the shrunk historical, they don't agree — small penalty.
    conf01 = max(0.0, min(1.0, confidence / 100.0))
    consistency = 1.0 - min(0.5, abs(conf01 - shrunk))  # in [0.5, 1.0]

    score = (
        0.35 * shrunk +
        0.20 * sample_score +
        0.15 * recent +
        0.20 * conf01 +
        0.05 * risk_score +
        0.05 * consistency
    ) * 100.0
    return round(score, 2)


# ────────────────────────────────────────────────────────────────────────────
# 4. Contradiction check (rule §7)
# ────────────────────────────────────────────────────────────────────────────
def _detect_contradictions(profile: Dict[str, Any], market: Dict[str, Any]) -> List[str]:
    """Return a list of plain-language contradictions.  Any hit → downgrade."""
    issues: List[str] = []
    # 1. Recent form crumbling badly against a supposedly strong profile.
    acc = profile.get("accuracy", 0)
    r20 = profile.get("recent_20_acc")
    if acc >= 0.85 and r20 is not None and r20 < 0.65:
        issues.append(f"Recent 20-game accuracy has fallen to {r20:.0%} against historical {acc:.0%}")
    r10 = profile.get("recent_10_acc")
    if r10 is not None and r10 < 0.50:
        issues.append(f"Cold streak: last 10 same-profile results at {r10:.0%}")
    # 2. Suspiciously small sample masquerading as elite.
    n = profile.get("n", 0)
    if n < 10:
        issues.append(f"Insufficient sample (only {n} historical results)")
    # 3. Current risk contradicts historical stability.
    if market.get("risk_level") == "High":
        issues.append("Market carries High-risk flag from the engine")
    return issues


# ────────────────────────────────────────────────────────────────────────────
# 5. Flatten today's schedule payload (mirror of frontend flattenMarkets)
# ────────────────────────────────────────────────────────────────────────────
def _flatten_day(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for lg in (payload or {}).get("leagues") or []:
        if lg.get("betway_eligible") is False:
            continue  # rule §1
        for f in lg.get("fixtures") or []:
            if not f.get("has_prediction"):
                continue
            for m in f.get("markets") or []:
                out.append({
                    "match_id": f.get("match_id"),
                    "fixture_id": f.get("fixture_id"),
                    "league_id": lg.get("league_id"),
                    "league_name": lg.get("league_name"),
                    "league_country": lg.get("league_country"),
                    "home": (f.get("home_team") or {}).get("name"),
                    "away": (f.get("away_team") or {}).get("name"),
                    "kickoff_iso": f.get("kickoff_iso"),
                    "market_type": m.get("market_type"),
                    "prediction": m.get("prediction"),
                    "confidence": m.get("confidence"),
                    "risk_level": m.get("risk_level"),
                    "outcome": m.get("outcome"),
                    "rationale": m.get("rationale"),
                    "betway_eligible": True,
                })
    return out


# ────────────────────────────────────────────────────────────────────────────
# 6. Main selector
# ────────────────────────────────────────────────────────────────────────────
async def select_top20_elite(db, day_payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return up to 20 elite picks + diagnostics."""
    profiles = await compute_market_profiles(db)
    markets = _flatten_day(day_payload)

    # ── Rule §1: hard gates ───────────────────────────────────────────────
    def _basic_valid(m: Dict[str, Any]) -> bool:
        try:
            if not m.get("market_type") or not m.get("prediction"):
                return False
            if m.get("league_id") is None or m.get("match_id") is None:
                return False
            c = float(m.get("confidence") or 0)
            if c < CONFIDENCE_MIN_DEFAULT:
                return False
            if m.get("risk_level") == "High":
                return False
            return True
        except (TypeError, ValueError):
            return False

    candidates: List[Dict[str, Any]] = []
    for m in markets:
        if not _basic_valid(m):
            continue
        key = (int(m["league_id"]), str(m["market_type"]), _norm_pred(m["prediction"]))
        profile = profiles.get(key)
        if not profile or profile["n"] < 10:
            continue  # rule §3 hard floor
        tier = _classify_tier(profile, float(m["confidence"]), m.get("risk_level") or "")
        if tier is None:
            continue
        contradictions = _detect_contradictions(profile, m)
        # Any contradiction on an ELITE downgrades one tier; on VERY_STRONG excludes.
        if contradictions:
            if tier == "ELITE":
                tier = "VERY_STRONG"
            elif tier == "VERY_STRONG":
                # keep only if the contradiction is the risk-level flag and
                # historicals are still overwhelming.
                if len(contradictions) > 1 or profile["accuracy"] < 0.90:
                    continue

        q = _quality_score(profile, float(m["confidence"]), m.get("risk_level") or "")

        candidates.append({
            **m,
            "tier": tier,
            "historical_accuracy": round(profile["accuracy"] * 100, 1),
            "shrunk_accuracy": round(profile["shrunk_acc"] * 100, 1),
            "sample_size": profile["n"],
            "recent_20_accuracy": None if profile["recent_20_acc"] is None else round(profile["recent_20_acc"] * 100, 1),
            "recent_10_accuracy": None if profile["recent_10_acc"] is None else round(profile["recent_10_acc"] * 100, 1),
            "quality_score": q,
            "contradictions": contradictions,
        })

    # ── Rule §16: sort by quality score DESC ──────────────────────────────
    tier_rank = {"ELITE": 0, "VERY_STRONG": 1, "STRONG": 2}
    candidates.sort(key=lambda c: (tier_rank.get(c["tier"], 9), -c["quality_score"], -c["confidence"]))

    # ── Rule §12: diversification (1 pick per fixture, then relax) ───────
    def _pick(cap: int, source: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        seen: Dict[Any, int] = defaultdict(int)
        picked: List[Dict[str, Any]] = []
        for c in source:
            if len(picked) >= 20:
                break
            fid = c["match_id"]
            if seen[fid] >= cap:
                continue
            picked.append(c)
            seen[fid] += 1
        return picked

    # Fill by tier, tightest diversification first.
    by_tier = {"ELITE": [], "VERY_STRONG": [], "STRONG": []}
    for c in candidates:
        by_tier[c["tier"]].append(c)

    ordered_pool = by_tier["ELITE"] + by_tier["VERY_STRONG"] + by_tier["STRONG"]
    picked = _pick(MAX_PER_FIXTURE_TIGHT, ordered_pool)
    # If we didn't reach 20 with 1-per-fixture, relax to 2-per-fixture — but
    # still from the same tier-ordered pool.
    if len(picked) < 20:
        picked = _pick(MAX_PER_FIXTURE_RELAXED, ordered_pool)

    # ── Rule §15: NEVER pad.  Cap at 20; return fewer if not enough. ─────
    picked = picked[:20]

    # ── Human-readable rationale line per pick ────────────────────────────
    for c in picked:
        recent = c["recent_20_accuracy"] if c["recent_20_accuracy"] is not None else c["recent_10_accuracy"]
        parts = [
            f"{c['tier'].replace('_', ' ').title()} tier",
            f"{c['historical_accuracy']:.0f}% historical ({c['sample_size']} sample)",
        ]
        if recent is not None:
            parts.append(f"recent {recent:.0f}%")
        parts.append(f"current confidence {c['confidence']:.0f}%")
        c["elite_rationale"] = " · ".join(parts)

    return {
        "count": len(picked),
        "cap": 20,
        "criteria_version": "iter63-v1",
        "profile_count": len(profiles),
        "candidates_considered": len(candidates),
        "tier_counts": {k: sum(1 for c in picked if c["tier"] == k) for k in ("ELITE", "VERY_STRONG", "STRONG")},
        "picks": picked,
    }
