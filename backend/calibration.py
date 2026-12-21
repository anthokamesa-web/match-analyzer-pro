"""
Auto-learning calibration table — per league + per team + global fallback.

Stage 1 — League/global bucket lookup (Iter 41):
  1. Try (market, exact league, bucket) → if samples ≥ MIN_SAMPLES, blend.
  2. Else (market, _GLOBAL_, bucket) → blend if samples ≥ GLOBAL_MIN_SAMPLES.
  3. Else **linear interpolation** between the two nearest neighbouring
     buckets that DO have enough samples.

  Note (Phase B3 — truthful naming): this fallback is linear interpolation
  across neighbouring bucket means, NOT the ``sklearn.isotonic.IsotonicRegression``
  pool-adjacent-violators algorithm.  The empirical bucket hit-rates ARE
  typically monotonic in confidence, so the interpolation behaves similarly
  in practice, but it is not a true isotonic fit.  The internal helper is
  therefore named ``_hit_rate_via_monotonic_interp`` and callers must not
  claim isotonic calibration guarantees.

Stage 2 — Per-team bias (Iter 42):
  After resolving the league hit-rate, pull each team's own historical
  hit rate (per-market when ≥TEAM_MIN_SAMPLES samples exist, falling
  back to cross-market when the per-market bucket is sparse). Each
  team contributes a weighted nudge toward its own actual hit rate —
  weight scales with sample size, capped at TEAM_MAX_WEIGHT_EACH per
  team so a single hot/cold streak can never dominate.

Stage 3 — Beta-Bernoulli posterior shrinkage (Iter 94):
  For low-sample buckets (n<30) we replace the raw point estimate
  `hits/samples` with the lower bound of the 95% Beta-Bernoulli
  credible interval (computed via the Wilson approximation with
  Beta(1,1) prior — equivalent to Beta(α=hits+1, β=samples-hits+1)).
  This means a bucket with 5 hits in 6 attempts is penalised toward
  ~50% rather than treated as 83.3% — protects against over-fitting
  to thin samples.

Blend weight is per-market: high-delta (over-confident) markets get a
much stronger pull toward historical reality.

Final post-blend hard cap: `min(blended, historical_hit_rate + 5pp)` — we
never display more confidence than the bucket has historically delivered.
"""

from __future__ import annotations
from typing import Dict, Optional, List, Tuple, Any
import asyncio
import logging
import math
import time

logger = logging.getLogger(__name__)

GLOBAL_KEY = "_GLOBAL_"
ANY_MARKET_KEY = "_ANY_"

BUCKET_WIDTH = 5
MIN_SAMPLES = 5            # league-specific minimum
GLOBAL_MIN_SAMPLES = 5     # global-fallback minimum


# Iter 209 — Direction-aware BTTS calibration.
# BTTS-family markets must be split into "Yes" vs "No" calibration
# buckets because historically these directions had very different
# hit rates (e.g. BTTS-Yes 40% vs BTTS-No 64%).  Pooling them masked
# both errors.  Public helper used by the aggregator AND the
# prediction-time lookup to produce a single canonical key.
_DIRECTION_AWARE_MARKETS = {
    "Both Teams to Score (BTTS)",
    "BTTS",
    "HT BTTS",
    # 2026-12-III — split Over/Under markets so Over and Under
    # calibrate independently.  Pooling them let an Under bucket
    # that hit 70% mask an Over bucket that hit 42% (or vice versa).
    "Over/Under 1.5",
    "Over/Under 2.5",
    "Over/Under 3.5",
    "HT O/U 0.5",
    "HT Over/Under 0.5",
    "HT O/U 1.5",
}


def calibration_key(market_type: Optional[str], prediction: Optional[str]) -> str:
    """Return the canonical calibration bucket key for a (market, pick).

    For BTTS-family markets this returns e.g. ``"Both Teams to Score
    (BTTS) - Yes"`` / ``" - No"`` so Yes and No calibrate independently.
    For Over/Under-family markets returns ``" - Over"`` / ``" - Under"``
    (2026-12-III).  For every other market the original ``market_type``
    is returned unchanged so we don't regress any existing bucket.

    Both ``market_type`` and ``prediction`` are accepted as ``None``
    and just fall through to the unchanged key — callers can always
    pass whatever they have without pre-checking.
    """
    if not market_type:
        return market_type or ""
    if market_type in _DIRECTION_AWARE_MARKETS and prediction:
        pick = str(prediction).strip()
        # Normalise: only the literal "Yes" / "No" / "Over" / "Under"
        # tail matters for splitting; anything else (e.g. "Yes - both
        # score", "Over 2.5 goals") still collapses to the first word.
        head = pick.split()[0].rstrip(",").rstrip("-") if pick else ""
        h = head.lower()
        if h in ("yes", "no"):
            return f"{market_type} - {head.capitalize()}"
        if h in ("over", "under"):
            return f"{market_type} - {head.capitalize()}"
    return market_type


# Iter 145bl — Engine-aware collection routing so the Quantum predictor
# can reuse the exact same calibration math as Classic.  All public
# getters now accept an `engine="classic"|"quantum"` parameter.
_MARKET_COLL = {
    "classic": "market_calibration",
    "quantum": "quantum_market_calibration",
}
_TEAM_COLL = {
    "classic": "team_market_calibration",
    "quantum": "quantum_team_market_calibration",
}

