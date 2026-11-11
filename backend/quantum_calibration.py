"""Iter 145bj — Per-league calibration buckets for the Quantum engine.

Mirrors `calibration.rebuild_calibration_table` but reads from
`quantum_prediction_results` and writes to `quantum_market_calibration`.
The Classic table is untouched.

Schema (one row per (market_type, league_name, bucket_low)):
    {
        market_type, league_name, bucket_low, bucket_high,
        samples, hits,
        raw_avg_conf,                # mean of confidence in bucket
        actual_hit_rate,             # hits / samples * 100
        weighted_hit_rate,           # recency-weighted version
        posterior_lower_hit_rate,    # Wilson lower bound (n<30 protection)
        delta_pp,                    # actual - raw  (over/underconfidence)
    }
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List

from calibration import (
    GLOBAL_KEY,
    ANY_MARKET_KEY,
    BUCKET_WIDTH,
    _bucket_for,
    _norm_team,
    _posterior_hit_rate_pct,
)

logger = logging.getLogger(__name__)


async def rebuild_quantum_calibration_table(db) -> Dict:
    """Walk db.quantum_prediction_results and rebuild
    db.quantum_market_calibration with rows for every
    (market_type, league_name, bucket) plus a (market_type, _GLOBAL_, bucket)
    fallback row per market.

    Same recency weighting as Classic: <30d → 1.0, 30-90d → 0.7, >90d → 0.4.

    Iter 209d — markets disabled via `market_settings` (engine="quantum")
    are excluded from the table.
    """
    # Iter 209d — soft-off filter.
    from market_settings import get_disabled_markets
    disabled_markets = await get_disabled_markets(db, "quantum")

    now_dt = datetime.now(timezone.utc)
    cutoff_30d = now_dt - timedelta(days=30)
    cutoff_90d = now_dt - timedelta(days=90)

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

    # agg[market][league][bucket] -> aggregation cell
    agg: Dict[str, Dict[str, Dict[int, Dict]]] = {}
    # team_agg[team_norm][market_key] -> aggregation cell (Iter 145bl)
    team_agg: Dict[str, Dict[str, Dict]] = {}

    async for doc in db.quantum_prediction_results.find(
        {"results": {"$exists": True}}, {"_id": 0},
    ):
        settled_iso = doc.get("settled_at") or ""
        rw = _recency_weight(settled_iso)
        for r in doc.get("results", []) or []:
            outcome = r.get("outcome")
            if outcome is None:
                continue
            raw_mt = (r.get("market_type") or "Unknown").strip()
            # Iter 209d — skip markets disabled via admin toggle.
            if raw_mt in disabled_markets:
                continue
            # Iter 209 — direction-aware BTTS calibration (Quantum).
            from calibration import calibration_key as _cal_key
            mt = _cal_key(raw_mt, r.get("prediction"))
            # 2026-02 — key by league_id (as str); keep name+country
            # as display fields on each row.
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
                        "league_name": None, "country": None},
                )
                slot["samples"] += 1
                slot["hits"] += 1 if outcome else 0
                slot["raw_sum"] += float(conf)
                slot["w_samples"] += rw
                slot["w_hits"] += rw if outcome else 0
                if key != GLOBAL_KEY:
                    if slot["league_name"] is None:
                        slot["league_name"] = league_name_display
                    if slot["country"] is None and country_display:
                        slot["country"] = country_display
            # === Team aggregation (Iter 145bl) ===
            # Tally home + away team buckets for both this specific
            # market and an `_ANY_` aggregate so calibrate_confidence
            # can fall back when the team has too few samples on the
            # specific market.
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

    await db.quantum_market_calibration.delete_many({})
    if rows:
        await db.quantum_market_calibration.insert_many(rows)
        # Ensure index for fast lookups.
        try:
            await db.quantum_market_calibration.create_index([
                ("league_id", 1), ("market_type", 1), ("bucket_low", 1),
            ])
        except Exception:
            pass

    # === Team rows (Iter 145bl) ===
    team_rows: List[Dict] = []
    for tnorm, markets in team_agg.items():
        for market_key, s in markets.items():
            n = s["samples"]
            if n < 2:
                continue  # noise floor — matches Classic behaviour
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
    await db.quantum_team_market_calibration.delete_many({})
    if team_rows:
        await db.quantum_team_market_calibration.insert_many(team_rows)
        try:
            await db.quantum_team_market_calibration.create_index([
                ("team_norm", 1), ("market_type", 1),
            ])
        except Exception:
            pass

    # Iter 206 — Quantum high-delta detection.  Same logic as Classic
    # but reads from quantum_prediction_results.  The detected markets
    # are UNIONed into the shared in-memory high-delta sets so the
    # heavy 70/85 blend weight kicks in for Quantum predictions too.
    # Without this, Quantum BTTS/HT BTTS/HT O/U which are chronically
    # under-confident by 14-17pp keep displaying the raw 39-65% conf
    # values even though real hit rates are 56-79%.
    from calibration import (
        HIGH_DELTA_THRESHOLD_PP, VERY_HIGH_DELTA_THRESHOLD_PP,
        set_high_delta_markets, set_very_high_delta_markets,
        _HIGH_DELTA_MARKETS, _VERY_HIGH_DELTA_MARKETS,
    )
    q_high_delta: List[str] = []
    q_very_high_delta: List[str] = []
    for mt, leagues in agg.items():
        gb = leagues.get(GLOBAL_KEY, {})
        total_n = sum(b["samples"] for b in gb.values())
        if total_n < 30:
            continue
        total_hits = sum(b["hits"] for b in gb.values())
        total_raw = sum(b["raw_sum"] for b in gb.values())
        actual_pct = (total_hits / total_n) * 100
        raw_avg = total_raw / total_n
        delta = raw_avg - actual_pct
        if abs(delta) >= VERY_HIGH_DELTA_THRESHOLD_PP:
            q_very_high_delta.append(mt)
            q_high_delta.append(mt)
        elif abs(delta) >= HIGH_DELTA_THRESHOLD_PP:
            q_high_delta.append(mt)
    # Union with Classic's already-loaded sets so both engines benefit.
    set_high_delta_markets(sorted(set(_HIGH_DELTA_MARKETS) | set(q_high_delta)))
    set_very_high_delta_markets(
        sorted(set(_VERY_HIGH_DELTA_MARKETS) | set(q_very_high_delta))
    )

    # Persist on the quantum meta record so future startups can re-prime.
    try:
        await db.quantum_calibration_meta.update_one(
            {"_id": "latest"},
            {"$set": {
                "high_delta_markets": q_high_delta,
                "very_high_delta_markets": q_very_high_delta,
                "rebuilt_at": now_dt.isoformat(),
            }},
            upsert=True,
        )
    except Exception:
        pass

    summary = {
        "row_count": len(rows),
        "team_row_count": len(team_rows),
        "high_delta_markets": q_high_delta,
        "very_high_delta_markets": q_very_high_delta,
        "rebuilt_at": now_dt.isoformat(),
    }
    logger.info("[quantum-calibration] %s", summary)
    return summary
