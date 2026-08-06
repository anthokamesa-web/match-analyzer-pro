"""Iter 145bk — Purge Forebet • * and Enhanced • * markets.

These five market types were producing systematically low signal
(0-44% hit-rate over hundreds of settled samples) and dragging down
the engine's headline accuracy + calibration tables.  This migration:

  1. Strips them from `db.predictions` (live picks)
  2. Strips them from `db.prediction_results` (graded outcomes)
  3. Strips them from `db.market_calibration` + `db.quantum_market_calibration`
  4. Rebuilds the calibration tables so the buckets reflect the
     cleaner dataset.

Idempotent — running it twice is a no-op.  Triggered automatically
on backend startup (see server.py boot hook), but can also be run
manually via `POST /api/admin/purge-forebet-enhanced`.
"""
from __future__ import annotations

import logging
from typing import Dict

logger = logging.getLogger(__name__)

PURGE_MARKETS = [
    "Forebet • Goals Total",
    "Forebet • Match Result",
    "Enhanced • Goals Total",
    "Enhanced • Match Result",
    "Enhanced • Prop/Special",
]


async def purge_forebet_enhanced(db) -> Dict:
    """Delete the five legacy markets from every collection and rebuild
    calibration.  Returns a summary of how many docs were touched."""
    summary = {"markets": PURGE_MARKETS}

    # --- 1. Live predictions ---
    pred_modified = 0
    res = await db.predictions.update_many(
        {"markets.market_type": {"$in": PURGE_MARKETS}},
        {"$pull": {"markets": {"market_type": {"$in": PURGE_MARKETS}}}},
    )
    pred_modified = res.modified_count
    summary["predictions_pulled_from"] = pred_modified

    # --- 2. Graded prediction_results ---
    res2 = await db.prediction_results.update_many(
        {"results.market_type": {"$in": PURGE_MARKETS}},
        {"$pull": {"results": {"market_type": {"$in": PURGE_MARKETS}}}},
    )
    summary["prediction_results_pulled_from"] = res2.modified_count

    # --- 3. Calibration rows ---
    cal_deleted = await db.market_calibration.delete_many(
        {"market_type": {"$in": PURGE_MARKETS}}
    )
    summary["market_calibration_deleted"] = cal_deleted.deleted_count
    q_cal_deleted = await db.quantum_market_calibration.delete_many(
        {"market_type": {"$in": PURGE_MARKETS}}
    )
    summary["quantum_market_calibration_deleted"] = q_cal_deleted.deleted_count

    # --- 4. Rebuild calibration so buckets re-anchor on cleaner data ---
    if pred_modified > 0 or res2.modified_count > 0:
        try:
            from calibration import rebuild_calibration_table
            cal = await rebuild_calibration_table(db)
            summary["classic_calibration_rebuilt"] = cal.get("market_rows")
        except Exception as e:
            logger.warning("[purge] classic calibration rebuild failed: %s", e)
        try:
            from quantum_calibration import rebuild_quantum_calibration_table
            qcal = await rebuild_quantum_calibration_table(db)
            summary["quantum_calibration_rebuilt"] = qcal.get("row_count")
        except Exception as e:
            logger.warning("[purge] quantum calibration rebuild failed: %s", e)

    logger.info("[purge-forebet-enhanced] %s", summary)
    return summary