# Iter 94 — Beta-Bernoulli posterior parameters
POSTERIOR_SHRINK_THRESHOLD = 30   # use posterior lower bound when n < this
POSTERIOR_Z = 1.96                # 95% credible interval
POSTERIOR_PRIOR_ALPHA = 1.0       # Beta(1,1) — uniform prior
POSTERIOR_PRIOR_BETA = 1.0


def _wilson_lower_bound(hits: int, samples: int, z: float = POSTERIOR_Z) -> float:
    """Wilson score lower bound — closed-form approximation of the
    Beta-Bernoulli credible interval lower bound at z·σ.

    Returns the lower-bound proportion in [0, 1].  For samples=0
    returns 0.0 (no information → conservative).

    For samples >= 100, this converges to the simple frequentist
    proportion `hits/samples`.  For samples=10 hits=8 (raw 80%),
    Wilson lower returns ~49.0% — meaningfully more conservative.
    """
    if samples <= 0:
        return 0.0
    p = hits / samples
    z2 = z * z
    denom = 1 + z2 / samples
    centre = p + z2 / (2 * samples)
    margin = z * math.sqrt(max(0.0, p * (1 - p) / samples + z2 / (4 * samples * samples)))
    lower = (centre - margin) / denom
    return max(0.0, min(1.0, lower))


def _posterior_hit_rate_pct(hits: int, samples: int) -> float:
    """Beta-Bernoulli posterior lower-bound hit rate, scaled to 0-100.
    Falls back to point estimate when samples >= POSTERIOR_SHRINK_THRESHOLD."""
    if samples >= POSTERIOR_SHRINK_THRESHOLD:
        return (hits / samples) * 100 if samples else 0.0
    return _wilson_lower_bound(hits, samples) * 100

# Default soft blend (raw vs historical) when a market is well-calibrated.
BLEND_WEIGHT_DEFAULT = 0.30

# When a market has been mis-calibrated by ≥10 percentage points
# historically (either over- OR under-confident) we trust history far
# more than the raw model output.  Without this, the model's
# 70%-claim-but-40%-real-hit-rate predictions stay 70% — AND
# Quantum's 60%-claim-but-75%-real-hit-rate predictions stay 60%.
# Iter 206 — threshold lowered (15→10) and abs-aware so direction-
# inverted markets like Classic BTTS-Yes (−15pp on the Yes side) get
# the heavy blend, and Quantum's chronically under-confident markets
# (+14 to +17pp) finally get pulled toward their true hit rate.
BLEND_WEIGHT_HIGH_DELTA = 0.70

# When a market is extremely mis-calibrated (|delta| ≥ 18pp,
# e.g. Classic HT Result at −23pp) we trust history almost entirely.
# Iter 206 — new tier.
BLEND_WEIGHT_VERY_HIGH_DELTA = 0.85

# Aggregate-delta threshold (percentage points) for the high-delta
# bucket.  Iter 206 — lowered from 15 to 10 (one-sided) AND made
# abs-aware so under-confident markets count too.
HIGH_DELTA_THRESHOLD_PP = 10.0
VERY_HIGH_DELTA_THRESHOLD_PP = 18.0

# === Per-team calibration (Iter 42) ===
# A team is meaningful evidence after this many graded picks land on it
# (counted across either side — home or away).  Per-market thresholds are
# lower because predictions are typed across many markets.
TEAM_MIN_SAMPLES_PER_MARKET = 3
TEAM_MIN_SAMPLES_CROSS_MARKET = 6
# Each team contributes at most this much pull toward its own hit rate.
# Both teams (home + away) combined are capped at 2× this.
TEAM_MAX_WEIGHT_EACH = 0.20

# Markets we know are systemically over-confident based on the latest
# overall-accuracy diagnostic (Iter 41).  Re-evaluated automatically
# at calibration rebuild time — see `mark_high_delta_markets()` below.
_HIGH_DELTA_MARKETS: set = set()
# Iter 206 — additional set for markets with |delta| ≥ 18pp; uses
# `BLEND_WEIGHT_VERY_HIGH_DELTA` (0.85) so the calibration almost
# fully overrides the raw model.  Examples: Classic HT Result at
# −23pp, where the raw 63%-claim-but-40%-real-hit needs near-total
# replacement.
_VERY_HIGH_DELTA_MARKETS: set = set()
# (market_type, league_name) tuples flagged as high-delta WITHIN that
# specific league (Iter 68).  Activates the heavier blend weight only
# when both market AND league match.  Set is populated by the rebuild.
_HIGH_DELTA_PAIRS: set = set()
# Same shape as above but for under-performing pairs (<40% hit rate
# with >=20 samples).  These are hidden by `get_top_predictions` when
# the prediction's league matches.
_UNDERPERFORMING_PAIRS: set = set()


def set_high_delta_markets(markets: List[str]) -> None:
    """Replace the in-memory set of markets that should use the heavier
    blend weight.  Called once per calibration rebuild."""
    _HIGH_DELTA_MARKETS.clear()
    _HIGH_DELTA_MARKETS.update(markets)
    logger.info(
        f"calibration: high-delta markets = {sorted(_HIGH_DELTA_MARKETS)}"
    )


