"""autopilot_leg_settler.py — 2026-11-II

Persist per-leg settlement onto PLACED Autopilot parlay slips.

``parlay_tracker.enrich_slip`` computes a transient ``tracker`` field
(``hit`` / ``miss`` / ``void`` / ``live`` / ``pending``) for the UI, but
never writes it back.  The self-learning aggregator
(``autopilot_learning._extract_settled_legs``) reads each leg's stored
``outcome`` field — which stays empty forever unless somebody persists
it.  Hence: 0 settled legs no matter how many matches have actually
finished.

This module fills the gap.  Every pass:

  * iterates ``auto_parlay_slips`` that were actually placed on Betway
    (``placed_at`` set, state ∈ PLACED / SETTLED),
  * runs the existing ``parlay_tracker.enrich_leg`` logic on every leg,
  * for legs where the result is now ``hit`` / ``miss`` / ``void`` and
    no ``outcome`` is stored yet, writes ``outcome`` + ``settled_at``
    + ``tracker`` back onto the leg in-place (using Mongo positional
    updates so other fields are preserved),
  * updates the slip-level ``slip_tracker`` and, once every leg is
    settled, bumps ``state`` to ``SETTLED`` and sets ``settled_at`` on
    the slip.

Boundaries (set by the ticket):
  * Legs with a ``failure_reason`` are skipped entirely — they never
    produced a real Betway stake.
  * We do NOT touch ``calibration.py``, blacklists, or any ticket in
    ``needs_review`` / ``name_review``.
  * We do NOT re-write an already-settled leg — the write is gated on
    ``leg.outcome`` being absent AND the tracker being terminal.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from parlay_tracker import enrich_leg, _slip_tracker

logger = logging.getLogger(__name__)

# Slip states whose legs we consider worth settling.  Mirrors the
# ``PLACED_STATES`` block in autopilot_routes.get_days_summary so the
# two paths agree on what "actually placed" means.
_PLACEABLE_STATES = {
    "placed", "settled", "won", "lost", "pushed", "void",
    "cashed_out", "cashout",
}

# Terminal per-leg trackers → these are the only ones we persist.
_TERMINAL = {"hit", "miss", "void"}

# Tracker → stored ``outcome`` token.  Matches the token
# ``autopilot_learning._tokenize_outcome`` consumes.
_TRACKER_TO_OUTCOME = {
    "hit": "win",
    "miss": "loss",
    "void": "void",
}


async def _settle_single_slip(
    db,
    slip: Dict[str, Any],
) -> Tuple[int, bool]:
    """Settle legs in-place on ``slip``.

    Returns ``(legs_newly_settled, slip_fully_settled)`` so the
    caller can accumulate per-pass metrics.
    """
    slip_id = slip.get("id")
    if not slip_id:
        return 0, False
    legs: List[Dict[str, Any]] = slip.get("legs") or []
    if not legs:
        return 0, False

    now_iso = datetime.now(timezone.utc).isoformat()
    legs_newly_settled = 0
    enriched_trackers: List[str] = []
    updates: Dict[str, Any] = {}

    for idx, raw_leg in enumerate(legs):
        # Never touch a leg that recorded a placement failure — it
        # never carried a real stake, so it must not contribute to
        # the learning aggregator.
        if raw_leg.get("failure_reason"):
            enriched_trackers.append("void")
            continue

        # If the leg already stores a settlement, trust it (idempotent).
        existing_outcome = raw_leg.get("outcome")
        if existing_outcome in ("win", "loss", "void"):
            enriched_trackers.append(
                {"win": "hit", "loss": "miss", "void": "void"}[existing_outcome]
            )
            continue

        try:
            enriched = await enrich_leg(db, raw_leg)
        except Exception as e:
            logger.warning(
                f"[leg-settler] enrich_leg failed slip={slip_id} idx={idx}: {e}"
            )
            enriched_trackers.append("pending")
            continue

        tr = enriched.get("tracker") or "pending"
        enriched_trackers.append(tr)
        if tr not in _TERMINAL:
            continue

        outcome_token = _TRACKER_TO_OUTCOME[tr]
        # Use positional set so we don't clobber the rest of the leg.
        key_prefix = f"legs.{idx}"
        updates[f"{key_prefix}.outcome"] = outcome_token
        updates[f"{key_prefix}.tracker"] = tr
        updates[f"{key_prefix}.settled_at"] = now_iso
        # Persist the score at settlement for post-mortem / UI.
        if enriched.get("score_home") is not None:
            updates[f"{key_prefix}.settled_score_home"] = enriched["score_home"]
        if enriched.get("score_away") is not None:
            updates[f"{key_prefix}.settled_score_away"] = enriched["score_away"]
        legs_newly_settled += 1

    if not updates and not enriched_trackers:
        return 0, False

    # Update slip-level tracker from the full set of per-leg trackers.
    slip_tracker = _slip_tracker(enriched_trackers)
    slip_fully_settled = (
        bool(enriched_trackers)
        and all(t in _TERMINAL for t in enriched_trackers)
    )

    set_doc: Dict[str, Any] = dict(updates)
    set_doc["slip_tracker"] = slip_tracker
    set_doc["updated_at"] = now_iso
    if slip_fully_settled:
        # Preserve any settled_at the placement path already wrote.
        if not slip.get("settled_at"):
            set_doc["settled_at"] = now_iso
        # Only advance state if we're still sitting at PLACED.
        if slip.get("state") == "placed":
            set_doc["state"] = "settled"

    if set_doc:
        await db.auto_parlay_slips.update_one(
            {"id": slip_id}, {"$set": set_doc},
        )
    return legs_newly_settled, slip_fully_settled


async def persist_settled_outcomes(
    db,
    *,
    limit: int = 500,
    since_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Scan recently-updated placed slips and persist settlements.

    Called by the autopilot-learning 30-min rebuild (and the admin
    "Rebuild now" button) so the aggregator ALWAYS sees the freshest
    outcomes before it rolls stats up.

    Idempotent — already-settled legs are detected via
    ``leg.outcome`` and skipped.

    Returns a diagnostic dict (never raises).
    """
    try:
        q: Dict[str, Any] = {
            "placed_at": {"$ne": None},
            "state": {"$in": list(_PLACEABLE_STATES)},
        }
        if since_iso:
            q["updated_at"] = {"$gte": since_iso}
        cursor = db.auto_parlay_slips.find(
            q,
            {"_id": 0, "id": 1, "legs": 1, "state": 1,
             "settled_at": 1, "placed_at": 1, "updated_at": 1},
        ).sort("updated_at", -1).limit(limit)

        scanned = 0
        legs_settled = 0
        slips_settled = 0
        async for slip in cursor:
            scanned += 1
            n, done = await _settle_single_slip(db, slip)
            legs_settled += n
            if done:
                slips_settled += 1

        return {
            "ok": True,
            "slips_scanned": scanned,
            "legs_newly_settled": legs_settled,
            "slips_newly_settled": slips_settled,
            "ran_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.exception(f"[leg-settler] pass failed: {e}")
        return {"ok": False, "error": str(e)[:200]}


_DC_LEG = {"market_label": {"$regex": "double chance", "$options": "i"}, "outcome": "void"}
_DC_MARKER = "dc_void_resettle_v1"


async def resettle_void_double_chance(db) -> Dict[str, Any]:
    """Clear Double Chance legs wrongly settled as void, then settle them again."""
    reset_legs = 0
    resettled = 0
    now_iso = datetime.now(timezone.utc).isoformat()
    async for slip in db.auto_parlay_slips.find({"legs": {"$elemMatch": _DC_LEG}},
                                               {"_id": 0, "id": 1, "legs": 1}):
        unset: Dict[str, str] = {}
        mark: Dict[str, Any] = {}
        for idx, leg in enumerate(slip.get("legs") or []):
            if leg.get("outcome") == "void" and "double chance" in (leg.get("market_label") or "").lower():
                for f in ("outcome", "tracker", "settled_at", "settled_score_home", "settled_score_away"):
                    unset[f"legs.{idx}.{f}"] = ""
                mark[f"legs.{idx}.resettled_from_void_at"] = now_iso
                reset_legs += 1
        if not unset:
            continue
        await db.auto_parlay_slips.update_one({"id": slip["id"]}, {"$unset": unset, "$set": mark})
        fresh = await db.auto_parlay_slips.find_one(
            {"id": slip["id"]},
            {"_id": 0, "id": 1, "legs": 1, "state": 1, "settled_at": 1, "placed_at": 1})
        n, _ = await _settle_single_slip(db, fresh)
        resettled += n
    logger.info(f"[leg-settler] Double Chance void re-settle: reset={reset_legs} resettled={resettled}")
    return {"legs_reset": reset_legs, "legs_resettled": resettled}


async def resettle_void_double_chance_once(db) -> None:
    if await db.system_config.find_one({"_id": _DC_MARKER}):
        return
    result = await resettle_void_double_chance(db)
    await db.system_config.update_one(
        {"_id": _DC_MARKER}, {"$set": {**result, "ran_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True)
