"""Parallel-run hook — for every match that has a classic prediction,
ALSO produce a Quantum prediction and store it side-by-side in
`db.quantum_predictions`.

Triggered:
  1. As an admin endpoint `POST /api/admin/engines/quantum/batch-run`
  2. As a cron task every 30 minutes (`quantum-batch-run@every-30m`)

Respects the engine config: skipped when `engines.quantum=false` and
samples a fraction of fixtures when `parallel_sample_rate < 1.0`.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

logger = logging.getLogger(__name__)


async def parallel_run_for_date(
    db,
    date_iso: str,
    *,
    max_fixtures: int = 400,
    force: bool = False,
) -> Dict[str, Any]:
    """Run the Quantum engine on every fixture scheduled for `date_iso`
    (UTC).  Returns a summary.  Idempotent — if a fixture already has a
    quantum_predictions doc generated less than 6h ago, it's skipped.
    """
    from quantum_engine import predict_match
    from quantum_engine.predictor import predict_match_halftime
    from quantum_engine.engine_config import get_engine_config, is_engine_enabled, should_run_quantum

    cfg = await get_engine_config(db)
    if not is_engine_enabled(cfg, "quantum") and not force:
        return {"skipped": "quantum_disabled"}

    # Find matches for the date that have a classic prediction (otherwise
    # the comparison can't happen).
    day_start = datetime.fromisoformat(date_iso + "T00:00:00+00:00")
    day_end = day_start + timedelta(days=1)
    ts_low = int(day_start.timestamp())
    ts_high = int(day_end.timestamp())

    matches: List[Dict[str, Any]] = []
    async for m in db.matches.find(
        {"timestamp": {"$gte": ts_low, "$lt": ts_high}},
        {"_id": 0, "fixture_id": 1, "home_team": 1, "away_team": 1,
         "league": 1, "status": 1, "date": 1},
    ).limit(max_fixtures):
        if m.get("status") in ("FT", "CANC", "PST", "ABD", "AWD"):
            # Already-decided or cancelled — skip
            continue
        matches.append(m)

    if not matches:
        return {"date": date_iso, "n_matches": 0, "processed": 0, "skipped_existing": 0}

    # Bulk filter: which fixtures already have a recent quantum prediction?
    fids = [int(m["fixture_id"]) for m in matches if m.get("fixture_id") is not None]
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    existing_recent: set = set()
    async for q in db.quantum_predictions.find(
        {"fixture_id": {"$in": fids}, "generated_at": {"$gte": recent_cutoff}},
        {"_id": 0, "fixture_id": 1},
    ):
        existing_recent.add(int(q["fixture_id"]))

    processed = 0
    skipped_existing = 0
    skipped_sample = 0
    failed = 0
    started = datetime.now(timezone.utc)

    for m in matches:
        fid = int(m["fixture_id"])
        if fid in existing_recent and not force:
            skipped_existing += 1
            continue
        if not force and not await should_run_quantum(db):
            skipped_sample += 1
            continue
        # Need at least a classic prediction to compare against
        classic = await db.predictions.find_one({"fixture_id": fid}, {"_id": 0, "fixture_id": 1})
        if not classic:
            continue
        try:
            result = await predict_match(
                db,
                home_team_id=(m.get("home_team") or {}).get("id"),
                away_team_id=(m.get("away_team") or {}).get("id"),
                home_team_name=(m.get("home_team") or {}).get("name") or "Home",
                away_team_name=(m.get("away_team") or {}).get("name") or "Away",
                league_id=(m.get("league") or {}).get("id"),
                league_name=(m.get("league") or {}).get("name") or "",
                upcoming_kickoff_iso=m.get("date"),
            )
            # Iter 145bh — Also run the HT specialist sub-engine so
            # halftime panels (HT betslip, daily double HT legs,
            # schedule HT markets) can render Quantum's HT pick
            # side-by-side with Classic's HT pick.
            try:
                ht_result = await predict_match_halftime(
                    db,
                    home_elo=1500.0,  # reuse default; HT engine doesn't need precise Elo
                    away_elo=1500.0,
                    league_name=(m.get("league") or {}).get("name") or "",
                    league_id=(m.get("league") or {}).get("id"),
                )
                ht_markets = list(ht_result.get("markets") or [])
                # Iter 145bl — Apply auto-learning + Kelly to HT markets
                # using team context from the fixture (HT predictor doesn't
                # know the team names so we calibrate AFTER the merge).
                if ht_markets:
                    try:
                        from quantum_engine.auto_learn import apply_quantum_calibration
                        # Stamp team/league on HT markets so calibration
                        # can resolve team-bias rows.
                        for mk in ht_markets:
                            mk["home_team"] = (m.get("home_team") or {}).get("name") or ""
                            mk["away_team"] = (m.get("away_team") or {}).get("name") or ""
                            mk["league_name"] = (m.get("league") or {}).get("name") or ""
                            mk["league_id"] = (m.get("league") or {}).get("id")
                        await apply_quantum_calibration(
                            db, ht_markets,
                            home_team_name=(m.get("home_team") or {}).get("name"),
                            away_team_name=(m.get("away_team") or {}).get("name"),
                            league_name=(m.get("league") or {}).get("name") or "",
                        )
                    except Exception as _hcal:
                        logger.debug("[quantum-batch] fid=%s HT calibration skipped: %s", fid, _hcal)
                # Merge FT markets (already calibrated inside predict_match)
                # with calibrated HT markets.
                result["markets"] = list(result.get("markets") or []) + ht_markets
                result.setdefault("meta", {})["ht_meta"] = ht_result.get("meta")
            except Exception as _ht_e:
                logger.warning("[quantum-batch] fid=%s HT failed: %s", fid, _ht_e)
            await db.quantum_predictions.update_one(
                {"fixture_id": fid},
                {"$set": {
                    "fixture_id": fid,
                    "home_team": (m.get("home_team") or {}).get("name"),
                    "away_team": (m.get("away_team") or {}).get("name"),
                    "league_id": (m.get("league") or {}).get("id"),
                    "league_name": (m.get("league") or {}).get("name"),
                    "markets": result["markets"],
                    "meta": result["meta"],
                    "kickoff": m.get("date"),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                }},
                upsert=True,
            )
            processed += 1
        except Exception as e:
            logger.warning("[quantum-batch] fid=%s failed: %s", fid, e)
            failed += 1

        # predict_match / predict_match_halftime / apply_quantum_calibration
        # are CPU-heavy under the hood (Wilson posterior, isotonic
        # interpolation, per-market Kelly sizing across every league
        # bucket) -- this loop ran 100+ matches back-to-back with no
        # yield point, and the event loop measurably stalled (>9s lag
        # observed in production) during a run, starving /health and the
        # companion websocket. Yield once per match, same pattern already
        # used in calibration.py's fetch/insert loops.
        await asyncio.sleep(0)

    duration = (datetime.now(timezone.utc) - started).total_seconds()
    summary = {
        "date": date_iso,
        "n_matches": len(matches),
        "processed": processed,
        "skipped_existing": skipped_existing,
        "skipped_sample": skipped_sample,
        "failed": failed,
        "duration_s": round(duration, 2),
    }
    logger.info("[quantum-batch] %s", summary)
    return summary


async def parallel_run_for_today(db, force: bool = False) -> Dict[str, Any]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return await parallel_run_for_date(db, today, force=force)


async def parallel_run_for_tomorrow(db, force: bool = False) -> Dict[str, Any]:
    tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    return await parallel_run_for_date(db, tomorrow, force=force)
