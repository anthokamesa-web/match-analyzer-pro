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
from datetime import datetime, timezone
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import build_auth_deps
from target_payout_candidates import assemble_candidate_pool
from target_payout_markets import (
    MARKET_CATEGORIES,
    default_preferences,
    sanitise_preferences,
)

logger = logging.getLogger(__name__)


def _parse_csv(v: Optional[str]) -> list:
    """Split a comma-separated query-string value into a list.
    Empty / whitespace-only tokens are discarded."""
    if not v:
        return []
    return [p.strip() for p in str(v).split(",") if p.strip()]


class MarketPreferencesIn(BaseModel):
    """Phase 3 — what the UI POSTs to save market preferences."""
    enabled_market_ids: List[str] = Field(
        default_factory=list,
        description=(
            "List of market_ids (from GET /target-payout/market-catalog) "
            "the user wants enabled.  Unknown / unsupported ids are "
            "silently filtered out server-side before storage."
        ),
        max_length=200,
    )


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

    # ───────────────────────────────────────────────────────────────
    # Phase 3 — market preferences
    #
    # Collection: ``db.target_payout_prefs``
    #   { id, user_id, enabled_market_ids: [str], version:int,
    #     created_at, updated_at }
    # Index: (user_id) unique.  Idempotent upsert on save.
    # ───────────────────────────────────────────────────────────────
    async def _ensure_prefs_index():
        try:
            await db.target_payout_prefs.create_index(
                [("user_id", 1)],
                unique=True,
                name="tp_prefs_user_uq",
            )
        except Exception as exc:
            logger.warning(f"[target-payout] prefs index err: {exc}")

    # Fire-and-forget — repeat calls are idempotent.
    try:
        import asyncio as _aio
        _aio.get_running_loop().create_task(_ensure_prefs_index())
    except RuntimeError:
        # No loop yet; the startup hook below will handle it.
        pass

    @router.get("/market-catalog")
    async def get_market_catalog(user=Depends(get_current_user)):
        """Return the full category / market tree the UI renders.
        Flags each market as ``supported`` (Betway integration can
        place it) or not (``unsupported_reason`` tells the user
        why).  This endpoint is static per deploy — safe to cache
        client-side."""
        return {
            "categories": MARKET_CATEGORIES,
            "defaults": default_preferences(),
        }

    @router.get("/preferences")
    async def get_preferences(user=Depends(get_current_user)):
        """Load the current user's saved market preferences.  Falls
        back to :func:`default_preferences` the first time a user
        opens the builder (every supported market enabled)."""
        doc = await db.target_payout_prefs.find_one(
            {"user_id": user["id"]}, {"_id": 0},
        )
        if not doc:
            return {
                **default_preferences(),
                "source": "default",
            }
        # Re-sanitise on read so a server-side catalog change that
        # removed a market also clears it from the saved list.
        return {
            **sanitise_preferences({
                "enabled_market_ids": doc.get("enabled_market_ids") or []
            }),
            "source": "saved",
            "updated_at": doc.get("updated_at"),
        }

    @router.put("/preferences")
    async def save_preferences(
        payload: MarketPreferencesIn = Body(...),
        user=Depends(get_current_user),
    ):
        """Upsert the user's market preferences.  Unknown /
        unsupported ids are stripped before storage.  Returns the
        canonical saved shape so the client can hydrate directly
        from the response without a second GET."""
        canonical = sanitise_preferences({
            "enabled_market_ids": payload.enabled_market_ids,
        })
        now = datetime.now(timezone.utc).isoformat()
        existing = await db.target_payout_prefs.find_one(
            {"user_id": user["id"]}, {"_id": 0, "created_at": 1},
        )
        await db.target_payout_prefs.update_one(
            {"user_id": user["id"]},
            {
                "$set": {
                    "user_id": user["id"],
                    "enabled_market_ids": canonical["enabled_market_ids"],
                    "version": canonical["version"],
                    "updated_at": now,
                },
                "$setOnInsert": {
                    "created_at": now,
                },
            },
            upsert=True,
        )
        return {
            **canonical,
            "source": "saved",
            "updated_at": now,
            "created_at": (existing or {}).get("created_at") or now,
        }

    @router.delete("/preferences")
    async def reset_preferences(user=Depends(get_current_user)):
        """Reset to the default (every supported market enabled).
        Equivalent to POSTing the default set, but kept as a
        separate verb so the UI's "Reset to Default" button can
        call it without having to know the current defaults."""
        defaults = default_preferences()
        now = datetime.now(timezone.utc).isoformat()
        await db.target_payout_prefs.update_one(
            {"user_id": user["id"]},
            {
                "$set": {
                    "user_id": user["id"],
                    "enabled_market_ids": defaults["enabled_market_ids"],
                    "version": defaults["version"],
                    "updated_at": now,
                },
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )
        return {
            **defaults,
            "source": "default",
            "updated_at": now,
        }

    return router
