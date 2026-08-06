"""
Precision Engine Backtest (Iter 93)
===================================

Walks settled fixtures from `prediction_results` over the last N days,
applies `precision_engine.apply_precision` to each home-favouring 1X2
prediction, and compares calibration vs the un-adjusted (base) model.

Two metrics:
- **Brier score** (lower = better) — mean (predicted_prob - outcome)²
- **Log-loss** (lower = better) — -mean(y log p + (1-y) log(1-p))

We also report bucket calibration: for predictions in the 70-79%
band, what % actually hit?

If precision-adjusted Brier < base Brier (and log-loss confirms),
the engine is sharpening calibration on real data and we can wire
it into the live prediction flow.

Hit endpoint: `GET /api/admin/precision/backtest?days=30`

Output:
    {
      "n": 248,
      "n_adjusted": 47,           # subset where team history was recoverable
      "base":      { "brier": 0.231, "log_loss": 0.652 },
      "adjusted":  { "brier": 0.218, "log_loss": 0.624 },
      "delta":     { "brier_delta": -0.013, "log_loss_delta": -0.028,
                     "verdict": "precision sharpens calibration" },
      "buckets":   [...],
      "by_market": [...],
      "data_source_note": "..."
    }

Data sources (hierarchy):
1. `prediction_results` (310+ rows over last ~7 days) — ground truth: confidence + outcome.
2. `compiled_predictions` joined by fixture_id — recovers team IDs.
3. API-Football `/fixtures?team={id}&last=10` — recovers team match history
   for the precision adjustment (capped to a small sample so quota stays sane).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

API_FOOTBALL_HOST = "v3.football.api-sports.io"
API_BASE_URL = f"https://{API_FOOTBALL_HOST}"

# ---------------------------------------------------------------------------
# Market classification — which market_types we score in the backtest
HOME_FAVOURING_PREDICTIONS = {
    "home win", "home wins", "home", "1",
    "home win (draw refunded)",
    "home win or draw",
}
AWAY_FAVOURING_PREDICTIONS = {
    "away win", "away wins", "away", "2",
    "away win (draw refunded)",
    "away win or draw",
}


def _bucketize(p: float) -> str:
    if p < 0.50:
        return "<50"
    if p < 0.60:
        return "50-59"
    if p < 0.70:
        return "60-69"
    if p < 0.80:
        return "70-79"
    if p < 0.90:
        return "80-89"
    return "90+"


def _is_1x2_market(market_type: str) -> bool:
    mt = (market_type or "").lower()
    return ("1x2" in mt or "match result" in mt or "match winner" in mt
            or "draw no bet" in mt or "dnb" in mt or "double chance" in mt)


# ---------------------------------------------------------------------------
# Team-history recovery — joins compiled_predictions + API-Football
async def _recover_team_ids(db, fid_list: List[int]) -> Dict[int, Dict[str, Any]]:
    """For a batch of fixture_ids, find {home_id, away_id, kickoff_ts} where
    available from `compiled_predictions`. Returns {fid: {...}}."""
    out: Dict[int, Dict[str, Any]] = {}
    async for c in db.compiled_predictions.find(
        {"predictions.match.fixture_id": {"$in": fid_list}},
        {"_id": 0, "predictions": 1},
    ):
        for p in (c.get("predictions") or []):
            m = p.get("match") or {}
            fid = m.get("fixture_id")
            if not fid or fid in out:
                continue
            home = (m.get("home_team") or {}).get("id")
            away = (m.get("away_team") or {}).get("id")
            ts = m.get("timestamp")
            if home and away and ts:
                out[fid] = {"home_id": home, "away_id": away, "fixture_ts": ts}
    return out


def _fetch_fixture_meta_sync(api_key: str, fid: int) -> Optional[Dict]:
    """Sync upstream call wrapped via asyncio.to_thread by caller."""
    import requests
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-rapidapi-key": api_key, "x-rapidapi-host": API_FOOTBALL_HOST},
            params={"id": fid},
            timeout=8,
        )
        if r.status_code != 200:
            return None
        items = (r.json() or {}).get("response") or []
        if not items:
            return None
        f = items[0]
        return {
            "home_id": ((f.get("teams") or {}).get("home") or {}).get("id"),
            "away_id": ((f.get("teams") or {}).get("away") or {}).get("id"),
            "fixture_ts": ((f.get("fixture") or {}).get("timestamp")),
        }
    except Exception as e:
        logger.debug(f"fetch_fixture_meta {fid} failed: {e}")
        return None


def _fetch_team_history_sync(api_key: str, team_id: int, before_ts: float, n: int = 10) -> List[Dict]:
    """Returns up to `n` finished matches for `team_id`, most recent first,
    in the precision-engine history shape."""
    import requests
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-rapidapi-key": api_key, "x-rapidapi-host": API_FOOTBALL_HOST},
            params={"team": team_id, "last": max(n, 15)},
            timeout=8,
        )
        if r.status_code != 200:
            return []
        items = (r.json() or {}).get("response") or []
        out: List[Dict] = []
        for it in items:
            fx = it.get("fixture") or {}
            ts = fx.get("timestamp")
            status = (fx.get("status") or {}).get("short")
            if status not in ("FT", "AET", "PEN"):
                continue
            if ts is None or ts >= before_ts:
                continue
            teams = it.get("teams") or {}
            goals = it.get("goals") or {}
            hg = goals.get("home")
            ag = goals.get("away")
            if hg is None or ag is None:
                continue
            home_t = (teams.get("home") or {})
            is_home = home_t.get("id") == team_id
            gf = hg if is_home else ag
            ga = ag if is_home else hg
            result = "W" if gf > ga else ("L" if gf < ga else "D")
            out.append({
                "result": result,
                "goals_for": gf,
                "goals_against": ga,
                "venue": "home" if is_home else "away",
                "timestamp": ts,
                "opponent_elo": None,
            })
        out.sort(key=lambda x: -(x.get("timestamp") or 0))
        return out[:n]
    except Exception as e:
        logger.debug(f"fetch_team_history {team_id} failed: {e}")
        return []


# ---------------------------------------------------------------------------
async def run_precision_backtest(
    db,
    days: int = 30,
    limit: int = 500,
    adjusted_sample_cap: int = 60,
) -> Dict[str, Any]:
    """
    Walk settled `prediction_results` from the last `days` days. For
    every gradable home-favouring 1X2 market, accumulate base Brier /
    log-loss against the actual outcome. For a sample (capped at
    `adjusted_sample_cap` fixtures) where team history can be recovered,
    also compute the precision-adjusted Brier / log-loss and compare.
    """
    from precision_engine import apply_precision

    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    # Pull settled results in the window
    settled: List[Dict] = []
    cur = db.prediction_results.find(
        {"settled_at": {"$gte": cutoff_iso}},
        {"_id": 0},
    ).sort("settled_at", -1).limit(limit)
    async for d in cur:
        settled.append(d)

    if not settled:
        return {"n": 0, "message": f"no settled prediction_results in last {days} days"}

    api_key = os.environ.get("RAPIDAPI_KEY", "")

    # Phase 1 — base metrics over EVERY gradable market
    base_brier_sum = 0.0
    base_ll_sum = 0.0
    base_n = 0
    bucket_base: Dict[str, Dict[str, int]] = defaultdict(lambda: {"n": 0, "won": 0})
    market_stats: Dict[str, Dict[str, float]] = defaultdict(
        lambda: {"n": 0, "won": 0, "brier_sum": 0.0, "ll_sum": 0.0}
    )

    # Track which fixtures we want to attempt precision on (1X2, home-favouring,
    # gradable). Cap to `adjusted_sample_cap` distinct fixtures.
    candidate_fixtures: List[Dict] = []
    seen_cand_fids = set()

    for d in settled:
        fid = d.get("fixture_id")
        actual_score = d.get("actual_score") or {}
        home_g = actual_score.get("home")
        away_g = actual_score.get("away")
        match_outcome_home = (
            "home" if (home_g is not None and away_g is not None and home_g > away_g)
            else ("away" if (home_g is not None and away_g is not None and home_g < away_g)
                  else ("draw" if home_g is not None else None))
        )

        for r in (d.get("results") or []):
            outcome = r.get("outcome")
            if outcome is None:
                continue  # not gradable (e.g. corners/cards w/o stats)
            conf = r.get("confidence")
            if conf is None:
                continue
            try:
                p = float(conf) / 100.0
            except Exception:
                continue
            p = max(min(p, 0.98), 0.02)
            y = 1 if bool(outcome) else 0
            mt = r.get("market_type") or "Unknown"

            base_brier_sum += (p - y) ** 2
            eps = 1e-9
            base_ll_sum += -(y * math.log(max(p, eps)) + (1 - y) * math.log(max(1 - p, eps)))
            base_n += 1
            bb = bucket_base[_bucketize(p)]
            bb["n"] += 1
            bb["won"] += y
            ms = market_stats[mt]
            ms["n"] += 1
            ms["won"] += y
            ms["brier_sum"] += (p - y) ** 2
            ms["ll_sum"] += -(y * math.log(max(p, eps)) + (1 - y) * math.log(max(1 - p, eps)))

            # Earmark home-favouring 1X2-style picks for precision adjustment
            pred_text = (r.get("prediction") or "").strip().lower()
            if (
                _is_1x2_market(mt)
                and pred_text in HOME_FAVOURING_PREDICTIONS
                and match_outcome_home is not None
                and fid is not None
                and fid not in seen_cand_fids
                and len(candidate_fixtures) < adjusted_sample_cap
            ):
                candidate_fixtures.append({
                    "fid": fid,
                    "p": p,
                    "y": 1 if match_outcome_home == "home" else 0,
                    "mt": mt,
                    "settled_at": d.get("settled_at"),
                })
                seen_cand_fids.add(fid)

    if base_n == 0:
        return {"n": 0, "message": "no gradable settled markets in window"}

    # Phase 2 — recover team IDs (compiled_predictions first, then API)
    fid_list = [c["fid"] for c in candidate_fixtures]
    recovered = await _recover_team_ids(db, fid_list) if fid_list else {}
    missing = [f for f in fid_list if f not in recovered]

    # API recovery for the rest (bounded concurrency)
    if missing and api_key:
        sem = asyncio.Semaphore(4)

        async def _grab(fid: int):
            async with sem:
                meta = await asyncio.to_thread(_fetch_fixture_meta_sync, api_key, fid)
                if meta and meta.get("home_id") and meta.get("away_id"):
                    recovered[fid] = meta

        await asyncio.gather(*(_grab(f) for f in missing))

    # Phase 3 — fetch team history for recovered fixtures, apply precision,
    # accumulate adjusted metrics
    adj_brier_sum = 0.0
    adj_ll_sum = 0.0
    base_paired_brier_sum = 0.0
    base_paired_ll_sum = 0.0
    n_adj = 0
    bucket_adj: Dict[str, Dict[str, int]] = defaultdict(lambda: {"n": 0, "won": 0})

    history_cache: Dict[int, List[Dict]] = {}

    if api_key:
        sem = asyncio.Semaphore(4)

        async def _team_hist(team_id: int, before_ts: float) -> List[Dict]:
            cache_key = (team_id, int(before_ts // 86400))
            if cache_key in history_cache:
                return history_cache[cache_key]
            async with sem:
                hist = await asyncio.to_thread(_fetch_team_history_sync, api_key, team_id, before_ts, 10)
            history_cache[cache_key] = hist
            return hist

        for c in candidate_fixtures:
            fid = c["fid"]
            meta = recovered.get(fid)
            if not meta:
                continue
            ts = meta["fixture_ts"]
            home_hist, away_hist = await asyncio.gather(
                _team_hist(meta["home_id"], ts),
                _team_hist(meta["away_id"], ts),
            )
            if not home_hist or not away_hist:
                continue

            base_p = c["p"]
            y = c["y"]
            adj = apply_precision(
                base_probability=base_p,
                home_history=home_hist,
                away_history=away_hist,
                home_last_match_ts=home_hist[0].get("timestamp"),
                away_last_match_ts=away_hist[0].get("timestamp"),
                fixture_ts=ts,
            )
            adj_p = adj["adjusted_probability"]
            eps = 1e-9
            adj_brier_sum += (adj_p - y) ** 2
            adj_ll_sum += -(y * math.log(max(adj_p, eps)) + (1 - y) * math.log(max(1 - adj_p, eps)))
            base_paired_brier_sum += (base_p - y) ** 2
            base_paired_ll_sum += -(y * math.log(max(base_p, eps)) + (1 - y) * math.log(max(1 - base_p, eps)))
            ba = bucket_adj[_bucketize(adj_p)]
            ba["n"] += 1
            ba["won"] += y
            n_adj += 1

    # Build response
    base_metrics = {
        "n": base_n,
        "brier": round(base_brier_sum / base_n, 4),
        "log_loss": round(base_ll_sum / base_n, 4),
    }

    by_market = []
    for mt, ms in sorted(market_stats.items(), key=lambda kv: -kv[1]["n"]):
        if ms["n"] == 0:
            continue
        by_market.append({
            "market_type": mt,
            "n": ms["n"],
            "hits": ms["won"],
            "hit_rate_pct": round(ms["won"] / ms["n"] * 100, 1),
            "brier": round(ms["brier_sum"] / ms["n"], 4),
            "log_loss": round(ms["ll_sum"] / ms["n"], 4),
        })

    def _bucket_rows(d):
        out = []
        for k in ["<50", "50-59", "60-69", "70-79", "80-89", "90+"]:
            x = d.get(k, {"n": 0, "won": 0})
            hr = round(x["won"] / x["n"] * 100, 1) if x["n"] else None
            out.append({"bucket_pct": k, "n": x["n"], "won": x["won"], "actual_hit_rate_pct": hr})
        return out

    response = {
        "days": days,
        "n": base_n,
        "settled_fixtures": len(settled),
        "base": base_metrics,
        "buckets_base": _bucket_rows(bucket_base),
        "by_market": by_market,
        "data_source_note": (
            "Base metrics computed over ALL gradable markets in `prediction_results` "
            f"for the last {days} days. Adjusted metrics computed only for "
            f"home-favouring 1X2 picks where team history was recoverable "
            f"(via compiled_predictions join + API-Football fallback)."
        ),
    }

    if n_adj > 0:
        adj_metrics = {
            "n": n_adj,
            "brier": round(adj_brier_sum / n_adj, 4),
            "log_loss": round(adj_ll_sum / n_adj, 4),
        }
        # Paired baseline (same n, same fixtures) — fair comparison
        base_paired = {
            "n": n_adj,
            "brier": round(base_paired_brier_sum / n_adj, 4),
            "log_loss": round(base_paired_ll_sum / n_adj, 4),
        }
        brier_delta = adj_metrics["brier"] - base_paired["brier"]
        ll_delta = adj_metrics["log_loss"] - base_paired["log_loss"]
        if brier_delta < -0.005 and ll_delta < -0.01:
            verdict = "precision sharpens calibration — recommend wiring into live"
        elif brier_delta < -0.001:
            verdict = "marginal improvement — useful but not decisive"
        elif brier_delta > 0.005:
            verdict = "precision regresses calibration — DO NOT auto-apply"
        else:
            verdict = "neutral — no measurable improvement"
        response["adjusted"] = adj_metrics
        response["base_paired"] = base_paired
        response["delta"] = {
            "brier_delta": round(brier_delta, 4),
            "log_loss_delta": round(ll_delta, 4),
            "verdict": verdict,
        }
        response["buckets_adjusted"] = _bucket_rows(bucket_adj)
        response["adjusted_sample_size"] = n_adj
    else:
        response["adjusted"] = None
        response["delta"] = {
            "verdict": (
                "no team history recoverable for any candidate fixture — "
                "precision adjustment not evaluated. Run when more "
                "compiled_predictions have aged into prediction_results, "
                "or ensure RAPIDAPI_KEY is valid for the fallback fetch."
            ),
        }

    return response


# ---------------------------------------------------------------------------
# CLI entry — `python precision_backtest.py [--days 30] [--limit 500]`
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import argparse
    import json
    import sys
    from pathlib import Path

    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).parent / ".env")
    except Exception:
        pass

    from motor.motor_asyncio import AsyncIOMotorClient

    parser = argparse.ArgumentParser(description="Backtest precision_engine vs settled outcomes")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--sample", type=int, default=60,
                        help="Max fixtures to fetch team history for (capped to keep API quota sane)")
    args = parser.parse_args()

    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        print("ERROR: MONGO_URL / DB_NAME missing from env", file=sys.stderr)
        sys.exit(1)

    async def _main():
        client = AsyncIOMotorClient(mongo_url)
        _db = client[db_name]
        try:
            result = await run_precision_backtest(
                _db, days=args.days, limit=args.limit,
                adjusted_sample_cap=args.sample,
            )
            print(json.dumps(result, indent=2, default=str))
        finally:
            client.close()

    asyncio.run(_main())
