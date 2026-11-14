"""rollover_placement_guard.py — atomic per-day placement claim + reaper
shared between X5 Rollover and T20 Rollover.

The existing ``placement_lock`` module (Mongo-backed, replica-wide)
serialises Betway placements so two workers can't click at the same
time.  But it does NOT protect against the specific failure the
user asked us to fix:

    "If a worker stops during placement, require review before retrying."

The gap: when a worker dies AFTER writing ``day.state=planning``
but BEFORE recording the outcome, the per-day doc stays in a
non-terminal state.  The next scheduler tick re-enters the day and
can place a SECOND bet — the first click may have already landed
on Betway, we just don't have the receipt yet.

This module adds the per-day atomic claim:

  • ``ensure_day_unique_index``  — once at startup, unique index on
    (user_id, cycle_id, date) so two inserts cannot both land.
  • ``claim_day_for_placement``  — atomic ``insert_one`` that writes
    ``state="placing"`` + a unique ``placing_token``.  Returns
    ``{ok: False, reason: ...}`` when another worker already owns
    the day or when it's already terminal.
  • ``reap_stale_placings``     — flips ``placing`` docs whose
    ``placing_at`` is older than ``staleness_s`` to ``needs_review``
    with a reason "interrupted_worker".  Must be called at the top
    of every tick BEFORE ``claim_day_for_placement``.
  • ``finalize_placement``       — CAS update from ``placing`` →
    ``placed``/``skipped``/``needs_review`` only when the caller's
    ``placing_token`` matches, so a reaped worker cannot overwrite
    a doc an operator already resolved.

A day doc in ``state="needs_review"`` is strictly terminal — the
caller must refuse to retry automatically.  Clearing requires an
explicit operator action (DB write or an admin endpoint), which is
intentionally not automated.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# A healthy placement completes well under 3 min.  Anything older is
# evidence that the worker died or hung and the doc needs review.
DEFAULT_PLACING_STALENESS_S = 180

# States that REFUSE a new placement attempt.
TERMINAL_STATES = frozenset({"placed", "settled", "expired", "needs_review"})
# States that can be re-entered safely.
RE_ENTRANT_STATES = frozenset({"skipped"})
# States that mean another worker currently holds the day.
IN_FLIGHT_STATES = frozenset({"placing", "planning"})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(s: Any) -> Optional[datetime]:
    if isinstance(s, datetime):
        return s if s.tzinfo else s.replace(tzinfo=timezone.utc)
    if isinstance(s, str) and s:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


async def ensure_day_unique_index(db, days_col: str) -> None:
    """Idempotent — once per process startup per collection.

    We scope the uniqueness to rows that actually hold a ``cycle_id``
    so legacy rows without one (if any) don't trip the index.
    """
    try:
        await db[days_col].create_index(
            [("user_id", 1), ("cycle_id", 1), ("date", 1)],
            unique=True,
            name="uniq_user_cycle_date_v1",
            partialFilterExpression={"cycle_id": {"$type": "string"}},
        )
    except Exception as e:
        # Partial-filter support varies by Mongo version — fall back
        # to a non-partial unique index.  Still prevents duplicates.
        logger.info(f"[rollover-guard] partial unique index not supported ({e}); "
                    f"falling back to plain unique index")
        try:
            await db[days_col].create_index(
                [("user_id", 1), ("cycle_id", 1), ("date", 1)],
                unique=True, name="uniq_user_cycle_date_v1",
            )
        except Exception as e2:
            logger.warning(f"[rollover-guard] unique index create failed on {days_col}: {e2}")


async def reap_stale_placings(
    db, days_col: str, *,
    staleness_s: int = DEFAULT_PLACING_STALENESS_S,
    now: Optional[datetime] = None,
) -> int:
    """Flip any ``placing``/``planning`` day doc whose ``placing_at``
    (or ``created_at`` fallback) is older than ``staleness_s`` to
    ``needs_review``.  Returns the number of docs flipped.

    Call this at the TOP of every scheduler tick, before claiming a
    new day.  It is the mechanism that converts "worker died"
    silence into a visible, retry-refused state.
    """
    now = now or _utc_now()
    cutoff = now - timedelta(seconds=staleness_s)
    cutoff_iso = cutoff.isoformat()
    flipped = 0
    # Fetch candidates and transition each one (CAS-safe).
    query = {"state": {"$in": list(IN_FLIGHT_STATES)}}
    cursor = db[days_col].find(query)
    async for d in cursor:
        placing_at = _parse_iso(d.get("placing_at")) or _parse_iso(d.get("created_at"))
        if not placing_at or placing_at > cutoff:
            continue
        r = await db[days_col].update_one(
            {"_id": d["_id"], "state": {"$in": list(IN_FLIGHT_STATES)}},
            {"$set": {
                "state": "needs_review",
                "needs_review_at": now.isoformat(),
                "needs_review_reason": "interrupted_worker",
                "message": (
                    "Placement worker stopped before completing (last activity "
                    f"at {d.get('placing_at') or d.get('created_at')}). "
                    "The slip may have landed on Betway — check My Bets before "
                    "any manual retry."
                ),
            }},
        )
        if r.matched_count:
            flipped += 1
    if flipped:
        logger.warning(
            f"[rollover-guard] reaped {flipped} stale placing/planning docs "
            f"from {days_col} → needs_review (staleness > {staleness_s}s)"
        )
    return flipped


async def claim_day_for_placement(
    db, *,
    days_col: str,
    user_id: str,
    cycle_id: str,
    date_str: str,
    planning_doc: Dict[str, Any],
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Atomically claim today's day doc for placement by this worker.

    Returns one of::

        {"ok": True,  "day": <doc>, "token": "<hex>"}  — go ahead
        {"ok": False, "reason": "already_handled",   "day": <doc>}
        {"ok": False, "reason": "needs_review",      "day": <doc>}
        {"ok": False, "reason": "already_placing",   "day": <doc>}
        {"ok": False, "reason": "race",              "day": <doc>}

    The caller MUST pass the returned ``token`` to
    :func:`finalize_placement` when the outcome is known.
    """
    now = now or _utc_now()
    token = uuid.uuid4().hex
    initial = {
        **planning_doc,
        "user_id": user_id,
        "cycle_id": cycle_id,
        "date": date_str,
        "state": "placing",
        "placing_token": token,
        "placing_at": now.isoformat(),
        "created_at": now.isoformat(),
    }
    # 1. Attempt an atomic insert — succeeds only when no doc exists.
    try:
        await db[days_col].insert_one(initial)
        return {"ok": True, "day": initial, "token": token}
    except Exception as e:
        if "duplicate" not in str(e).lower() and "E11000" not in str(e):
            logger.exception(f"[rollover-guard] insert failed: {e}")
            raise

    # 2. Someone else has a doc.  Decide based on its state.
    existing = await db[days_col].find_one(
        {"user_id": user_id, "cycle_id": cycle_id, "date": date_str}
    )
    if not existing:
        # Edge: the other worker rolled their own insert back.  One retry.
        try:
            await db[days_col].insert_one(initial)
            return {"ok": True, "day": initial, "token": token}
        except Exception:
            existing = await db[days_col].find_one(
                {"user_id": user_id, "cycle_id": cycle_id, "date": date_str}
            )
            if not existing:
                return {"ok": False, "reason": "race", "day": None}

    state = existing.get("state")
    if state in TERMINAL_STATES:
        return {"ok": False, "reason": "already_handled" if state != "needs_review"
                else "needs_review", "day": existing}
    if state in IN_FLIGHT_STATES:
        return {"ok": False, "reason": "already_placing", "day": existing}
    if state in RE_ENTRANT_STATES:
        # Safe to re-claim with a CAS on the old state.  New token.
        res = await db[days_col].find_one_and_update(
            {"_id": existing["_id"], "state": {"$in": list(RE_ENTRANT_STATES)}},
            {"$set": {
                **planning_doc,
                "state": "placing",
                "placing_token": token,
                "placing_at": now.isoformat(),
            }},
        )
        if res is not None:
            # find_one_and_update returns the pre-update doc by default,
            # but we reuse the fields we just wrote.
            claimed = {**existing, **planning_doc,
                       "state": "placing", "placing_token": token,
                       "placing_at": now.isoformat()}
            return {"ok": True, "day": claimed, "token": token}
        return {"ok": False, "reason": "race", "day": existing}

    # Unknown state — refuse to mutate.
    return {"ok": False, "reason": f"unknown_state:{state}", "day": existing}