def set_very_high_delta_markets(markets: List[str]) -> None:
    """Iter 206 — markets with |delta| ≥ 18pp use a near-total override
    blend (0.85 toward history)."""
    _VERY_HIGH_DELTA_MARKETS.clear()
    _VERY_HIGH_DELTA_MARKETS.update(markets)
    logger.info(
        f"calibration: VERY-high-delta markets = {sorted(_VERY_HIGH_DELTA_MARKETS)}"
    )


def set_high_delta_pairs(pairs: List[Tuple[str, str]]) -> None:
    """Replace the in-memory set of (market, league) pairs that
    should use the heavier blend weight even when the market is
    globally well-calibrated.  Called once per calibration rebuild."""
    _HIGH_DELTA_PAIRS.clear()
    for p in pairs:
        if isinstance(p, (list, tuple)) and len(p) == 2:
            _HIGH_DELTA_PAIRS.add((p[0], p[1]))
    logger.info(
        f"calibration: high-delta (market, league) pairs = {len(_HIGH_DELTA_PAIRS)}"
    )


def set_underperforming_pairs(pairs: List[Tuple[str, str]]) -> None:
    _UNDERPERFORMING_PAIRS.clear()
    for p in pairs:
        if isinstance(p, (list, tuple)) and len(p) == 2:
            _UNDERPERFORMING_PAIRS.add((p[0], p[1]))
    logger.info(
        f"calibration: underperforming (market, league) pairs = {len(_UNDERPERFORMING_PAIRS)}"
    )


def is_pair_underperforming(market_type: str, league_name: str) -> bool:
    return (market_type, league_name) in _UNDERPERFORMING_PAIRS


def _blend_weight_for(
    market_type: Optional[str], league_name: Optional[str] = None
) -> float:
    """Return the blend weight (0.0–1.0) toward historical hit-rate.

    Three tiers (Iter 206):
      * 0.85 — very-high-delta markets (|delta| ≥ 18pp). The raw model
        is so far off that we almost fully replace it with history.
      * 0.70 — high-delta markets (|delta| ≥ 10pp) OR a (market, league)
        pair flagged as locally mis-calibrated.
      * 0.30 — default soft blend (well-calibrated markets).
    """
    if market_type and market_type in _VERY_HIGH_DELTA_MARKETS:
        return BLEND_WEIGHT_VERY_HIGH_DELTA
    if market_type and market_type in _HIGH_DELTA_MARKETS:
        return BLEND_WEIGHT_HIGH_DELTA
    if (
        market_type
        and league_name
        and (market_type, league_name) in _HIGH_DELTA_PAIRS
    ):
        return BLEND_WEIGHT_HIGH_DELTA
    return BLEND_WEIGHT_DEFAULT


