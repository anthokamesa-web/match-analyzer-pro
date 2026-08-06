"""Iter 145bi — Quantum Engine settler.

Mirrors `accuracy_tracker.update_results_for_finished_matches` but
operates on `db.quantum_predictions` and writes graded outcomes to
`db.quantum_prediction_results` (parallel collection — same schema
as the canonical `prediction_results`).

Idempotent: a second pass against an already-settled fixture is a
no-op, so this can be wired into the same 15-min cron as the
classic settler.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from accuracy_tracker import _evaluate_prediction, _fetch_fixture_events, _fetch_fixture_stats

logger = logging.getLogger(__name__)

TERMINAL = {"FT", "AET", "PEN"}
VOID = {"CANC", "PST", "ABD", "AWD", "WO"}


async def settle_quantum_for_finished(
    db,
    *,
    target_fixture_ids: Optional[List[int]] = None,
    cap: int = 500,
) -> Dict[str, Any]:
    """Walk every Quantum prediction whose fixture is finished and grade it.

    Returns `{processed, settled, correct, total_markets, skipped_no_match, skipped_no_score}`.
    """
    now = datetime.now(timezone.utc)
    processed = 0
    correct = 0
    total_markets = 0
    skipped_no_match = 0
    skipped_no_score = 0

    # 1. Find candidate fixture ids: Quantum predictions w/o existing grade.
    if target_fixture_ids:
        fids = sorted({int(f) for f in target_fixture_ids if f})
    else:
        # Iter 209e — backlog-safe scan.  Replaces the previous 5-day
        # kickoff window which lost ~3,760 fixtures permanently every
        # time the cron missed a tick.  Now grabs ALL Quantum-predicted
        # fixtures that haven't been graded yet, capped at 1,500/batch
        # so we don't blow the rate-limit; subsequent ticks chip away
        # at the rest until the backlog is zero.
        pred_set: set = set()
        async for q in db.quantum_predictions.find(
            {}, {"_id": 0, "fixture_id": 1}
        ):
            if q.get("fixture_id") is not None:
                pred_set.add(int(q["fixture_id"]))
        graded_set: set = set()
        async for r in db.quantum_prediction_results.find(
            {}, {"_id": 0, "fixture_id": 1}
        ):
            if r.get("fixture_id") is not None:
                graded_set.add(int(r["fixture_id"]))
        pending = pred_set - graded_set
        # Only keep ones that have a terminal status (so we don't waste
        # cycles iterating live or future games).
        fids = []
        if pending:
            pending_list = list(pending)
            for i in range(0, len(pending_list), 5000):
                chunk = pending_list[i:i + 5000]
                async for m in db.matches.find(
                    {"fixture_id": {"$in": chunk},
                     "status": {"$in": list(TERMINAL) + list(VOID)}},
                    {"_id": 0, "fixture_id": 1},
                ):
                    fids.append(int(m["fixture_id"]))
                    if len(fids) >= 1500:
                        break
                if len(fids) >= 1500:
                    break

    if not fids:
        return {
            "processed": 0, "settled": 0, "correct": 0,
            "total_markets": 0, "skipped_no_match": 0, "skipped_no_score": 0,
        }

    # 2. Strip already-graded fixtures.
    already = set()
    async for r in db.quantum_prediction_results.find(
        {"fixture_id": {"$in": fids}}, {"_id": 0, "fixture_id": 1},
    ):
        if r.get("fixture_id") is not None:
            already.add(int(r["fixture_id"]))
    fids = [f for f in fids if f not in already][:cap]
    if not fids:
        return {
            "processed": 0, "settled": 0, "correct": 0,
            "total_markets": 0, "skipped_no_match": 0, "skipped_no_score": 0,
        }

    # 3. Pull all matches for these fixtures in one query.
    matches: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "status": 1, "goals_home": 1,
         "goals_away": 1, "ht_home": 1, "ht_away": 1,
         "league": 1, "home_team": 1, "away_team": 1, "date": 1},
    ):
        matches[int(m["fixture_id"])] = m

    # 4. Iterate predictions and grade.
    async for q in db.quantum_predictions.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0},
    ):
        fid = int(q.get("fixture_id"))
        match = matches.get(fid)
        if not match:
            skipped_no_match += 1
            continue
        status = match.get("status") or ""
        gh = match.get("goals_home")
        ga = match.get("goals_away")

        # Only grade finished or voided fixtures.
        if status in VOID:
            voided = True
        elif status in TERMINAL and gh is not None and ga is not None:
            voided = False
        else:
            skipped_no_score += 1
            continue

        ht_home = match.get("ht_home")
        ht_away = match.get("ht_away")

        # Iter 209d — fetch goal events + stats only if the fixture has
        # at least one market that needs them.  ``Goal Before`` markets
        # require event timing; ``Corners`` / ``Cards`` need stats.
        import os as _os
        _api_key = _os.environ.get("RAPIDAPI_KEY") or _os.environ.get("API_FOOTBALL_KEY")
        markets_list = q.get("markets") or []
        needs_events = any(
            (m.get("market_type") or "").startswith("Goal Before")
            for m in markets_list
        )
        needs_stats = any(
            ("Corners" in (m.get("market_type") or "")) or ("Cards" in (m.get("market_type") or ""))
            for m in markets_list
        )
        events = _fetch_fixture_events(_api_key, fid) if (needs_events and not voided) else None
        stats = _fetch_fixture_stats(_api_key, fid) if (needs_stats and not voided) else None

        market_results = []
        for market in markets_list:
            if voided:
                outcome = None  # void
            else:
                try:
                    outcome = _evaluate_prediction(
                        {
                            "market_type": market.get("market_type"),
                            "prediction": market.get("prediction"),
                        },
                        int(gh), int(ga),
                        ht_home=int(ht_home) if ht_home is not None else None,
                        ht_away=int(ht_away) if ht_away is not None else None,
                        stats=stats,
                        events=events,
                    )
                except Exception:
                    outcome = None

            league = (match.get("league") or {})
            home = (match.get("home_team") or {})
            away = (match.get("away_team") or {})
            market_results.append({
                "_engine": "quantum",
                "market_type": market.get("market_type"),
                "prediction": market.get("prediction"),
                "confidence": market.get("confidence"),
                "risk_level": market.get("risk_level"),
                "outcome": outcome,
                "league_name": league.get("name"),
                "league_id": league.get("id"),
                "country": league.get("country") or "",
                "home_team_id": home.get("id"),
                "away_team_id": away.get("id"),
                "home_team_name": home.get("name"),
                "away_team_name": away.get("name"),
            })
            if outcome is True:
                correct += 1
            if outcome is not None:
                total_markets += 1

        await db.quantum_prediction_results.update_one(
            {"fixture_id": fid},
            {"$set": {
                "fixture_id": fid,
                "league_name": (match.get("league") or {}).get("name"),
                "league_id": (match.get("league") or {}).get("id"),
                "country": (match.get("league") or {}).get("country") or "",
                "actual_score": {"home": gh, "away": ga} if gh is not None else None,
                "actual_ht_score": (
                    {"home": ht_home, "away": ht_away}
                    if ht_home is not None and ht_away is not None else None
                ),
                "results": market_results,
                "settled_at": now.isoformat(),
                "voided": voided,
            }},
            upsert=True,
        )
        processed += 1

    summary = {
        "processed": processed,
        "settled": total_markets,
        "correct": correct,
        "total_markets": total_markets,
        "skipped_no_match": skipped_no_match,
        "skipped_no_score": skipped_no_score,
        "settled_at": now.isoformat(),
    }
    logger.info("[quantum-settle] %s", summary)
    # Iter 145bj — Auto-refresh the Quantum calibration table after
    # every settle pass so the per-league buckets stay current.
    if processed > 0:
        try:
            from quantum_calibration import rebuild_quantum_calibration_table
            cal = await rebuild_quantum_calibration_table(db)
            summary["calibration_rows"] = cal.get("row_count")
        except Exception as e:
            logger.warning("[quantum-settle] calibration rebuild failed: %s", e)
    return summary