async def finalize_placement(
    db, *,
    days_col: str,
    token: str,
    new_state: str,
    set_fields: Dict[str, Any],
    now: Optional[datetime] = None,
) -> bool:
    """CAS update ``placing`` → ``new_state`` only when ``placing_token``
    matches ours.  Returns True when the write landed, False when
    another actor (typically the reaper) has already moved the doc.

    ``new_state`` ∈ {``placed``, ``skipped``, ``needs_review``}.
    """
    assert new_state in {"placed", "skipped", "needs_review"}, new_state
    now = now or _utc_now()
    r = await db[days_col].update_one(
        {"placing_token": token, "state": "placing"},
        {"$set": {"state": new_state, **set_fields}},
    )
    return r.matched_count > 0


async def heartbeat_placement(
    db, *, days_col: str, token: str, now: Optional[datetime] = None,
) -> bool:
    """Optional — bump ``placing_at`` so the reaper doesn't flip a
    long-running-but-healthy placement.  Call every ~60 s from the
    worker's Betway progress callback.
    """
    now = now or _utc_now()
    r = await db[days_col].update_one(
        {"placing_token": token, "state": "placing"},
        {"$set": {"placing_at": now.isoformat()}},
    )
    return r.matched_count > 0


# ── Iter 283 — "wait for settlement" gate ─────────────────────────────────

# States on a PRIOR day that mean the slip's outcome isn't known yet.
# A rollover bet on day N+1 must wait for day N to leave these states.
UNSETTLED_PRIOR_STATES = frozenset({"placed", "needs_review"})


async def find_unsettled_prior_slip(
    db, *, days_col: str, user_id: str, cycle_id: str, date_str: str,
) -> Optional[Dict[str, Any]]:
    """Return the oldest prior-day doc in the same cycle that is still
    waiting for settlement (``placed`` with legs not yet all-decided, or
    ``needs_review``).  Returns ``None`` when every prior day in the
    cycle is terminal (``settled``, ``skipped`` or ``expired``).

    Rollover semantics require today's stake to be derived from
    yesterday's realised return, so we MUST refuse to place while any
    prior slip in the same cycle is unresolved.
    """
    cursor = db[days_col].find({
        "user_id": user_id,
        "cycle_id": cycle_id,
        "date": {"$lt": date_str},
        "state": {"$in": list(UNSETTLED_PRIOR_STATES)},
    }).sort("date", 1)
    async for d in cursor:
        return d
    return None