def _bucket_for(confidence: float) -> int:
    try:
        c = max(0.0, min(99.9, float(confidence)))
    except (TypeError, ValueError):
        return 50
    return int(c // BUCKET_WIDTH) * BUCKET_WIDTH


def _hit_rate_via_monotonic_interp(
    table: Dict[int, Dict],
    bucket: int,
    min_samples: int,
) -> Optional[float]:
    """Phase B3 — linear interpolation between neighbouring bucket means.

    When the requested bucket itself has too few samples, interpolate
    between the closest buckets above and below that DO meet the
    threshold.  Returns the interpolated hit rate or ``None`` if there's
    nothing usable on either side.

    NOTE: Despite the historical name "isotonic" in earlier comments,
    this is NOT ``sklearn.isotonic.IsotonicRegression``.  It is a
    bucket-neighbour linear interpolation.  Empirical bucket hit-rates
    are typically monotonic in confidence, so the result tends to look
    isotonic, but this function makes no monotonicity guarantee.
    """
    if not table:
        return None
    valid = sorted(
        (b, r) for b, r in table.items()
        if r.get("samples", 0) >= min_samples
    )
    if not valid:
        return None
    # Find neighbours
    below = None
    above = None
    for b, r in valid:
        if b <= bucket:
            below = (b, r)
        if b >= bucket and above is None:
            above = (b, r)
    if below and above and below[0] != above[0]:
        # Linear interpolation between the two neighbours
        b1, r1 = below
        b2, r2 = above
        h1 = float(r1["actual_hit_rate"])
        h2 = float(r2["actual_hit_rate"])
        frac = (bucket - b1) / max(1, (b2 - b1))
        return h1 + (h2 - h1) * frac
    if below:
        return float(below[1]["actual_hit_rate"])
    if above:
        return float(above[1]["actual_hit_rate"])
    return None


async def get_calibration_for_market_league(
    db, market_type: str,
    league_name: Optional[str] = None,
    engine: str = "classic",
    league_id: Optional[int] = None,
) -> Dict[str, Dict[int, Dict]]:
    """Return {league_key: {bucket_low: row}} for one market.

    ``engine`` selects between Classic (``market_calibration``) and
    Quantum (``quantum_market_calibration``) — same math, separate data.

    2026-02 (per-league_id keying) — to stop leagues with the same
    name in different countries getting merged (e.g. "Premier League"
    collided across 29 league_ids, "Serie A" across Brazil + Italy),
    the collection is now keyed by ``league_id`` rather than
    ``league_name``.  The in-memory table's inner key is the
    league_id stringified ("1234") or ``_GLOBAL_`` for the fallback.
    When callers still pass only ``league_name`` the function falls
    back to the legacy name-based lookup for backward compatibility
    during transition.
    """
    out: Dict[str, Dict[int, Dict]] = {GLOBAL_KEY: {}}
    primary_key: Optional[str] = None
    if league_id is not None:
        primary_key = str(league_id)
        out[primary_key] = {}
        query_field = "league_id"
        query_val = {"$in": [GLOBAL_KEY, primary_key]}
    elif league_name:
        primary_key = league_name
        out[primary_key] = {}
        query_field = "league_name"
        query_val = {"$in": [GLOBAL_KEY, league_name]}
    else:
        query_field = "league_name"
        query_val = GLOBAL_KEY

    coll_name = _MARKET_COLL.get(engine, _MARKET_COLL["classic"])
    query = {"market_type": market_type, query_field: query_val}
    async for r in db[coll_name].find(query, {"_id": 0}):
        key = r.get(query_field) or GLOBAL_KEY
        out.setdefault(str(key), {})[r["bucket_low"]] = r
    return out


def _resolve_hit_rate(
    market_table: Dict[str, Dict[int, Dict]],
    bucket: int,
    league_name: Optional[str],
    league_id: Optional[int] = None,
) -> Optional[float]:
    """3-stage lookup with monotonic-interp fallback (see Phase B3 note).
    Prefers recency-weighted
    hit rate (Iter 56) when the row carries one; falls back to plain
    actual_hit_rate for legacy rows.

    2026-02 — prefers ``league_id`` (as str) as the table key.  Falls
    back to ``league_name`` for backward compatibility during
    transition.
    """

    def _rate(row: Dict) -> float:
        """Iter 94 — for low-sample buckets (n<POSTERIOR_SHRINK_THRESHOLD)
        prefer the Beta-Bernoulli posterior lower bound. For larger
        samples, use the recency-weighted hit rate (Iter 56). Falls back
        to plain actual_hit_rate for legacy rows that pre-date either."""
        n = int(row.get("samples") or 0)
        if n > 0 and n < POSTERIOR_SHRINK_THRESHOLD and row.get("posterior_lower_hit_rate") is not None:
            return float(row["posterior_lower_hit_rate"])
        return float(row.get("weighted_hit_rate", row.get("actual_hit_rate", 0)))

    primary_key = str(league_id) if league_id is not None else league_name

    # 1. Exact league bucket
    if primary_key and primary_key in market_table:
        row = market_table[primary_key].get(bucket)
        if row and row.get("samples", 0) >= MIN_SAMPLES:
            return _rate(row)

    # 2. Global bucket
    g_row = market_table.get(GLOBAL_KEY, {}).get(bucket)
    if g_row and g_row.get("samples", 0) >= GLOBAL_MIN_SAMPLES:
        return _rate(g_row)

    # 3. Monotonic-interp (linear between neighbouring bucket means)
    #    across the league table first, then global
    if primary_key and primary_key in market_table:
        h = _hit_rate_via_monotonic_interp(market_table[primary_key], bucket, MIN_SAMPLES)
        if h is not None:
            return h
    h = _hit_rate_via_monotonic_interp(
        market_table.get(GLOBAL_KEY, {}), bucket, GLOBAL_MIN_SAMPLES
    )
    return h


def calibrate_confidence(
    raw: float,
    market_table: Optional[Dict[str, Dict[int, Dict]]],
    league_name: Optional[str] = None,
    market_type: Optional[str] = None,
    team_table: Optional[Dict[str, Dict[str, Dict]]] = None,
    home_team: Optional[str] = None,
    away_team: Optional[str] = None,
    league_id: Optional[int] = None,
) -> float:
    """Soft-blend raw confidence with historical hit rate.  When the
    market is in the high-delta set, blend at 70% historical / 30% raw
    — otherwise 30%/70%.  After blending, hard-cap the result at
    `historical_hit_rate + 5pp` so we never display more confidence
    than the bucket has actually delivered.

    Iter 42 — When `team_table` + `home_team`/`away_team` are provided,
    each team's per-market or cross-market historical hit rate nudges
    the blended confidence toward team-specific reality.

    2026-02 — accepts ``league_id`` and prefers it for hit-rate lookup
    so leagues sharing a name across countries no longer collide.
    """
    if not market_table:
        return raw
    bucket = _bucket_for(raw)
    hist = _resolve_hit_rate(market_table, bucket, league_name, league_id=league_id)
    if hist is None:
        return raw
    weight = _blend_weight_for(market_type, league_name)
    blended = raw * (1 - weight) + hist * weight

    # === Per-team adjustment ===
    # `team_table` shape: {team_name_lower: {market_type|_ANY_: {samples, hit_rate}}}
    if team_table and (home_team or away_team):
        for tname in (home_team, away_team):
            if not tname:
                continue
            entry = team_table.get(_norm_team(tname))
            if not entry:
                continue
            team_hist = None
            team_n = 0
            # Prefer per-market hit rate when sample size is meaningful.
            mk = entry.get(market_type) if market_type else None
            if mk and mk.get("samples", 0) >= TEAM_MIN_SAMPLES_PER_MARKET:
                team_hist = float(mk["hit_rate"])
                team_n = int(mk["samples"])
            else:
                # Fall back to the team's cross-market record.
                am = entry.get(ANY_MARKET_KEY)
                if am and am.get("samples", 0) >= TEAM_MIN_SAMPLES_CROSS_MARKET:
                    team_hist = float(am["hit_rate"])
                    team_n = int(am["samples"])
            if team_hist is None:
                continue
            # Weight grows with samples but caps at TEAM_MAX_WEIGHT_EACH.
            tw = min(team_n / 50.0, TEAM_MAX_WEIGHT_EACH)
            blended = blended * (1 - tw) + team_hist * tw

    # Hard cap: never show more confidence than recent reality + 5pp
    capped = min(blended, hist + 5.0)
    return round(max(0.0, min(99.9, capped)), 1)


def _norm_team(name: str) -> str:
    """Lower + strip — light normalisation for team-table lookups."""
    return (name or "").strip().lower()


async def get_team_calibration(
    db, home_team: Optional[str], away_team: Optional[str],
    engine: str = "classic",
) -> Dict[str, Dict[str, Dict]]:
    """Return {team_name_lower: {market_type|_ANY_: {samples, hit_rate}}}
    for the two teams in this fixture.  Empty dict if neither has rows.

    `engine="quantum"` reads `db.quantum_team_market_calibration`.
    """
    out: Dict[str, Dict[str, Dict]] = {}
    names = [n for n in (home_team, away_team) if n]
    if not names:
        return out
    norm = [_norm_team(n) for n in names]
    coll_name = _TEAM_COLL.get(engine, _TEAM_COLL["classic"])
    async for r in db[coll_name].find(
        {"team_norm": {"$in": norm}}, {"_id": 0}
    ):
        tn = r.get("team_norm")
        mt = r.get("market_type") or ANY_MARKET_KEY
        out.setdefault(tn, {})[mt] = {
            "samples": r.get("samples", 0),
            # Prefer recency-weighted hit rate (Iter 56) when present; fall
            # back to plain rate for legacy rows.
            "hit_rate": r.get("weighted_hit_rate", r.get("actual_hit_rate", 0)),
            "raw_avg": r.get("raw_avg_conf", 0),
        }
    return out


def _accumulate_calibration_chunk(
    docs: List[Dict],
    disabled_markets: set,
    cutoff_30d_iso: str,
    cutoff_90d_iso: str,
    agg: Dict[str, Dict[str, Dict[int, Dict]]],
    team_agg: Dict[str, Dict[str, Dict]],
) -> None:
    """CPU-heavy per-doc accumulation for one chunk of docs, extracted
    out of the main event loop.

    2026-11 reliability — this used to live inline inside an ``async``
    function.  Even though ``async for doc in cursor`` yielded between
    Mongo batches, the per-doc Python work (dict insert, bucket calc,
    recency weight) is 100 % sync CPU and starved the main event loop
    for minutes on large datasets, blocking ``/health`` and every
    other request.

    2026-12 (ticket 340196) — running the *entire* doc set through this
    in one ``asyncio.to_thread`` call still starves the loop: this
    container's CPU quota is ~1.7 cores, so the worker thread and the
    event-loop thread genuinely compete for real CPU time (not just
    GIL turns) while tens of thousands of docs are aggregated back to
    back. ``rebuild_calibration_table`` now calls this function once
    per chunk via ``asyncio.to_thread`` and awaits ``asyncio.sleep(0)``
    between chunks, so the loop gets real turns throughout the rebuild
    instead of only before and after it. ``agg``/``team_agg`` persist
    across chunks so the result is identical to one big pass.
    """
    from datetime import datetime
    cutoff_30d = datetime.fromisoformat(cutoff_30d_iso)
    cutoff_90d = datetime.fromisoformat(cutoff_90d_iso)

    def _recency_weight(settled_iso: str) -> float:
        if not settled_iso:
            return 0.5
        try:
            t = datetime.fromisoformat(settled_iso.replace("Z", "+00:00"))
            if t >= cutoff_30d:
                return 1.0
            if t >= cutoff_90d:
                return 0.7
            return 0.4
        except Exception:
            return 0.5

    for doc in docs:
        settled_iso = doc.get("settled_at") or doc.get("generated_at") or ""
        rw = _recency_weight(settled_iso)
        for r in doc.get("results", []) or []:
            outcome = r.get("outcome")
            if outcome is None:
                continue
            raw_mt = (r.get("market_type") or "Unknown").strip()
            if raw_mt in disabled_markets:
                continue
            mt = calibration_key(raw_mt, r.get("prediction"))
            # 2026-02 — key by league_id (as str); keep name+country
            # as display fields on each row.  Falls back to the league
            # name when league_id is missing (legacy rows).
            league_name_display = (
                r.get("league_name") or doc.get("league_name") or "Unknown"
            ).strip()
            country_display = (
                r.get("country") or doc.get("country") or ""
            ).strip() or None
            lid = r.get("league_id") or doc.get("league_id")
            league_key = str(lid) if lid is not None else league_name_display
            conf = r.get("confidence") or 0
            b = _bucket_for(conf)
            for key in (league_key, GLOBAL_KEY):
                slot = agg.setdefault(mt, {}).setdefault(key, {}).setdefault(
                    b, {"samples": 0, "hits": 0, "raw_sum": 0.0,
                         "w_samples": 0.0, "w_hits": 0.0,
                         "league_name": None, "country": None}
                )
                slot["samples"] += 1
                slot["hits"] += 1 if outcome else 0
                slot["raw_sum"] += float(conf)
                slot["w_samples"] += rw
                slot["w_hits"] += rw if outcome else 0
                if key != GLOBAL_KEY:
                    # Remember the first non-null display name / country
                    # so each row self-describes.
                    if slot["league_name"] is None:
                        slot["league_name"] = league_name_display
                    if slot["country"] is None and country_display:
                        slot["country"] = country_display

            for tname in (r.get("home_team_name"), r.get("away_team_name")):
                if not tname:
                    continue
                tnorm = _norm_team(tname)
                for market_key in (mt, ANY_MARKET_KEY):
                    slot = team_agg.setdefault(tnorm, {}).setdefault(
                        market_key,
                        {"samples": 0, "hits": 0, "raw_sum": 0.0, "name": tname,
                         "w_samples": 0.0, "w_hits": 0.0},
                    )
                    slot["samples"] += 1
                    slot["hits"] += 1 if outcome else 0
                    slot["raw_sum"] += float(conf)
                    slot["w_samples"] += rw
                    slot["w_hits"] += rw if outcome else 0


def _finalize_calibration_aggregation(
    agg: Dict[str, Dict[str, Dict[int, Dict]]],
    team_agg: Dict[str, Dict[str, Dict]],
) -> Dict[str, Any]:
    """Build the same output dict ``_aggregate_calibration_sync`` used
    to return, from the accumulators ``_accumulate_calibration_chunk``
    filled in. Pure in-memory reduction over already-aggregated
    buckets (small relative to the raw doc set), so it stays a single
    call instead of being chunked too."""
    rows: List[Dict] = []
    for mt, leagues in agg.items():
        for league_key, buckets in leagues.items():
            for b, s in buckets.items():
                n = s["samples"]
                if n == 0:
                    continue
                hit_rate = (s["hits"] / n) * 100
                raw_avg = s["raw_sum"] / n
                w_n = s.get("w_samples", 0.0)
                w_hit_rate = round((s.get("w_hits", 0.0) / w_n) * 100, 1) if w_n > 0 else hit_rate
                posterior = _posterior_hit_rate_pct(s["hits"], n)
                rows.append({
                    "market_type": mt,
                    "league_id": league_key,
                    # Display fields — the global row keeps league_name
                    # == _GLOBAL_, per-league rows carry the real name
                    # + country captured during aggregation.
                    "league_name": (
                        s.get("league_name") if league_key != GLOBAL_KEY else GLOBAL_KEY
                    ) or league_key,
                    "country": s.get("country"),
                    "bucket_low": b,
                    "bucket_high": b + BUCKET_WIDTH - 1,
                    "samples": n,
                    "hits": s["hits"],
                    "raw_avg_conf": round(raw_avg, 1),
                    "actual_hit_rate": round(hit_rate, 1),
                    "weighted_hit_rate": w_hit_rate,
                    "posterior_lower_hit_rate": round(posterior, 1),
                    "delta_pp": round(hit_rate - raw_avg, 1),
                })

    team_rows: List[Dict] = []
    for tnorm, markets in team_agg.items():
        for market_key, s in markets.items():
            n = s["samples"]
            if n == 0 or n < 2:
                continue
            hit_rate = (s["hits"] / n) * 100
            raw_avg = s["raw_sum"] / n
            w_n = s.get("w_samples", 0.0)
            w_hit_rate = round((s.get("w_hits", 0.0) / w_n) * 100, 1) if w_n > 0 else hit_rate
            team_rows.append({
                "team_norm": tnorm,
                "team_name": s["name"],
                "market_type": market_key,
                "samples": n,
                "hits": s["hits"],
                "raw_avg_conf": round(raw_avg, 1),
                "actual_hit_rate": round(hit_rate, 1),
                "weighted_hit_rate": w_hit_rate,
                "delta_pp": round(hit_rate - raw_avg, 1),
            })

    high_delta: List[str] = []
    very_high_delta: List[str] = []
    for mt, leagues in agg.items():
        global_buckets = leagues.get(GLOBAL_KEY, {})
        total_n = sum(b["samples"] for b in global_buckets.values())
        if total_n < 30:
            continue
        total_hits = sum(b["hits"] for b in global_buckets.values())
        total_raw = sum(b["raw_sum"] for b in global_buckets.values())
        if total_n == 0:
            continue
        actual_pct = (total_hits / total_n) * 100
        raw_avg = total_raw / total_n
        delta = raw_avg - actual_pct
        if abs(delta) >= VERY_HIGH_DELTA_THRESHOLD_PP:
            very_high_delta.append(mt)
            high_delta.append(mt)
        elif abs(delta) >= HIGH_DELTA_THRESHOLD_PP:
            high_delta.append(mt)

    high_delta_pairs: List[Tuple[str, str]] = []
    underperforming_pairs: List[Tuple[str, str]] = []
    for mt, leagues in agg.items():
        for league_key, buckets in leagues.items():
            if league_key == GLOBAL_KEY:
                continue
            n = sum(b["samples"] for b in buckets.values())
            if n < 15:
                continue
            h = sum(b["hits"] for b in buckets.values())
            raw_sum = sum(b["raw_sum"] for b in buckets.values())
            if n == 0:
                continue
            actual_pct = (h / n) * 100
            raw_avg = raw_sum / n
            pair_delta = raw_avg - actual_pct
            if abs(pair_delta) >= 10.0:
                high_delta_pairs.append((mt, league_key))
            if actual_pct < 40.0:
                underperforming_pairs.append((mt, league_key))

    underperforming: List[str] = []
    for mt, leagues in agg.items():
        gb = leagues.get(GLOBAL_KEY, {})
        n = sum(b["samples"] for b in gb.values())
        if n < 30:
            continue
        h = sum(b["hits"] for b in gb.values())
        rate = (h / n) * 100
        if rate < 45.0:
            underperforming.append(mt)

    return {
        "rows": rows,
        "team_rows": team_rows,
        "high_delta": high_delta,
        "very_high_delta": very_high_delta,
        "high_delta_pairs": high_delta_pairs,
        "underperforming_pairs": underperforming_pairs,
        "underperforming": underperforming,
        "markets_tracked": len(agg),
        "leagues_tracked": len({lg for m in agg.values() for lg in m if lg != GLOBAL_KEY}),
        "teams_tracked": len(team_agg),
    }


_INSERT_BATCH = 3000


FETCH_YIELD_EVERY = 500


async def _insert_in_batches(coll, rows, batch: int = _INSERT_BATCH) -> None:
    """``insert_many`` in slices, yielding to the event loop between
    slices.  One 190k-row call encodes the whole list to BSON in a
    single go and starves ``/health`` and the companion sockets."""
    for i in range(0, len(rows), batch):
        await coll.insert_many(rows[i:i + batch])
        await asyncio.sleep(0)


_DELETE_BATCH = 3000


async def _clear_in_batches(coll, batch: int = _DELETE_BATCH) -> None:
    """Delete all docs in slices instead of one ``delete_many({})`` call.

    A single ``delete_many({})`` over 50k-120k rows is one uninterrupted
    Mongo round-trip with no yield point, same failure mode as the old
    unbatched insert -- it stalls the event loop long enough to drop
    ``/health`` and the companion websocket RPCs mid-rebuild."""
    while True:
        ids = [d["_id"] async for d in coll.find({}, {"_id": 1}).limit(batch)]
        if not ids:
            break
        await coll.delete_many({"_id": {"$in": ids}})
        await asyncio.sleep(0)


async def rebuild_calibration_table(db) -> Dict:
    """
    Walk db.prediction_results and rebuild db.market_calibration with rows for
    every (market_type, league_name, bucket) and one (market_type, _GLOBAL_, bucket)
    fallback row per market.

    Iter 42 — also rebuilds db.team_market_calibration with rows per
    (team_norm, market_type) plus a (team_norm, _ANY_) cross-market row.

    Iter 56 (Per-team calibration v2): each settled outcome is weighted
    by recency.

    2026-11 reliability — all CPU-heavy aggregation runs in
    ``asyncio.to_thread`` so the main event loop stays responsive to
    ``/health`` and other requests while the rebuild processes
    hundreds of thousands of settled predictions.
    """
    from datetime import datetime, timezone, timedelta
    import asyncio

    t0 = time.time()
    logger.info(
        f"[cal-rebuild] BEGIN at {datetime.now(timezone.utc).isoformat()} "
        f"— offloading aggregation to worker thread"
    )

    from market_settings import get_disabled_markets
    disabled_markets = await get_disabled_markets(db, "classic")

    now_dt = datetime.now(timezone.utc)
    cutoff_30d = now_dt - timedelta(days=30)
    cutoff_90d = now_dt - timedelta(days=90)

    # Phase 1 — async fetch of all docs (Mongo I/O stays on the loop).
    # A tight ``async for`` with no await between appends can still
    # starve ``/health`` and the companion socket across ~80k+ docs,
    # even though Motor yields on each network round-trip — so yield
    # explicitly every FETCH_YIELD_EVERY docs too (same idea as
    # _insert_in_batches below).
    docs: List[Dict] = []
    async for doc in db.prediction_results.find(
        {"results": {"$exists": True}, "origin": {"$ne": "historical_backfill"}},
        {"_id": 0},
    ):
        docs.append(doc)
        if len(docs) % FETCH_YIELD_EVERY == 0:
            await asyncio.sleep(0)
    fetch_ms = int((time.time() - t0) * 1000)
    logger.info(
        f"[cal-rebuild] fetched {len(docs)} docs in {fetch_ms} ms — "
        f"starting sync aggregation via asyncio.to_thread"
    )

    # Phase 2 — heavy aggregation in a worker thread, chunked.
    #
    # A single asyncio.to_thread() call over the whole doc set still
    # starved /health and the companion websocket (ticket 340196):
    # this container's CPU quota (~1.7 cores) means the worker thread
    # and the event-loop thread compete for real CPU time while the
    # thread runs, regardless of it technically being "off the loop".
    # Chunking + an explicit yield between chunks gives the loop real
    # turns throughout instead of only before/after the whole rebuild.
    _AGG_CHUNK = 2000
    agg_t0 = time.time()
    agg: Dict[str, Dict[str, Dict[int, Dict]]] = {}
    team_agg: Dict[str, Dict[str, Dict]] = {}
    disabled_set = set(disabled_markets)
    cutoff_30d_iso = cutoff_30d.isoformat()
    cutoff_90d_iso = cutoff_90d.isoformat()
    for i in range(0, len(docs), _AGG_CHUNK):
        await asyncio.to_thread(
            _accumulate_calibration_chunk,
            docs[i:i + _AGG_CHUNK],
            disabled_set,
            cutoff_30d_iso,
            cutoff_90d_iso,
            agg,
            team_agg,
        )
        await asyncio.sleep(0)
    out = await asyncio.to_thread(_finalize_calibration_aggregation, agg, team_agg)
    agg_ms = int((time.time() - agg_t0) * 1000)
    rows = out["rows"]
    team_rows = out["team_rows"]
    high_delta = out["high_delta"]
    very_high_delta = out["very_high_delta"]
    high_delta_pairs = out["high_delta_pairs"]
    underperforming_pairs = out["underperforming_pairs"]
    underperforming = out["underperforming"]
    logger.info(
        f"[cal-rebuild] aggregation finished in {agg_ms} ms — "
        f"writing {len(rows)} market rows + {len(team_rows)} team rows"
    )

    # Phase 3 — async writes.
    await _clear_in_batches(db.market_calibration)
    if rows:
        await _insert_in_batches(db.market_calibration, rows)

    await _clear_in_batches(db.team_market_calibration)
    if team_rows:
        await _insert_in_batches(db.team_market_calibration, team_rows)
        # Index already exists after the first rebuild; recreating it on
        # every cycle was another unyielding blocking call over 100k+
        # rows. Only (re)build it the first time it's missing.
        try:
            existing = await db.team_market_calibration.index_information()
            if "team_norm_1_market_type_1" not in existing:
                await db.team_market_calibration.create_index([
                    ("team_norm", 1), ("market_type", 1)
                ])
        except Exception:
            pass

    set_high_delta_markets(high_delta)
    set_very_high_delta_markets(very_high_delta)
    set_high_delta_pairs(high_delta_pairs)
    set_underperforming_pairs(underperforming_pairs)

    await db.calibration_meta.update_one(
        {"_id": "latest"},
        {"$set": {
            "high_delta_markets": high_delta,
            "very_high_delta_markets": very_high_delta,
            "underperforming_markets": underperforming,
            "high_delta_pairs": [list(p) for p in high_delta_pairs],
            "underperforming_pairs": [list(p) for p in underperforming_pairs],
            "rebuilt_at": now_dt.isoformat(),
        }},
        upsert=True,
    )

    total_ms = int((time.time() - t0) * 1000)
    logger.info(
        f"[cal-rebuild] END at {datetime.now(timezone.utc).isoformat()} "
        f"— total {total_ms} ms (fetch {fetch_ms} ms, "
        f"aggregate-off-loop {agg_ms} ms)"
    )

    return {
        "rows_written": len(rows),
        "team_rows_written": len(team_rows),
        "markets_tracked": out["markets_tracked"],
        "leagues_tracked": out["leagues_tracked"],
        "teams_tracked": out["teams_tracked"],
        "high_delta_markets": high_delta,
        "very_high_delta_markets": very_high_delta,
        "underperforming_markets": underperforming,
        "high_delta_pairs_count": len(high_delta_pairs),
        "underperforming_pairs_count": len(underperforming_pairs),
        "elapsed_ms": total_ms,
        "fetch_ms": fetch_ms,
        "aggregate_off_loop_ms": agg_ms,
    }


async def load_calibration_meta(db) -> Dict:
    """Load the latest meta blob — high-delta + underperforming market
    lists — and re-prime the in-memory `_HIGH_DELTA_MARKETS` set.  Call
    this at FastAPI startup so behaviour is consistent across reloads.

    Iter 206 — Unions the Quantum-specific high-delta markets (from
    `db.quantum_calibration_meta`) into the same in-memory set so both
    engines benefit from each other's mis-calibration detection.
    """
    doc = await db.calibration_meta.find_one({"_id": "latest"}) or {}
    classic_hd = set(doc.get("high_delta_markets") or [])
    classic_vhd = set(doc.get("very_high_delta_markets") or [])
    # Pull Quantum's detected sets and union.
    qdoc = await db.quantum_calibration_meta.find_one({"_id": "latest"}) or {}
    q_hd = set(qdoc.get("high_delta_markets") or [])
    q_vhd = set(qdoc.get("very_high_delta_markets") or [])
    set_high_delta_markets(sorted(classic_hd | q_hd))
    set_very_high_delta_markets(sorted(classic_vhd | q_vhd))
    set_high_delta_pairs([tuple(p) for p in (doc.get("high_delta_pairs") or [])])
    set_underperforming_pairs([tuple(p) for p in (doc.get("underperforming_pairs") or [])])
    return {
        "high_delta_markets": sorted(classic_hd | q_hd),
        "very_high_delta_markets": sorted(classic_vhd | q_vhd),
        "underperforming_markets": doc.get("underperforming_markets") or [],
        "high_delta_pairs": doc.get("high_delta_pairs") or [],
        "underperforming_pairs": doc.get("underperforming_pairs") or [],
        "rebuilt_at": doc.get("rebuilt_at"),
    }

