"""Target Payout Builder — HTTP routes (Phase 1).

Phase 1 exposes ONE read-only endpoint:

    GET /api/target-payout/candidates
        ?date_window=today|tomorrow|next_7_days
        &min_confidence=55.0
        &league_whitelist=epl,laliga     (comma-separated, optional)
        &league_blacklist=                (comma-separated, optional)
        &market_whitelist=1x2,btts        (comma-separated, optional)
        &exclude_live=true                (default true, Phase 0 lock)

It returns the ranked, deduped, filtered candidate pool from
``target_payout_candidates.assemble_candidate_pool``.  No writes, no
Betway calls, no placement-path impact.

Phase 2 will add ``POST /target-payout/build`` and the
``target_payout_builds`` persistence collection; Phase 3 wires the
frontend.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from auth import build_auth_deps
from target_payout_candidates import assemble_candidate_pool

logger = logging.getLogger(__name__)


def _parse_csv(v: Optional[str]) -> list:
    """Split a comma-separated query-string value into a list.
    Empty / whitespace-only tokens are discarded."""
    if not v:
        return []
    return [p.strip() for p in str(v).split(",") if p.strip()]


def build_target_payout_router(db) -> APIRouter:
    router = APIRouter(prefix="/target-payout", tags=["target-payout"])
    get_current_user = build_auth_deps(db)

    @router.get("/candidates")
    async def list_candidates(
        date_window: str = Query(
            "today",
            pattern="^(today|tomorrow|next_7_days)$",
            description=(
                "Which pre-match fixtures feed the candidate pool."
            ),
        ),
        min_confidence: float = Query(
            55.0, ge=0.0, le=100.0,
            description=(
                "Drop candidates whose confidence (0-100 scale) is "
                "below this floor.  Default matches the Phase 0 spec."
            ),
        ),
        league_whitelist: Optional[str] = Query(
            None,
            description=(
                "Comma-separated league names.  When set, only "
                "fixtures in these leagues pass.  Case-insensitive."
            ),
        ),
        league_blacklist: Optional[str] = Query(
            None,
            description=(
                "Comma-separated league names to exclude.  "
                "Case-insensitive."
            ),
        ),
        market_whitelist: Optional[str] = Query(
            None,
            description=(
                "Comma-separated market types to restrict the pool "
                "to (e.g. '1X2 Match Result,BTTS,Over/Under 2.5').  "
                "Case-insensitive, matched against predictions'"
                " ``market_type`` field."
            ),
        ),
        exclude_live: bool = Query(
            True,
            description=(
                "Phase 0 lock: pre-match only.  Set False to include "
                "already-kicked-off fixtures (NOT recommended — odds "
                "and availability drift second-by-second)."
            ),
        ),
        user=Depends(get_current_user),
    ):
        """Return the ranked, deduped, filtered Target Payout
        candidate pool for the current user.

        Candidates come from ``db.compiled_predictions`` (every
        tier, both days when applicable) and are filtered by:

          * pre-match status (``exclude_live=True``),
          * min confidence,
          * league whitelist / blacklist,
          * market whitelist,
          * iter-315 HT-subtab memo.

        Results are sorted by confidence desc.  Dedupe is keyed on
        ``(match_id, market_type, prediction)`` — the highest-
        confidence copy across tiers wins.

        This endpoint is READ-ONLY and has NO Betway side effects.
        """
        try:
            pool = await assemble_candidate_pool(
                db,
                date_window=date_window,
                min_confidence=min_confidence,
                league_whitelist=_parse_csv(league_whitelist),
                league_blacklist=_parse_csv(league_blacklist),
                market_whitelist=_parse_csv(market_whitelist),
                exclude_live=exclude_live,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:  # pragma: no cover
            logger.exception(f"[target-payout] candidates failed: {exc}")
            raise HTTPException(
                status_code=500,
                detail="Failed to assemble candidate pool.",
            )
        # Attach the authenticated user id so the frontend can mix
        # candidate feeds across multiple accounts without crossing
        # streams.  No secrets leak — this is the same id the user
        # already sees on every other authenticated endpoint.
        pool["user_id"] = user.get("id")
        return pool

    return router
