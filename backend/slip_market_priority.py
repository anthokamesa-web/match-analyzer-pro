"""
Iter 111 — Market-aware pick prioritisation for the daily curated slip.

Reads `db.market_calibration` (the rolling per-(market_type, league_name,
bucket) hit-rate table maintained by `accuracy_tracker.rebuild_calibration_table`)
and exposes two helpers used by the slip compiler:

  - `build_priority_table(db)` →  `{ league_name: { market_type: PriorityRow } }`
    where PriorityRow describes how well that market has performed in
    that league recently (samples, posterior lower bound, weighted hit
    rate, average raw confidence vs actual).  League keys are case-
    normalised (lowercased + stripped) so matching is robust.

  - `score_candidate(table, league_name, market_type, confidence)` →
    a numeric "selection score" (0-100) that the slip compiler uses
    instead of raw confidence when ranking legs.  The score blends the
    model's raw confidence with the empirical posterior hit rate for
    that (league, market, bucket) cell.  When we have a thick sample
    (n ≥ MIN_TRUSTWORTHY_SAMPLES) the posterior dominates; when we
    have nothing we fall back to raw confidence.

Selection priority intent (per user spec, May 2026):
    "Daily slips picks must be picked wisely in consideration of the
     best prediction market of that league based on accuracy data we
     already have."

Concretely, when two legs are both at 75% confidence but one is a
BTTS pick in a league where BTTS hits 80% of the time AND the other
is a Correct Score pick in a league where CS hits 25% of the time,
the BTTS leg now ranks ABOVE the CS leg — even before any human
caps / blocklists.

This module is read-only (queries an existing collection) so it is
safe to import from compile-time, request handlers, or cron jobs.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

GLOBAL_KEY = "_GLOBAL_"
BUCKET_WIDTH = 5
MIN_TRUSTWORTHY_SAMPLES = 8
# Below this posterior, a (league, market) pair is considered actively
# bad in that league and gets a hard penalty (still eligible to fill
# slots if nothing better, but pushed to the back of the queue).
LEAGUE_FLOOR_HIT_RATE = 45.0
# Maximum bonus / penalty applied on top of raw confidence (in points).
MAX_SHIFT = 18.0


def _norm_league(name: Optional[str]) -> str:
    if not name:
        return ""
    return str(name).strip().lower()


def _bucket_for(conf: float) -> int:
    """Mirror calibration.py's bucketing (5pp wide, floor)."""
    c = max(0.0, min(99.99, float(conf or 0)))
    return int(c // BUCKET_WIDTH) * BUCKET_WIDTH


async def build_priority_table(db) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """
    Aggregate `db.market_calibration` rows into a fast lookup:

        { league_norm: { market_type: { "by_bucket": {bucket: row},
                                        "overall": {"hit_rate", "samples"} } } }

    Returns an empty dict gracefully when the calibration collection is
    missing or empty — callers must treat that as "no priority data,
    fall back to raw confidence".
    """
    out: Dict[str, Dict[str, Dict[str, Any]]] = {}
    try:
        cursor = db.market_calibration.find({}, {"_id": 0})
    except Exception as e:  # pragma: no cover — defensive
        logger.warning(f"slip_market_priority: market_calibration query failed: {e}")
        return out

    async for r in cursor:
        # 2026-02 (per-league_id keying) — prefer ``league_id`` as the
        # table key so leagues sharing a name across countries don't
        # collide.  Fall back to the normalised name for legacy rows.
        lid = r.get("league_id")
        if lid and lid != GLOBAL_KEY:
            league = str(lid)
        else:
            league = _norm_league(r.get("league_name"))
        if not league:
            continue
        mt = (r.get("market_type") or "").strip()
        if not mt:
            continue
        bucket = int(r.get("bucket_low") or 0)
        slot = out.setdefault(league, {}).setdefault(
            mt, {"by_bucket": {}, "samples": 0, "hits": 0}
        )
        # Phase A3 — preserve ``None`` so a missing stat is not
        # indistinguishable from a genuine 0% hit rate.  Downstream
        # ``score_candidate`` explicitly handles both cases.
        def _opt_float(v):
            return None if v is None else float(v)
        slot["by_bucket"][bucket] = {
            "samples": int(r.get("samples") or 0),
            "hits": int(r.get("hits") or 0),
            "actual_hit_rate": _opt_float(r.get("actual_hit_rate")),
            "weighted_hit_rate": _opt_float(r.get("weighted_hit_rate")),
            "posterior_lower_hit_rate": _opt_float(r.get("posterior_lower_hit_rate")),
            "raw_avg_conf": float(r.get("raw_avg_conf") or 0.0),
        }
        slot["samples"] += int(r.get("samples") or 0)
        slot["hits"] += int(r.get("hits") or 0)

    # Roll up per (league, market) overall hit rate so the picker has a
    # single number to fall back to when the exact bucket is empty.
    for league_map in out.values():
        for mt_slot in league_map.values():
            n = mt_slot["samples"]
            mt_slot["overall_hit_rate"] = (
                round(mt_slot["hits"] / n * 100, 1) if n > 0 else None
            )
    return out


def _resolve_bucket_posterior(
    table: Dict[str, Dict[str, Dict[str, Any]]],
    league_norm: str,
    market_type: str,
    confidence: float,
) -> Optional[Dict[str, Any]]:
    """
    Find the calibration row that best describes a (league, market,
    bucket) cell.  Falls back to:
        1. exact league + exact bucket
        2. exact league + nearest bucket with samples
        3. global league + exact bucket
        4. None
    """
    bucket = _bucket_for(confidence)
    league_map = table.get(league_norm) or {}
    mt_slot = league_map.get(market_type)
    if mt_slot:
        row = mt_slot["by_bucket"].get(bucket)
        if row and row["samples"] >= MIN_TRUSTWORTHY_SAMPLES:
            return row
        # Nearest neighbour search (±1 bucket then ±2 buckets).
        for delta in (BUCKET_WIDTH, -BUCKET_WIDTH, 2 * BUCKET_WIDTH, -2 * BUCKET_WIDTH):
            r = mt_slot["by_bucket"].get(bucket + delta)
            if r and r["samples"] >= MIN_TRUSTWORTHY_SAMPLES:
                return r
    # Global league fallback.
    global_map = table.get(GLOBAL_KEY.lower()) or table.get(GLOBAL_KEY) or {}
    g_slot = global_map.get(market_type)
    if g_slot:
        row = g_slot["by_bucket"].get(bucket)
        if row and row["samples"] >= MIN_TRUSTWORTHY_SAMPLES:
            return row
    return None


def score_candidate(
    table: Dict[str, Dict[str, Dict[str, Any]]],
    league_name: Optional[str],
    market_type: Optional[str],
    confidence: float,
    league_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Compute a 0-100 selection score for one candidate.

    2026-02 — prefers ``league_id`` as the table key (so leagues with
    the same name across countries aren't merged).  Falls back to the
    normalised league name when ``league_id`` is not provided.

    Returns:
        {
          "score":          float,       # final ranking score (0-100)
          "raw_confidence": float,
          "league_edge":    float | None, # historical hit rate for this (league, market) — None when no data
          "samples":        int,
          "shift":          float,       # how many points were added/subtracted vs raw confidence
        }

    Behaviour:
      - With no calibration data: score = raw_confidence (no shift).
      - With data: blend raw_confidence with the posterior lower-bound
        hit rate, weighted by sample size (capped at MAX_SHIFT).
      - Bad markets in this league (posterior < LEAGUE_FLOOR_HIT_RATE)
        get a hard penalty so they sort to the back.
    """
    raw = float(confidence or 0)
    out = {
        "score": raw,
        "raw_confidence": raw,
        "league_edge": None,
        "samples": 0,
        "shift": 0.0,
    }
    if not market_type or (not league_name and league_id is None) or not table:
        return out
    key = str(league_id) if league_id is not None else _norm_league(league_name)
    row = _resolve_bucket_posterior(table, key, market_type, raw)
    if not row:
        # Fall back to the OVERALL (league, market) hit rate if we have
        # enough total samples — better than nothing for thin buckets.
        league_map = table.get(key) or {}
        mt_slot = league_map.get(market_type)
        if mt_slot and mt_slot["samples"] >= MIN_TRUSTWORTHY_SAMPLES:
            hr = mt_slot.get("overall_hit_rate")
            if hr is not None:
                out["league_edge"] = hr
                out["samples"] = mt_slot["samples"]
                # Soft pull toward overall hit rate (capped).
                shift = max(-MAX_SHIFT, min(MAX_SHIFT, (hr - raw) * 0.4))
                out["shift"] = round(shift, 2)
                out["score"] = round(raw + shift, 2)
                if hr < LEAGUE_FLOOR_HIT_RATE:
                    out["score"] = round(out["score"] - 10.0, 2)
        return out

    # Phase A3 — explicit None checks so a genuine ``0.0`` posterior
    # (a market that has literally failed every sampled bet) is NOT
    # silently replaced by a more favourable fallback value.  The old
    # ``or`` chain treated zero as missing, which hid real losers.
    posterior = row.get("posterior_lower_hit_rate")
    if posterior is None:
        posterior = row.get("weighted_hit_rate")
    if posterior is None:
        posterior = row.get("actual_hit_rate")
    if posterior is None:
        posterior = 0.0
    posterior = float(posterior)
    samples = int(row.get("samples") or 0)
    out["league_edge"] = posterior
    out["samples"] = samples
    # Weight: samples → more weight on history, capped at 0.6.
    weight = min(0.6, samples / 30.0)
    shift = max(-MAX_SHIFT, min(MAX_SHIFT, (posterior - raw) * weight))
    out["shift"] = round(shift, 2)
    final = raw + shift
    if posterior < LEAGUE_FLOOR_HIT_RATE:
        # Hard "this market in this league has been actively bad"
        # penalty — pushes the leg to the back of the queue but keeps
        # it eligible as a last-resort filler.
        final -= 12.0
    out["score"] = round(final, 2)
    return out


def best_market_for_league(
    table: Dict[str, Dict[str, Dict[str, Any]]],
    league_name: str,
    min_samples: int = MIN_TRUSTWORTHY_SAMPLES,
) -> Optional[Dict[str, Any]]:
    """
    Return the (market_type, overall_hit_rate, samples) tuple for the
    market that has historically performed best in this league.

    Used by analytical endpoints (e.g. "Why this pick?") — not on the
    hot path of slip compile.  Returns None when no league has any
    market with enough samples.
    """
    league_map = table.get(_norm_league(league_name)) or {}
    best = None
    for mt, slot in league_map.items():
        if slot["samples"] < min_samples:
            continue
        hr = slot.get("overall_hit_rate")
        if hr is None:
            continue
        if best is None or hr > best["hit_rate"]:
            best = {
                "market_type": mt,
                "hit_rate": hr,
                "samples": slot["samples"],
            }
    return best
