"""
Iter 64 — Top 20 Elite selector (dynamic-scoring rewrite).

Contract change vs Iter 63:
    Iter 63 returned "up to 20" picks — hard gates often cut the list to
    1–3.  Iter 64 ALWAYS returns EXACTLY 20 picks when there are 20+
    Betway-eligible markets available today.

How it does it:
    1. Compute historical profiles at (league × market × prediction) plus
       per-market baselines so we can compare a 92% Home Win pick vs a 92%
       BTTS pick fairly (BTTS has a higher baseline, so its 92% is
       *relatively* less impressive).
    2. Compute a **relative strength score** per profile (0-1) that blends
       shrunk accuracy, sample reliability, recency, and consistency.
    3. Compute a **current-match support score** per today's market (0-1)
       from confidence + risk_level.
    4. Compute a **composite score** per §15 weights:
           30% historical strength    (of league × market × prediction)
           15% sample reliability
           15% recent historical performance
           20% current confidence
           10% current-match statistical support
            5% risk
            5% market consistency  (low volatility)
       Apply penalties for red flags (recent slump, thin sample, etc.).
    5. Build a wide candidate pool (target 100+), then progressively
       expand thresholds until we have ≥20 valid candidates.  Never use
       High risk to reach 20.
    6. Rank by composite score DESC, diversify 1 pick/fixture (relax to
       2 if pool is short), select EXACTLY 20.
    7. Assign display tier A/B/C/D from the composite score.

Public API (unchanged from Iter 63):
    await select_top20_elite(db, day_payload) -> Dict
"""

from __future__ import annotations

import logging
import math
import statistics
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from hidden_picks import is_hidden, refresh as refresh_hidden

logger = logging.getLogger(__name__)


# ────────────────────────────────────────────────────────────────────────────
# Constants
# ────────────────────────────────────────────────────────────────────────────
TARGET_PICKS = 20
TARGET_POOL_MIN = 100

# Preferred / soft floors — the selector expands these when it can't hit 20.
CONFIDENCE_SOFT_FLOOR = 80
CONFIDENCE_HARD_FLOOR = 70          # never lower than this
MIN_SAMPLE_PREFERRED = 20
MIN_SAMPLE_ACCEPTABLE = 10
MIN_SAMPLE_LAST_RESORT = 5          # only if we can't fill 20 otherwise

# Iter 66 — Hard floors introduced after the Sep-1 post-mortem showed
# that National League HT O/U 0.5 Over (69% n=13) leaked into the pool.
# These are never relaxed, even in D-fallback stages.
MIN_HISTORICAL_ACC_HARD_FLOOR = 0.75      # profile.accuracy floor
MIN_SHRUNK_ACC_HARD_FLOOR    = 0.72       # shrunk (Bayesian) floor
MIN_RECENT_10_HARD_FLOOR     = 0.70       # recent last-10 floor when known

# Iter 72 — HT market hardening, based on the Aug-31 → Sep-2 miss
# post-mortem.  ALL three Top-20-Elite misses in the window were
# halftime markets (HT O/U 0.5 Over and HT BTTS No) in exotic
# leagues (MLS Next Pro, Uganda PL, Women's Euro).  HT markets sample
# only 45 min of play, so variance is ~2x higher than full-match;
# they need larger samples and stronger recent form to be trustworthy.
HT_MARKETS = {"HT O/U 0.5", "HT O/U 1.5", "HT BTTS", "HT Result"}
HT_MIN_SAMPLE_HARD_FLOOR         = 25     # never allow HT n < 25
HT_MIN_HISTORICAL_ACC_FLOOR      = 0.82   # HT profile.accuracy floor
HT_MIN_SHRUNK_ACC_FLOOR          = 0.80   # HT shrunk floor
HT_MIN_RECENT_20_FLOOR           = 0.80   # HT recent-20 floor when known
HT_MIN_RECENT_10_FLOOR           = 0.80   # HT recent-10 floor when known and no r20
HT_MAX_SHARE_OF_TARGET           = 0.30   # max 30% of picks may be HT

# Markets where a single event can kill the whole pick (a 0-0 halftime
# nukes HT O/U 0.5 Over even in a 4-goal game).  These require +5pp
# edge over the market baseline to enter.
ASYMMETRIC_DOWNSIDE_MARKETS: Dict[str, str] = {
    "HT O/U 0.5": "Over 0.5",
    "HT O/U 1.5": "Over 1.5",
    "Over/Under 2.5": "Over 2.5",
    "Both Teams to Score (BTTS)": "Yes",
}

SHRINKAGE_PRIOR_RATE = 0.60
SHRINKAGE_PRIOR_STRENGTH = 15
RECENT_WINDOW_LARGE = 20
RECENT_WINDOW_SMALL = 10

MAX_PER_FIXTURE_TIGHT = 1
MAX_PER_FIXTURE_RELAXED = 2

# Composite weights (§15).
W_HIST_STRENGTH      = 0.30
W_SAMPLE_RELIABILITY = 0.15
W_RECENT             = 0.15
W_CONFIDENCE         = 0.20
W_MATCH_SUPPORT      = 0.10
W_RISK               = 0.05
W_CONSISTENCY        = 0.05

# Tier bands for display (§19).
TIER_A_MIN = 78
TIER_B_MIN = 70
TIER_C_MIN = 62
# below TIER_C_MIN → Tier D

# In-memory cache for market profiles.
_PROFILE_CACHE: Dict[str, Any] = {"stamp": 0.0, "data": None, "baselines": None}
_PROFILE_TTL_SECONDS = 30 * 60


def flush_profile_cache() -> None:
    """Admin hook — forces the next `compute_market_profiles` call to
    re-aggregate from scratch.  Used after a historical backfill so users
    don't wait up to 30 min for the TTL to expire.
    """
    _PROFILE_CACHE["data"] = None
    _PROFILE_CACHE["stamp"] = 0.0
    _PROFILE_CACHE["baselines"] = None
    _PROFILE_CACHE["corpus_total"] = 0


