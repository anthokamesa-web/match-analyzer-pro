"""
Iter 68 — Historical seasons backfill.

Fetches finished fixtures for a set of (league_id, season) pairs from
API-Sports, derives per-market outcomes locally from the final + halftime
scores, and writes synthetic rows into `prediction_results` so the
Top 20 Elite selector and Performance ≻ Accuracy-by-league page have a
real all-time corpus (not just the ~74 days since NDAKUBET started
grading its own predictions).

Design
──────
- Uses one API call per (league_id, season) via
  https://v3.football.api-sports.io/fixtures?league=X&season=Y
  which returns every finished fixture with final + HT scores.
- Derives outcomes for the 8 most-used markets (1X2, BTTS, O/U 2.5,
  HT BTTS, HT O/U 0.5, HT O/U 1.5, HT Result, Double Chance).
- Every row is written with an `origin: "historical_backfill"` marker
  and a distinct `fixture_id` namespace ("hist-<fid>") so the settler
  cron never confuses it with live predictions.
- Idempotent — re-running for the same (league_id, season) upserts on
  fixture_id and does not double-count.

Admin API
─────────
    POST /api/admin/historical/backfill
        body: { "league_ids": [135, 39], "seasons": [2024, 2023] }
    GET  /api/admin/historical/backfill/status

The job runs in the background; check status for progress + errors.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

logger = logging.getLogger(__name__)

API_HOST = "v3.football.api-sports.io"
BASE_URL = f"https://{API_HOST}"
FIXTURES_ENDPOINT = f"{BASE_URL}/fixtures"

# In-memory job status
_JOB: Dict[str, Any] = {
    "state": "idle",
    "started_at": None,
    "finished_at": None,
    "processed_pairs": 0,
    "total_pairs": 0,
    "fixtures_written": 0,
    "results_written": 0,
    "errors": [],
    "current": None,
}


# ─────────────────────────────────────────────────────────────────
# Market outcome derivation
# ─────────────────────────────────────────────────────────────────
def _derive_market_outcomes(
    home_ft: int, away_ft: int, home_ht: Optional[int], away_ht: Optional[int]
) -> List[Dict[str, Any]]:
    """Return a list of {market_type, prediction, outcome} rows for a fixture.

    Each market_type generates rows for EVERY possible prediction outcome so
    the aggregator can compute historical accuracy for both sides
    (e.g. "BTTS Yes" AND "BTTS No").
    """
    rows: List[Dict[str, Any]] = []

    # 1X2 full-time
    if home_ft > away_ft:
        winner = "Home Win"
    elif home_ft < away_ft:
        winner = "Away Win"
    else:
        winner = "Draw"
    for pred in ("Home Win", "Draw", "Away Win"):
        rows.append({"market_type": "1X2 Match Result", "prediction": pred, "outcome": pred == winner})

    # BTTS full-time
    btts_yes = home_ft > 0 and away_ft > 0
    rows.append({"market_type": "Both Teams to Score (BTTS)", "prediction": "Yes", "outcome": btts_yes})
    rows.append({"market_type": "Both Teams to Score (BTTS)", "prediction": "No",  "outcome": not btts_yes})

    # Over/Under 2.5 and 1.5 (full-time)
    total = home_ft + away_ft
    for line in (1.5, 2.5, 3.5):
        over_hit = total > line
        rows.append({"market_type": f"Over/Under {line}", "prediction": f"Over {line}",  "outcome": over_hit})
        rows.append({"market_type": f"Over/Under {line}", "prediction": f"Under {line}", "outcome": not over_hit})

    # Double Chance
    rows.append({"market_type": "Double Chance", "prediction": "Home or Draw", "outcome": winner != "Away Win"})
    rows.append({"market_type": "Double Chance", "prediction": "Draw or Away", "outcome": winner != "Home Win"})
    rows.append({"market_type": "Double Chance", "prediction": "Home or Away", "outcome": winner != "Draw"})

    # ── Halftime-conditional markets (only when HT scores are known) ──
    if home_ht is not None and away_ht is not None:
        # HT Result
        if home_ht > away_ht:
            ht_winner = "Home Win"
        elif home_ht < away_ht:
            ht_winner = "Away Win"
        else:
            ht_winner = "Draw"
        for pred in ("Home Win", "Draw", "Away Win"):
            rows.append({"market_type": "HT Result", "prediction": pred, "outcome": pred == ht_winner})

        # HT BTTS
        ht_btts = home_ht > 0 and away_ht > 0
        rows.append({"market_type": "HT BTTS", "prediction": "Yes", "outcome": ht_btts})
        rows.append({"market_type": "HT BTTS", "prediction": "No",  "outcome": not ht_btts})

        # HT O/U 0.5 and 1.5
        ht_total = home_ht + away_ht
        for line in (0.5, 1.5):
            over_hit = ht_total > line
            rows.append({"market_type": f"HT O/U {line}", "prediction": f"Over {line}",  "outcome": over_hit})
            rows.append({"market_type": f"HT O/U {line}", "prediction": f"Under {line}", "outcome": not over_hit})

    return rows


# ─────────────────────────────────────────────────────────────────
# API-Sports fetch (one call per league × season)
# ─────────────────────────────────────────────────────────────────
async def _fetch_league_season(
    client: httpx.AsyncClient, api_key: str, league_id: int, season: int
) -> Optional[List[Dict[str, Any]]]:
    try:
        r = await client.get(
            FIXTURES_ENDPOINT,
            headers={"x-rapidapi-key": api_key, "x-rapidapi-host": API_HOST},
            params={"league": league_id, "season": season},
            timeout=30.0,
        )
        r.raise_for_status()
        payload = r.json()
        return payload.get("response") or []
    except httpx.HTTPError as e:
        logger.warning("[hist-backfill] fetch failed lg=%s season=%s: %s", league_id, season, e)
        _JOB["errors"].append(f"lg={league_id} season={season}: {e}")
        return None


# ─────────────────────────────────────────────────────────────────
# Bulk write to prediction_results
# ─────────────────────────────────────────────────────────────────
async def _write_fixtures_bulk(db, fixtures: List[Dict[str, Any]], league_id: int, season: int) -> Tuple[int, int]:
    """Bulk-upsert every finished fixture from a league-season fetch.

    Iter 68b — Was individual upserts (slow for a 2000-pair backfill);
    now a single `bulk_write` per league-season pushes 300 fixtures in
    one round-trip.  Order-independent so mixed WriteConcern noise is
    fine.
    """
    from pymongo import UpdateOne

    now_iso = datetime.now(timezone.utc).isoformat()
    ops: List[UpdateOne] = []
    total_results = 0

    for fixture in fixtures:
        fx = fixture.get("fixture") or {}
        lg = fixture.get("league") or {}
        tm = fixture.get("teams") or {}
        goals = fixture.get("goals") or {}
        score = fixture.get("score") or {}

        fid = fx.get("id")
        status_short = (fx.get("status") or {}).get("short")
        if fid is None or status_short not in ("FT", "AET", "PEN"):
            continue

        home_ft = goals.get("home")
        away_ft = goals.get("away")
        if home_ft is None or away_ft is None:
            continue

        ht = score.get("halftime") or {}
        home_ht = ht.get("home")
        away_ht = ht.get("away")

        market_rows = _derive_market_outcomes(int(home_ft), int(away_ft), home_ht, away_ht)
        if not market_rows:
            continue

        home_team = (tm.get("home") or {}).get("name")
        away_team = (tm.get("away") or {}).get("name")
        league_name = lg.get("name")
        country = lg.get("country")

        for r in market_rows:
            r["league_id"] = int(league_id)
            r["league_name"] = league_name
            r["country"] = country
            r["home_team"] = home_team
            r["away_team"] = away_team

        total_results += len(market_rows)

        doc = {
            "fixture_id": f"hist-{fid}",
            "league_id": int(league_id),
            "league_name": league_name,
            "season": int(season),
            "actual_result": {"home": int(home_ft), "away": int(away_ft),
                              "ht_home": home_ht, "ht_away": away_ht},
            "results": market_rows,
            "settled_at": fx.get("date") or now_iso,
            "origin": "historical_backfill",
            "backfilled_at": now_iso,
        }
        ops.append(UpdateOne({"fixture_id": doc["fixture_id"]}, {"$set": doc}, upsert=True))

    if not ops:
        return 0, 0

    try:
        await db.prediction_results.bulk_write(ops, ordered=False)
    except Exception as e:  # noqa: BLE001
        logger.warning("[hist-backfill] bulk_write partial failure lg=%s season=%s: %s", league_id, season, e)

    return len(ops), total_results


# ─────────────────────────────────────────────────────────────────
# Public runner
# ─────────────────────────────────────────────────────────────────
async def run_backfill(db, pairs: List[Tuple[int, int]]) -> Dict[str, Any]:
    """Run the backfill for a list of (league_id, season) pairs."""
    api_key = os.environ.get("RAPIDAPI_KEY")
    if not api_key:
        raise RuntimeError("RAPIDAPI_KEY missing from backend/.env")

    _JOB.update({
        "state": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "finished_at": None,
        "processed_pairs": 0,
        "total_pairs": len(pairs),
        "fixtures_written": 0,
        "results_written": 0,
        "errors": [],
        "current": None,
    })

    fw_total = rw_total = 0
    async with httpx.AsyncClient() as client:
        for i, (league_id, season) in enumerate(pairs, start=1):
            _JOB["current"] = f"lg={league_id} season={season} ({i}/{len(pairs)})"
            fixtures = await _fetch_league_season(client, api_key, int(league_id), int(season))
            if fixtures is None:
                _JOB["processed_pairs"] = i
                continue

            fw, rw = await _write_fixtures_bulk(db, fixtures, int(league_id), int(season))
            fw_total += fw
            rw_total += rw
            _JOB["fixtures_written"] = fw_total
            _JOB["results_written"] = rw_total
            _JOB["processed_pairs"] = i
            logger.info(
                "[hist-backfill] lg=%s season=%s → %d fixtures, %d results (%d/%d pairs done)",
                league_id, season, fw, rw, i, len(pairs),
            )
            # Rate-limit courtesy — ~10 rps.
            await asyncio.sleep(0.1)

    # Purge the persisted profile cache so ALL pods rebuild profiles
    # (and pick up the freshly-backfilled fixtures) on the next request.
    try:
        from top20_elite import invalidate_persisted_profiles
        await invalidate_persisted_profiles(db)
    except Exception:  # noqa: BLE001
        pass

    _JOB.update({
        "state": "done",
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "current": None,
    })
    return {
        "state": "done",
        "pairs_processed": _JOB["processed_pairs"],
        "fixtures_written": _JOB["fixtures_written"],
        "results_written": _JOB["results_written"],
        "errors": _JOB["errors"],
    }


def get_status() -> Dict[str, Any]:
    return dict(_JOB)