# ────────────────────────────────────────────────────────────────────────────
# 1. Historical profile aggregation
# ────────────────────────────────────────────────────────────────────────────
# Iter 71 — Profiles are persisted to Mongo (`elite_market_profiles_cache`)
# so every pod shares one canonical aggregated copy.  Historical data is
# append-only (past-season outcomes never change), so we only recompute
# when the raw corpus grows past a threshold (e.g. after live grading
# adds fixtures, or after a backfill run explicitly invalidates).  The
# in-process cache above sticks around only to save a Mongo round-trip
# on hot paths — it's refreshed against the Mongo doc every
# `_MEM_REFRESH_SECONDS`.
_CACHE_DOC_ID = "elite_market_profiles::v1"
_MEM_REFRESH_SECONDS = 5 * 60          # 5-min in-proc mirror of the Mongo doc
_STALE_ROW_DELTA = 250                 # rebuild if raw corpus grew > 250 new rows


def _norm_pred(pred: Any, market_type: Any = None) -> str:
    """Canonical, lowercased prediction string.

    Iter 73 — Predictions arrive in two forms depending on the source:
      * Historical backfill emits short form ("Home or Draw", "Home",
        "Away") — because those are what most bookmakers display.
      * Live prediction engine emits long form ("Home Win or Draw",
        "Home Win", "Away Win") — to be unambiguous in rationales.

    Before Iter 73 the profile aggregator keyed on the raw string so
    the 414k historical "Home or Draw" outcomes lived in a separate
    bucket from the 9k live "Home Win or Draw" picks — Elite ended up
    scoring live picks on a shallow 9k corpus while ignoring the deep
    historical evidence.  This function collapses both aliases to one
    canonical form per market so the profile bundle sees a single
    coherent history.

    Passing `market_type` is REQUIRED at every call site touched by
    Iter 73.  The optional signature stays only so `_norm_pred(pred)`
    calls in unit tests keep working (they exercise other invariants
    and don't need canonicalisation).
    """
    if not pred:
        return ""
    raw = str(pred).strip().lower()
    if not market_type:
        return raw
    mt = str(market_type)

    # Double Chance — collapse "Home Win or Draw" → "Home or Draw" etc.
    if "Double Chance" in mt:
        aliases = {
            "home win or draw": "home or draw",
            "draw or home win":  "home or draw",
            "home or draw":      "home or draw",
            "away win or draw":  "draw or away",
            "draw or away win":  "draw or away",
            "draw or away":      "draw or away",
            "home win or away win": "home or away",
            "home or away":      "home or away",
            "1x":                "home or draw",
            "x2":                "draw or away",
            "12":                "home or away",
        }
        return aliases.get(raw, raw)

    # 1X2 / HT Result — collapse "Home"/"1" → "home win" etc.
    if "1X2" in mt or "HT Result" in mt or "1X2 Match Result" in mt:
        aliases = {
            "home":     "home win",
            "home win": "home win",
            "1":        "home win",
            "away":     "away win",
            "away win": "away win",
            "2":        "away win",
            "draw":     "draw",
            "x":        "draw",
        }
        return aliases.get(raw, raw)

    # DNB (Draw No Bet) — same aliases as 1X2 (draw is void anyway).
    if "DNB" in mt or "Draw No Bet" in mt:
        aliases = {
            "home":     "home",
            "home win": "home",
            "away":     "away",
            "away win": "away",
        }
        return aliases.get(raw, raw)

    return raw


async def _load_persisted_profiles(db) -> Optional[Dict[str, Any]]:
    """Return the last-built profile bundle from Mongo, or None."""
    try:
        doc = await db.elite_market_profiles_cache.find_one({"_id": _CACHE_DOC_ID})
        if not doc:
            return None
        return doc
    except Exception as e:  # noqa: BLE001
        logger.warning("[top20-elite] failed to read persisted profiles: %s", e)
        return None


async def _persist_profiles(db, profiles: Dict[Any, Any], baselines: Dict[str, float],
                             corpus_total: int) -> None:
    """Write the aggregated profiles to Mongo so all pods can share them."""
    try:
        # Mongo can't use tuple keys — serialise to `lg||market||pred`.
        serialised = {"::".join(str(x) for x in k): v for k, v in profiles.items()}
        await db.elite_market_profiles_cache.update_one(
            {"_id": _CACHE_DOC_ID},
            {"$set": {
                "built_at": datetime.now(timezone.utc).isoformat() if False else time.time(),
                "corpus_total": corpus_total,
                "profile_count": len(profiles),
                "profiles": serialised,
                "baselines": baselines,
            }},
            upsert=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[top20-elite] failed to persist profiles: %s", e)


def _deserialise_profiles(serialised: Dict[str, Any]) -> Dict[Tuple[int, str, str], Dict[str, Any]]:
    out: Dict[Tuple[int, str, str], Dict[str, Any]] = {}
    for k, v in (serialised or {}).items():
        parts = k.split("::")
        if len(parts) < 3:
            continue
        try:
            key = (int(parts[0]), parts[1], "::".join(parts[2:]))
        except ValueError:
            continue
        out[key] = v
    return out


async def invalidate_persisted_profiles(db) -> None:
    """Drop the Mongo-persisted profile bundle AND the in-proc cache.

    Called after a historical backfill run so the next request rebuilds
    from the enlarged corpus.  Live-grading settler can call this too
    when new fixtures settle, though we generally let corpus-growth
    detection handle that automatically.
    """
    try:
        await db.elite_market_profiles_cache.delete_one({"_id": _CACHE_DOC_ID})
    except Exception as e:  # noqa: BLE001
        logger.warning("[top20-elite] invalidate failed: %s", e)
    flush_profile_cache()


async def compute_market_profiles(db, ttl_seconds: int = _MEM_REFRESH_SECONDS) -> Dict[Tuple[int, str, str], Dict[str, Any]]:
    """Return the (league × market × prediction) profile bundle.

    Fast path — in-proc cache hits (typical after warm-up).
    Warm path — read the Mongo-persisted bundle (~50 ms, all pods share it).
    Slow path — recompute from raw `prediction_results` (~5-20 s), then
    persist to Mongo so other pods can skip the slow path.
    """
    now = time.time()
    # 1. In-proc cache still fresh?
    if _PROFILE_CACHE["data"] is not None and (now - _PROFILE_CACHE["stamp"]) < ttl_seconds:
        return _PROFILE_CACHE["data"]

    # 2. Try the Mongo-persisted bundle first — every pod shares it.
    persisted = await _load_persisted_profiles(db)
    if persisted:
        # Corpus-growth guard: if raw prediction_results has ballooned
        # past `_STALE_ROW_DELTA` rows since the bundle was built, force
        # a rebuild so live-graded settlements make it in.
        try:
            live_total = await db.prediction_results.estimated_document_count()
            # We stored corpus_total = SUM of results.n across profiles, not
            # doc count.  So we compare against `built_at` freshness AND a
            # small delta window (persisted_docs ≥ live_total - delta).
            fresh_enough = True
            persisted_docs = persisted.get("doc_count_snapshot") or 0
            if persisted_docs and (live_total - persisted_docs) > _STALE_ROW_DELTA:
                fresh_enough = False
            if fresh_enough:
                profiles = _deserialise_profiles(persisted.get("profiles") or {})
                _PROFILE_CACHE["data"] = profiles
                _PROFILE_CACHE["baselines"] = persisted.get("baselines") or {}
                _PROFILE_CACHE["corpus_total"] = persisted.get("corpus_total") or 0
                _PROFILE_CACHE["stamp"] = now
                return profiles
        except Exception as e:  # noqa: BLE001
            logger.warning("[top20-elite] freshness check failed, will rebuild: %s", e)

    # 3. Slow path — recompute from raw prediction_results.
    profiles: Dict[Tuple[int, str, str], Dict[str, Any]] = defaultdict(lambda: {
        "wins": 0, "n": 0,
        "recent_20_wins": 0, "recent_20_n": 0,
        "recent_10_wins": 0, "recent_10_n": 0,
        "recent_30_wins": 0, "recent_30_n": 0,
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
                continue
            mt = r.get("market_type")
            pred = _norm_pred(r.get("prediction"), mt)
            if not mt or not pred:
                continue
            key = (int(league_id), str(mt), pred)
            p = profiles[key]
            p["n"] += 1
            if outcome:
                p["wins"] += 1
            seen = p["_seen"]
            if seen < 30:
                p["recent_30_n"] += 1
                if outcome:
                    p["recent_30_wins"] += 1
            if seen < RECENT_WINDOW_LARGE:
                p["recent_20_n"] += 1
                if outcome:
                    p["recent_20_wins"] += 1
            if seen < RECENT_WINDOW_SMALL:
                p["recent_10_n"] += 1
                if outcome:
                    p["recent_10_wins"] += 1
            p["_seen"] += 1

    for _key, p in profiles.items():
        n = p["n"]
        p["accuracy"] = (p["wins"] / n) if n else 0.0
        p["recent_30_acc"] = (p["recent_30_wins"] / p["recent_30_n"]) if p["recent_30_n"] else None
        p["recent_20_acc"] = (p["recent_20_wins"] / p["recent_20_n"]) if p["recent_20_n"] else None
        p["recent_10_acc"] = (p["recent_10_wins"] / p["recent_10_n"]) if p["recent_10_n"] else None
        p["shrunk_acc"] = (
            (p["wins"] + SHRINKAGE_PRIOR_RATE * SHRINKAGE_PRIOR_STRENGTH)
            / (n + SHRINKAGE_PRIOR_STRENGTH)
        )
        drifts = []
        for r in (p["recent_30_acc"], p["recent_20_acc"], p["recent_10_acc"]):
            if r is not None:
                drifts.append(abs(r - p["accuracy"]))
        p["volatility"] = statistics.mean(drifts) if drifts else 0.0
        p["consistency_score"] = max(0.0, 1.0 - min(1.0, p["volatility"] * 3.0))
        p.pop("_seen", None)

    baselines: Dict[str, float] = {}
    per_mt = defaultdict(lambda: [0, 0])
    for (_lg, mt, _pr), p in profiles.items():
        per_mt[mt][0] += p["wins"]
        per_mt[mt][1] += p["n"]
    for mt, (w, n) in per_mt.items():
        baselines[mt] = (w / n) if n else 0.5

    profiles_dict = dict(profiles)
    corpus_total = sum(p["n"] for p in profiles_dict.values())

    _PROFILE_CACHE["stamp"] = now
    _PROFILE_CACHE["data"] = profiles_dict
    _PROFILE_CACHE["baselines"] = baselines
    _PROFILE_CACHE["corpus_total"] = corpus_total

    # Persist for the other pods — they'll pick it up next call.
    try:
        doc_count_snapshot = await db.prediction_results.estimated_document_count()
        await db.elite_market_profiles_cache.update_one(
            {"_id": _CACHE_DOC_ID},
            {"$set": {
                "built_at": now,
                "corpus_total": corpus_total,
                "profile_count": len(profiles_dict),
                "doc_count_snapshot": doc_count_snapshot,
                "profiles": {"::".join(str(x) for x in k): v for k, v in profiles_dict.items()},
                "baselines": baselines,
            }},
            upsert=True,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[top20-elite] failed to persist profiles: %s", e)

    logger.info(
        "[top20-elite v3] profiles rebuilt: %d combos over %d results, %d market baselines",
        len(profiles_dict), corpus_total, len(baselines),
    )
    return profiles_dict


def _baselines() -> Dict[str, float]:
    return _PROFILE_CACHE.get("baselines") or {}


# ────────────────────────────────────────────────────────────────────────────
# 2. Scoring building blocks (all normalised to 0–1)
# ────────────────────────────────────────────────────────────────────────────
def _sample_reliability(n: int) -> float:
    """Log-scaled saturating at n=100 → 1.0."""
    if n <= 0:
        return 0.0
    return min(1.0, math.log10(n + 1) / math.log10(101))


def _recent_score(profile: Dict[str, Any]) -> float:
    """Weighted blend of last-10 / last-20 / last-30, fall back to shrunk_acc."""
    r10, r20, r30 = profile.get("recent_10_acc"), profile.get("recent_20_acc"), profile.get("recent_30_acc")
    parts, weights = [], []
    if r30 is not None:
        parts.append(r30); weights.append(0.4)
    if r20 is not None:
        parts.append(r20); weights.append(0.35)
    if r10 is not None:
        parts.append(r10); weights.append(0.25)
    if parts:
        total_w = sum(weights)
        return sum(p * w for p, w in zip(parts, weights)) / total_w
    return profile.get("shrunk_acc", 0.60)


def _hist_strength_score(profile: Dict[str, Any], market_type: str) -> float:
    """0–1 score for the (league × market × prediction) profile, normalised
    against the per-market baseline so different markets compete fairly."""
    baseline = _baselines().get(market_type, 0.60)
    shrunk = profile.get("shrunk_acc", 0.60)
    edge = shrunk - baseline
    # A profile that is 10pp above its market baseline gets ~0.75; 20pp+ saturates at 1.0.
    edge_component = max(0.0, min(1.0, 0.5 + edge * 2.5))
    # Blend edge with absolute accuracy so pure high-accuracy still counts.
    return 0.6 * edge_component + 0.4 * shrunk


def _confidence_score(confidence: float) -> float:
    """Map [60, 100] to [0, 1] linearly; anything below 60 crashes fast."""
    c = max(0.0, min(100.0, float(confidence or 0)))
    return max(0.0, min(1.0, (c - 60) / 40.0))


def _risk_score(risk: str) -> float:
    return {"Low": 1.0, "Medium": 0.55, "High": 0.0}.get(risk or "", 0.4)


def _match_support_score(market: Dict[str, Any], profile: Dict[str, Any]) -> float:
    """A cheap current-match support proxy: leverage the risk_level (which the
    backend already computes from form/injuries/xG) plus the delta between
    the model's confidence and the shrunk historical accuracy.  If they
    agree, support is strong; if the model is way above the historical
    rate, we discount.
    """
    conf = float(market.get("confidence") or 0) / 100.0
    shrunk = profile.get("shrunk_acc", 0.60)
    agreement = 1.0 - min(0.5, abs(conf - shrunk))  # 0.5–1.0 range
    risk_weight = _risk_score(market.get("risk_level") or "")
    # Risk carries most of the "current-match support" signal because the
    # backend derives it from form + injuries + rotation + xG.
    return 0.55 * risk_weight + 0.45 * agreement


def _composite_score(market: Dict[str, Any], profile: Dict[str, Any]) -> Tuple[float, Dict[str, float]]:
    """Return (0-100 composite, per-component breakdown)."""
    hist = _hist_strength_score(profile, market["market_type"])
    sample = _sample_reliability(profile.get("n", 0))
    recent = _recent_score(profile)
    conf = _confidence_score(float(market.get("confidence") or 0))
    match_support = _match_support_score(market, profile)
    risk = _risk_score(market.get("risk_level") or "")
    consistency = profile.get("consistency_score", 0.5)

    raw = (
        W_HIST_STRENGTH      * hist +
        W_SAMPLE_RELIABILITY * sample +
        W_RECENT             * recent +
        W_CONFIDENCE         * conf +
        W_MATCH_SUPPORT      * match_support +
        W_RISK               * risk +
        W_CONSISTENCY        * consistency
    )
    return round(raw * 100.0, 2), {
        "hist_strength": round(hist, 3),
        "sample_reliability": round(sample, 3),
        "recent": round(recent, 3),
        "confidence": round(conf, 3),
        "match_support": round(match_support, 3),
        "risk": round(risk, 3),
        "consistency": round(consistency, 3),
    }


# ────────────────────────────────────────────────────────────────────────────
# 3. Penalties / red flags (§11)
# ────────────────────────────────────────────────────────────────────────────
def _penalties(market: Dict[str, Any], profile: Dict[str, Any]) -> Tuple[float, List[str]]:
    """Return (penalty_points_0_to_25, list_of_reason_strings).

    Iter 66 — sharpened after the Sep-1 misses post-mortem.  Now
    detects declining-slope recency (r30 > r20 > r10) and enforces
    absolute recency + sample-size floors that the Iter 64 version
    only whispered at.
    """
    penalty = 0.0
    reasons: List[str] = []

    acc = profile.get("accuracy", 0)
    r30 = profile.get("recent_30_acc")
    r20 = profile.get("recent_20_acc")
    r10 = profile.get("recent_10_acc")

    # 1) Recent-slump vs long-term.
    if acc >= 0.85 and r20 is not None and r20 < acc - 0.10:
        penalty += 6.0
        reasons.append(f"Recent 20 slumped to {r20:.0%} (historical {acc:.0%})")

    # 2) Absolute recent-10 floor — a 70% recent-10 is a real cold snap
    #    regardless of what long-term says.  This is the big new hammer.
    if r10 is not None:
        if r10 < 0.70:
            penalty += 12.0
            reasons.append(f"Cold last 10 at {r10:.0%} — hard floor breach")
        elif r10 < 0.75:
            penalty += 7.0
            reasons.append(f"Weak last 10 ({r10:.0%})")
        elif r10 < 0.80 and acc >= 0.85:
            penalty += 3.0
            reasons.append(f"Recent 10 cooling ({r10:.0%})")

    # 3) Cooling-slope detection (r30 > r20 > r10 with real drop).
    if r30 is not None and r20 is not None and r10 is not None:
        drop = r30 - r10
        monotonic = r30 >= r20 >= r10
        if monotonic and drop >= 0.08:
            penalty += 8.0
            reasons.append(f"Cooling trend {r30:.0%} → {r20:.0%} → {r10:.0%}")
        elif monotonic and drop >= 0.05:
            penalty += 4.0
            reasons.append(f"Mild decline {r30:.0%} → {r20:.0%} → {r10:.0%}")

    # 4) Sample size — sharper than Iter 64.
    n = profile.get("n", 0)
    if n < MIN_SAMPLE_ACCEPTABLE:
        penalty += 8.0
        reasons.append(f"Thin sample (n={n})")
    elif n < 15:
        penalty += 4.0
        reasons.append(f"Small sample (n={n})")
    elif n < MIN_SAMPLE_PREFERRED:
        penalty += 1.5

    # 5) Baseline-edge floor for asymmetric-downside markets.
    mt = market.get("market_type") or ""
    pred_expected = ASYMMETRIC_DOWNSIDE_MARKETS.get(mt)
    if pred_expected and _norm_pred(market.get("prediction"), mt) == pred_expected.lower():
        baseline = _baselines().get(mt, 0.60)
        shrunk = profile.get("shrunk_acc", baseline)
        if shrunk < baseline + 0.05:
            penalty += 6.0
            reasons.append(
                f"Asymmetric market — no edge over baseline (shrunk {shrunk:.0%} vs baseline {baseline:.0%})"
            )

    # 6) Medium-risk still costs — but only for markets where the risk
    #    signal isn't already reflected in tiny confidence.
    if (market.get("risk_level") or "") == "Medium":
        penalty += 1.0

    return penalty, reasons


# ────────────────────────────────────────────────────────────────────────────
# 4. Tier assignment (display only)
# ────────────────────────────────────────────────────────────────────────────
def _assign_tier(composite: float) -> str:
    if composite >= TIER_A_MIN:
        return "A"
    if composite >= TIER_B_MIN:
        return "B"
    if composite >= TIER_C_MIN:
        return "C"
    return "D"


# ────────────────────────────────────────────────────────────────────────────
# 5. Flatten today's schedule payload
# ────────────────────────────────────────────────────────────────────────────
def _flatten_day(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for lg in (payload or {}).get("leagues") or []:
        # NOTE: The Betway-league filter now lives in
        # `_apply_betway_league_filter`, which is run AFTER this flatten
        # step inside `select_top20_elite`.  Keeping the old silent drop
        # here would hide the real removal count from the user-visible diag.
        # Iter 278 — forward an explicit upstream ``betway_eligible=False``
        # untouched so the downstream gate can honour it without a second
        # catalog round-trip; default stays True when the payload is silent.
        lg_betway_eligible = lg.get("betway_eligible") is not False
        for f in lg.get("fixtures") or []:
            if not f.get("has_prediction"):
                continue
            for m in f.get("markets") or []:
                if is_hidden(m.get("market_type"), m.get("prediction")):
                    continue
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
                    "betway_eligible": lg_betway_eligible,
                })
    return out


# ────────────────────────────────────────────────────────────────────────────
# 6. Candidate build (progressive relaxation §14, §20)
# ────────────────────────────────────────────────────────────────────────────
def _basic_valid(m: Dict[str, Any]) -> bool:
    if not m.get("market_type") or not m.get("prediction"):
        return False
    if m.get("league_id") is None or m.get("match_id") is None:
        return False
    if m.get("confidence") is None:
        return False
    return True


def _build_candidates(
    markets: List[Dict[str, Any]],
    profiles: Dict[Tuple[int, str, str], Dict[str, Any]],
    stage_name: str,
    min_confidence: float,
    min_sample: int,
    allow_medium_risk: bool,
    require_profile: bool = True,
) -> List[Dict[str, Any]]:
    """Return every market that passes THIS stage's thresholds."""
    out: List[Dict[str, Any]] = []
    for m in markets:
        if not _basic_valid(m):
            continue
        if (m.get("risk_level") or "") == "High":
            continue
        if not allow_medium_risk and (m.get("risk_level") or "") == "Medium":
            continue
        if float(m.get("confidence") or 0) < min_confidence:
            continue

        key = (int(m["league_id"]), str(m["market_type"]), _norm_pred(m["prediction"], m["market_type"]))
        profile = profiles.get(key)
        if profile is None:
            if require_profile:
                continue
            profile = {"n": 0, "wins": 0, "accuracy": 0.0, "shrunk_acc": SHRINKAGE_PRIOR_RATE,
                       "recent_10_acc": None, "recent_20_acc": None, "recent_30_acc": None,
                       "consistency_score": 0.5, "volatility": 0.0}
        if profile.get("n", 0) < min_sample and require_profile:
            continue

        # Iter 66 + 73 — HARD floors: apply at every stage, no exceptions.
        # A profile below these bars never enters the pool.
        #
        # Iter 73 note: pre-canonicalisation, live picks often had zero
        # historical profile so the D-fallback-3 stage ran with
        # `require_profile=False` — the profile dict was faked out with
        # `accuracy=0.0` and the floors were intentionally skipped so
        # profile-less markets could still be considered.  Post-Iter-73
        # the merged corpus means EVERY common market gets a real
        # profile — and D-fallback-3 was leaking Championship/J1 DC
        # picks with 66-70% historical accuracy through the gate.
        # Solution: whenever we hold a REAL profile (n > 0), enforce
        # the hard floors regardless of the stage's `require_profile`
        # flag.  The only path that legitimately bypasses is a truly
        # profile-less market (new league, brand-new market bucket).
        has_real_profile = profile.get("n", 0) > 0
        if require_profile or has_real_profile:
            if profile.get("accuracy", 0.0) < MIN_HISTORICAL_ACC_HARD_FLOOR:
                continue
            if profile.get("shrunk_acc", 0.0) < MIN_SHRUNK_ACC_HARD_FLOOR:
                continue
            r10_val = profile.get("recent_10_acc")
            if r10_val is not None and r10_val < MIN_RECENT_10_HARD_FLOOR:
                continue

        # Iter 72 — HT market hardening.  HT markets sample only 45
        # min of play so variance is ~2x higher than full-match; require
        # larger corpora AND explicit recent form corroboration.  When
        # the profile is missing (D-fallback-3), HT markets are banned
        # outright — we never bet HT on faith alone.
        mt = m.get("market_type") or ""
        if mt in HT_MARKETS:
            if not require_profile or profile.get("n", 0) < HT_MIN_SAMPLE_HARD_FLOOR:
                continue
            if profile.get("accuracy", 0.0) < HT_MIN_HISTORICAL_ACC_FLOOR:
                continue
            if profile.get("shrunk_acc", 0.0) < HT_MIN_SHRUNK_ACC_FLOOR:
                continue
            r20_val = profile.get("recent_20_acc")
            r10_val = profile.get("recent_10_acc")
            if r20_val is not None:
                if r20_val < HT_MIN_RECENT_20_FLOOR:
                    continue
            elif r10_val is not None:
                if r10_val < HT_MIN_RECENT_10_FLOOR:
                    continue
            else:
                # HT market with no recent-form signal at all → skip.
                # Recent form is our strongest defence against variance
                # spikes for exotic leagues (MLS Next Pro, Uganda PL,
                # Women's Euro were all miss sources in the Sep post-mortem).
                continue

        composite, breakdown = _composite_score(m, profile)
        penalty, red_flags = _penalties(m, profile)
        composite -= penalty
        composite = max(0.0, min(100.0, composite))

        recent = profile.get("recent_20_acc") if profile.get("recent_20_n", 0) >= 10 else profile.get("recent_10_acc")

        out.append({
            **m,
            "tier": _assign_tier(composite),
            "quality_score": round(composite, 2),
            "score_breakdown": breakdown,
            "red_flags": red_flags,
            "historical_accuracy": round(profile.get("accuracy", 0.0) * 100, 1) if profile.get("n") else None,
            "shrunk_accuracy": round(profile.get("shrunk_acc", 0.0) * 100, 1),
            "sample_size": profile.get("n", 0),
            "recent_10_accuracy": None if profile.get("recent_10_acc") is None else round(profile["recent_10_acc"] * 100, 1),
            "recent_20_accuracy": None if profile.get("recent_20_acc") is None else round(profile["recent_20_acc"] * 100, 1),
            "recent_30_accuracy": None if profile.get("recent_30_acc") is None else round(profile["recent_30_acc"] * 100, 1),
            "consistency_score": round(profile.get("consistency_score", 0.5) * 100, 1),
            "_stage": stage_name,
        })
    return out


# ────────────────────────────────────────────────────────────────────────────
# 7. Diversification
# ────────────────────────────────────────────────────────────────────────────
def _diversify(candidates: List[Dict[str, Any]], target: int) -> List[Dict[str, Any]]:
    """Pick up to `target` candidates with STRICT 1-market-per-fixture.

    Iter 72 — Also enforces `HT_MAX_SHARE_OF_TARGET` so HT (variance-heavy)
    markets never exceed 30% of the picks list.

    Iter 81 — User rule: "For Top 20 Elite (NEW) you can not pick two
    markets on the same game."  The old 2-per-fixture and HT-relaxed
    fallback passes have been removed — the diversifier will now return
    fewer than `target` picks rather than duplicate any fixture.  This
    honours the quality-first principle every other list follows.
    """
    seen: Dict[Any, int] = defaultdict(int)
    picked: List[Dict[str, Any]] = []
    ht_cap = max(1, int(math.floor(target * HT_MAX_SHARE_OF_TARGET)))
    ht_count = 0

    def _is_ht(c: Dict[str, Any]) -> bool:
        return (c.get("market_type") or "") in HT_MARKETS

    for c in candidates:
        if len(picked) >= target:
            break
        fid = c["match_id"]
        if seen[fid] >= MAX_PER_FIXTURE_TIGHT:
            continue
        if _is_ht(c) and ht_count >= ht_cap:
            continue
        picked.append(c)
        seen[fid] += 1
        if _is_ht(c):
            ht_count += 1
    return picked[:target]


# ────────────────────────────────────────────────────────────────────────────
# 7b. Per-match historical selection (2026-10 rewrite)
# ────────────────────────────────────────────────────────────────────────────
# For each match: look up EVERY candidate market's historical performance for
# that league, rank the match's own markets against each other by historical
# strength, then walk that ranked list and pick the first market whose live
# confidence >=70 %.  If no market for the match clears 70 %, drop the match.
# This replaces the old "score every (match × market) globally, then let the
# diversifier accept one per fixture" flow.  Profile computation, scoring
# weights, hard floors — ALL untouched.
# ----------------------------------------------------------------------------

def _passes_hard_floors(
    m: Dict[str, Any],
    profile: Optional[Dict[str, Any]],
) -> bool:
    """True iff the market/profile pair clears every existing hard floor.

    This is the same gate the current ladder's stage A applies — we hoist it
    out so the per-match path can enforce it without reusing the ladder.
    """
    if (m.get("risk_level") or "") == "High":
        return False
    if profile is None:
        # Profile-less markets never enter Elite under the new flow.
        return False
    if profile.get("n", 0) <= 0:
        return False
    if profile.get("accuracy", 0.0) < MIN_HISTORICAL_ACC_HARD_FLOOR:
        return False
    if profile.get("shrunk_acc", 0.0) < MIN_SHRUNK_ACC_HARD_FLOOR:
        return False
    r10 = profile.get("recent_10_acc")
    if r10 is not None and r10 < MIN_RECENT_10_HARD_FLOOR:
        return False

    # HT-specific hardening (unchanged).
    mt = m.get("market_type") or ""
    if mt in HT_MARKETS:
        if profile.get("n", 0) < HT_MIN_SAMPLE_HARD_FLOOR:
            return False
        if profile.get("accuracy", 0.0) < HT_MIN_HISTORICAL_ACC_FLOOR:
            return False
        if profile.get("shrunk_acc", 0.0) < HT_MIN_SHRUNK_ACC_FLOOR:
            return False
        r20 = profile.get("recent_20_acc")
        r10h = profile.get("recent_10_acc")
        if r20 is not None:
            if r20 < HT_MIN_RECENT_20_FLOOR:
                return False
        elif r10h is not None:
            if r10h < HT_MIN_RECENT_10_FLOOR:
                return False
        else:
            # HT with zero recent-form signal → skip (same rule as before).
            return False
    return True


def _historical_rank_key(profile: Dict[str, Any], market_type: str) -> Tuple[float, float, int]:
    """Sort key for ranking a match's own candidate markets by historical
    performance ONLY.  Primary = edge-aware hist-strength (reused from the
    existing scoring block).  Tiebreak: shrunk accuracy, then sample size.
    All DESC via negated floats / ints when passed to `sort`.
    """
    hist = _hist_strength_score(profile, market_type)
    shrunk = profile.get("shrunk_acc", 0.0)
    n = int(profile.get("n", 0))
    return (hist, shrunk, n)


def _select_match_pick(
    match_rows: List[Dict[str, Any]],
    profiles: Dict[Tuple[int, str, str], Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Run the new per-match selection for ONE match.

    Returns the enriched candidate dict (same shape as _build_candidates
    produces, for compatibility with downstream rationale/display code), or
    None if no market in the match clears both the hard floors and the 70 %
    live-confidence bar.
    """
    enriched: List[Tuple[Tuple[float, float, int], Dict[str, Any], Dict[str, Any]]] = []
    for m in match_rows:
        if not _basic_valid(m):
            continue
        key = (
            int(m["league_id"]),
            str(m["market_type"]),
            _norm_pred(m["prediction"], m["market_type"]),
        )
        profile = profiles.get(key)
        if not _passes_hard_floors(m, profile):
            continue
        enriched.append((_historical_rank_key(profile, m["market_type"]), m, profile))

    # Rank the match's own markets by historical performance DESC.
    enriched.sort(key=lambda t: t[0], reverse=True)

    for _rank_key, m, profile in enriched:
        if float(m.get("confidence") or 0) < CONFIDENCE_HARD_FLOOR:
            # Fall back to the next-best historical market for this match.
            continue

        composite, breakdown = _composite_score(m, profile)
        penalty, red_flags = _penalties(m, profile)
        composite -= penalty
        composite = max(0.0, min(100.0, composite))

        return {
            **m,
            "tier": _assign_tier(composite),
            "quality_score": round(composite, 2),
            "score_breakdown": breakdown,
            "red_flags": red_flags,
            "historical_accuracy": round(profile.get("accuracy", 0.0) * 100, 1) if profile.get("n") else None,
            "shrunk_accuracy": round(profile.get("shrunk_acc", 0.0) * 100, 1),
            "sample_size": profile.get("n", 0),
            "recent_10_accuracy": None if profile.get("recent_10_acc") is None else round(profile["recent_10_acc"] * 100, 1),
            "recent_20_accuracy": None if profile.get("recent_20_acc") is None else round(profile["recent_20_acc"] * 100, 1),
            "recent_30_accuracy": None if profile.get("recent_30_acc") is None else round(profile["recent_30_acc"] * 100, 1),
            "consistency_score": round(profile.get("consistency_score", 0.5) * 100, 1),
            "_stage": "per_match_historical",
            "_hist_rank_score": round(_rank_key[0], 4),
            "_hist_candidates_count": len(enriched),
        }
    return None


def _select_per_match(
    markets: List[Dict[str, Any]],
    profiles: Dict[Tuple[int, str, str], Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Group markets by match_id, call `_select_match_pick` on each, then
    rank the surviving matches by composite score DESC and keep the top 20.

    Returns (picks, diagnostics) where diagnostics counts matches dropped
    at each step for the top-level envelope.
    """
    by_match: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
    for m in markets:
        if m.get("match_id") is None:
            continue
        by_match[m["match_id"]].append(m)

    chosen: List[Dict[str, Any]] = []
    dropped_no_markets = 0
    dropped_below_70 = 0
    for match_id, rows in by_match.items():
        pick = _select_match_pick(rows, profiles)
        if pick is None:
            # Distinguish "nothing passed hard floors" from "all failed 70%".
            any_passed_floors = False
            for r in rows:
                if not _basic_valid(r):
                    continue
                key = (
                    int(r["league_id"]),
                    str(r["market_type"]),
                    _norm_pred(r["prediction"], r["market_type"]),
                )
                if _passes_hard_floors(r, profiles.get(key)):
                    any_passed_floors = True
                    break
            if any_passed_floors:
                dropped_below_70 += 1
            else:
                dropped_no_markets += 1
            continue
        chosen.append(pick)

    # Rank qualifying matches by composite DESC (confidence tiebreaker).
    chosen.sort(key=lambda c: (-c["quality_score"], -float(c.get("confidence") or 0)))
    diag = {
        "matches_total": len(by_match),
        "matches_with_pick": len(chosen),
        "dropped_no_qualifying_market": dropped_no_markets,
        "dropped_all_markets_below_70": dropped_below_70,
    }
    return chosen[:TARGET_PICKS], diag


# ────────────────────────────────────────────────────────────────────────────
# 7c. Betway-league pre-filter (2026-10)
# ────────────────────────────────────────────────────────────────────────────
# Reuses the EXISTING `betway_league_filter.is_league_betway_eligible` helper
# that Daily Autopilot / Daily Slip / Double Chance already share — no new
# league list is built here.
# Setting is persisted as a singleton doc in `top20_elite_settings` with
# key `scope="global"`.  Default is ON.
# ----------------------------------------------------------------------------

_SETTINGS_COL = "top20_elite_settings"
_SETTINGS_SCOPE = "global"
_DEFAULT_BETWAY_FILTER_ENABLED = True


async def get_settings(db) -> Dict[str, Any]:
    """Return the current (and only) settings doc for Top-20 Elite (New)."""
    doc = await db[_SETTINGS_COL].find_one({"scope": _SETTINGS_SCOPE}, {"_id": 0})
    return {
        "scope": _SETTINGS_SCOPE,
        "betway_league_filter_enabled": bool((doc or {}).get(
            "betway_league_filter_enabled", _DEFAULT_BETWAY_FILTER_ENABLED
        )),
        "updated_at": (doc or {}).get("updated_at"),
    }


async def update_settings(db, *, betway_league_filter_enabled: bool) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    await db[_SETTINGS_COL].update_one(
        {"scope": _SETTINGS_SCOPE},
        {"$set": {
            "scope": _SETTINGS_SCOPE,
            "betway_league_filter_enabled": bool(betway_league_filter_enabled),
            "updated_at": now,
        }},
        upsert=True,
    )
    return await get_settings(db)


def _apply_betway_league_filter(
    markets: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Drop every market whose league is not in Betway CA's live catalogue.
    Returns (filtered_markets, diag) with before/after match counts.

    Shares the SAME eligibility helper the Daily Autopilot already uses —
    no new league list, no new shape.  Errors from the helper are treated
    as "not eligible" so the filter never relaxes under failure.
    """
    try:
        from betway_league_filter import is_league_betway_eligible
    except Exception:
        is_league_betway_eligible = lambda *_a, **_kw: False  # noqa: E731

    before_matches = {m.get("match_id") for m in markets if m.get("match_id")}
    kept: List[Dict[str, Any]] = []
    dropped_matches: set = set()
    kept_matches: set = set()
    # Memoise the (league_name, country) decision — same call fires a lot.
    cache: Dict[Tuple[str, str], bool] = {}
    for m in markets:
        # Iter 278 — honour an explicit upstream ``betway_eligible=False``
        # (e.g. stamped by the schedule compiler or an admin override)
        # without a catalog round-trip.  We NEVER upgrade a False to True
        # based on a catalog hit — the explicit signal wins.
        if m.get("betway_eligible") is False:
            if m.get("match_id"):
                dropped_matches.add(m["match_id"])
            continue
        key = (str(m.get("league_name") or ""), str(m.get("league_country") or ""))
        if key not in cache:
            try:
                cache[key] = bool(is_league_betway_eligible(key[0], key[1]))
            except Exception:
                cache[key] = False
        if cache[key]:
            kept.append(m)
            if m.get("match_id"):
                kept_matches.add(m["match_id"])
        else:
            if m.get("match_id"):
                dropped_matches.add(m["match_id"])
    # A match whose SOME rows passed and SOME didn't still counts as kept
    # (shouldn't happen since the helper is league-level).
    dropped_matches -= kept_matches
    return kept, {
        "matches_before_betway_filter": len(before_matches),
        "matches_after_betway_filter": len(kept_matches),
        "matches_dropped_betway_filter": len(dropped_matches),
        "leagues_in_payload": len(cache),
        "leagues_kept": sum(1 for v in cache.values() if v),
        "leagues_dropped": sum(1 for v in cache.values() if not v),
    }


# ────────────────────────────────────────────────────────────────────────────
# 8. Main selector
# ────────────────────────────────────────────────────────────────────────────
async def select_top20_elite(db, day_payload: Dict[str, Any]) -> Dict[str, Any]:
    profiles = await compute_market_profiles(db)
    await refresh_hidden(db)
    markets = _flatten_day(day_payload)

    # 2026-10 — Betway-league pre-filter, ON by default.  Applied BEFORE
    # market selection so only fixtures Betway actually lists compete for
    # the 20 spots.  Toggle via `top20_elite_settings.betway_league_filter_enabled`.
    settings = await get_settings(db)
    betway_filter_on = bool(settings.get("betway_league_filter_enabled"))
    if betway_filter_on:
        markets, betway_diag = _apply_betway_league_filter(markets)
    else:
        betway_diag = {
            "matches_before_betway_filter": len({m.get("match_id") for m in markets if m.get("match_id")}),
            "matches_after_betway_filter": len({m.get("match_id") for m in markets if m.get("match_id")}),
            "matches_dropped_betway_filter": 0,
            "leagues_in_payload": None,
            "leagues_kept": None,
            "leagues_dropped": None,
            "note": "disabled via settings",
        }

    # 2026-10 rewrite — per-match historical selection.
    # OLD flow: score every (match × market) globally, keep top-100 pool,
    # diversifier takes the first row per fixture (= whichever market
    # happens to be globally top-scoring for that fixture).
    # NEW flow: for each match, rank its OWN candidate markets by
    # historical performance, pick the strongest whose live confidence
    # >=70 %; drop the match if none qualifies.  Rank qualifying matches
    # by composite DESC, cap at 20.  No padding.
    picks, per_match_diag = _select_per_match(markets, profiles)

    # Human-readable rationale line per pick.
    for c in picks:
        recent = c.get("recent_20_accuracy") or c.get("recent_10_accuracy") or c.get("recent_30_accuracy")
        parts = [f"Tier {c['tier']}"]
        if c.get("historical_accuracy") is not None:
            parts.append(f"{c['historical_accuracy']:.0f}% historical (n={c['sample_size']})")
        else:
            parts.append("no historical profile yet")
        if recent is not None:
            parts.append(f"recent {recent:.0f}%")
        parts.append(f"confidence {c['confidence']:.0f}%")
        parts.append(f"score {c['quality_score']}")
        c["elite_rationale"] = " · ".join(parts)

    # Diagnostics
    return {
        "count": len(picks),
        "cap": TARGET_PICKS,
        "criteria_version": "iter85-betway-league-filter",
        "profile_count": len(profiles),
        "corpus_total": _PROFILE_CACHE.get("corpus_total", 0),
        "history_window": "all-time",
        "market_baselines": _baselines(),
        "candidates_considered": per_match_diag.get("matches_total", 0),
        "stage_progression": per_match_diag,
        "betway_league_filter_enabled": betway_filter_on,
        "betway_league_filter_diag": betway_diag,
        "tier_counts": {t: sum(1 for c in picks if c["tier"] == t) for t in ("A", "B", "C", "D")},
        "ht_picks": sum(1 for c in picks if (c.get("market_type") or "") in HT_MARKETS),
        "ht_cap": max(1, int(math.floor(TARGET_PICKS * HT_MAX_SHARE_OF_TARGET))),
        "picks": picks,
    }
