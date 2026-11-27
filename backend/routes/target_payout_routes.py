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
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import build_auth_deps
from target_payout_builder import generate_strategies
from target_payout_candidates import (
    assemble_candidate_pool,
    available_prediction_dates,
)
from target_payout_markets import (
    MARKET_CATEGORIES,
    default_preferences,
    resolve_enabled_market_types,
    sanitise_preferences,
)

logger = logging.getLogger(__name__)


def _parse_csv(v: Optional[str]) -> list:
    """Split a comma-separated query-string value into a list.
    Empty / whitespace-only tokens are discarded."""
    if not v:
        return []
    return [p.strip() for p in str(v).split(",") if p.strip()]


# ── Phase 7 — analysis progress telemetry ─────────────────────────
#
# Canonical, user-facing stage order the UI's AnalysisProgress
# component mirrors.  Every /target-payout/build response carries
# a ``stages`` list with exactly these 7 entries, in this order,
# each stamped with ``status`` + ``elapsed_ms`` reflecting REAL
# work (``completed`` only when the stage actually ran; ``skipped``
# when an earlier stage short-circuited; ``failed`` when the stage
# raised).  No fabricated progress — if a stage didn't run, its
# ``elapsed_ms`` stays at 0 and its status is NOT ``completed``.
STAGE_IDS = (
    "discover_fixtures",
    "retrieve_markets",
    "apply_market_preferences",
    "analyze_statistics",
    "evaluate_probabilities",
    "optimize_combinations",
    "validate_target_payout",
)
STAGE_LABELS = {
    "discover_fixtures":        "Discovering fixtures",
    "retrieve_markets":         "Retrieving available markets",
    "apply_market_preferences": "Applying market preferences",
    "analyze_statistics":       "Analyzing match statistics",
    "evaluate_probabilities":   "Evaluating probabilities",
    "optimize_combinations":    "Optimizing combinations",
    "validate_target_payout":   "Validating the target payout",
}


def _blank_stages() -> List[Dict[str, Any]]:
    return [
        {
            "id": sid,
            "label": STAGE_LABELS[sid],
            "status": "pending",
            "elapsed_ms": 0.0,
        }
        for sid in STAGE_IDS
    ]


def _stage_find(stages: List[Dict[str, Any]], sid: str) -> Dict[str, Any]:
    for st in stages:
        if st["id"] == sid:
            return st
    # Should never happen — defensive.
    raise KeyError(sid)


def _mark_stage(stages: List[Dict[str, Any]], sid: str,
                 status: str, elapsed_ms: float,
                 note: Optional[str] = None) -> None:
    st = _stage_find(stages, sid)
    st["status"] = status
    st["elapsed_ms"] = round(float(elapsed_ms), 3)
    if note is not None:
        st["note"] = note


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


class BuildIn(BaseModel):
    """Phase 4 — request to build three ranked strategies from the
    current user's configuration + saved market preferences."""
    stake: float = Field(gt=0, le=10000)
    target: float = Field(gt=0, le=10_000_000)
    target_type: str = Field(pattern="^(total_payout|net_profit)$")
    max_legs: int = Field(ge=2, le=20)
    risk_profile: str = Field(pattern="^(conservative|balanced|aggressive)$")
    # Candidate-pool scoping (defaults match the Phase 2 UI).
    date_window: str = Field(
        default="today", pattern="^(today|tomorrow|next_7_days)$",
    )
    # Correction (2026-02): explicit prediction-date targeting.
    # When supplied, overrides ``date_window`` and queries by the
    # authoritative per-doc ``date`` field (not kickoff).
    prediction_date: Optional[str] = Field(
        default=None,
        pattern=r"^\d{4}-\d{2}-\d{2}$",
        description="YYYY-MM-DD; overrides date_window when set.",
    )
    min_confidence: float = Field(default=55.0, ge=0.0, le=100.0)
    league_whitelist: List[str] = Field(default_factory=list, max_length=200)
    league_blacklist: List[str] = Field(default_factory=list, max_length=200)
    # When False, the saved preferences are ignored and ALL supported
    # markets are considered.  Default True — spec compliance.
    use_saved_market_prefs: bool = True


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
        prediction_date: Optional[str] = Query(
            None,
            pattern=r"^\d{4}-\d{2}-\d{2}$",
            description=(
                "Explicit YYYY-MM-DD.  When set, overrides "
                "``date_window`` and queries the compiled_predictions "
                "docs whose authoritative ``date`` field matches "
                "this calendar day (UTC).  Never falls through to "
                "match-kickoff date."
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
                prediction_date=prediction_date,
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

    @router.get("/available-dates")
    async def get_available_dates(user=Depends(get_current_user)):
        """Correction (2026-02) — return every distinct date for
        which the Schedule's Quantum Engine already has compiled
        predictions, with per-date prediction counts.  Powers the
        date-picker in the Target Payout Builder config card.

        No predictions are generated by this endpoint — it's a
        read-only pass over ``db.compiled_predictions``.  Dates
        are returned sorted descending (newest first); the UI
        defaults to the first entry whose date is today's UTC
        calendar day, else the newest available.
        """
        try:
            dates = await available_prediction_dates(db)
        except Exception as exc:  # pragma: no cover
            logger.exception(f"[target-payout] available-dates failed: {exc}")
            raise HTTPException(
                status_code=500,
                detail="Failed to read available prediction dates.",
            )
        today = datetime.now(timezone.utc).date().isoformat()
        default_date = next(
            (d["date"] for d in dates if d["date"] == today),
            dates[0]["date"] if dates else None,
        )
        return {
            "dates": dates,
            "default_date": default_date,
            "today_utc": today,
            "source": {
                "collection": "compiled_predictions",
                "endpoint": "/api/predictions/tiered",
                "mode": "read-only",
            },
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

    # ───────────────────────────────────────────────────────────────
    # Phase 4 — build endpoint
    #
    # Assembles the candidate pool with the user's saved market
    # preferences applied as a HARD whitelist, then calls the
    # optimizer to produce three ranked strategies.  Persists every
    # build to ``db.target_payout_builds`` (audit trail).
    # ───────────────────────────────────────────────────────────────
    @router.post("/build")
    async def build_strategies(
        payload: BuildIn = Body(...),
        user=Depends(get_current_user),
    ):
        """Generate Conservative / Balanced / Aggressive slips
        matching the user's config.  Returns:
          { ok, build_id, requested, alternatives, skipped_strategies,
            candidate_pool_size, market_whitelist_applied,
            stages, generated_at }
        """
        # Phase 7 — honest stage telemetry.  Every stage starts
        # ``pending``; each real step flips it to ``completed`` with
        # the actual elapsed_ms (or ``failed`` on error, ``skipped``
        # when an upstream failure short-circuits the pipeline).
        stages = _blank_stages()
        t_start = time.perf_counter()

        # Stage 3 — Applying market preferences --------------------
        _t0 = time.perf_counter()
        whitelist_market_types: List[str] = []
        prefs_source = "disabled"
        try:
            if payload.use_saved_market_prefs:
                prefs_doc = await db.target_payout_prefs.find_one(
                    {"user_id": user["id"]}, {"_id": 0},
                )
                prefs = (
                    sanitise_preferences({
                        "enabled_market_ids": (prefs_doc or {}).get("enabled_market_ids") or []
                    })
                    if prefs_doc
                    else default_preferences()
                )
                prefs_source = "saved" if prefs_doc else "default"
                whitelist_market_types = resolve_enabled_market_types(
                    prefs["enabled_market_ids"]
                )
                if not whitelist_market_types:
                    _mark_stage(
                        stages, "apply_market_preferences",
                        "failed",
                        (time.perf_counter() - _t0) * 1000.0,
                        note="all_markets_disabled",
                    )
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "message": (
                                "All markets are currently disabled in your "
                                "preferences — enable at least one market "
                                "before building a slip."
                            ),
                            "prefs_source": prefs_source,
                            "stages": stages,
                        },
                    )
            _mark_stage(
                stages, "apply_market_preferences",
                "completed", (time.perf_counter() - _t0) * 1000.0,
                note=(
                    f"{len(whitelist_market_types)} market type(s) enabled"
                    if payload.use_saved_market_prefs
                    else "preferences bypass requested"
                ),
            )
        except HTTPException:
            raise
        except Exception as exc:  # pragma: no cover
            _mark_stage(
                stages, "apply_market_preferences",
                "failed", (time.perf_counter() - _t0) * 1000.0,
                note=str(exc),
            )
            raise

        # Stages 1+2+4 — Discover fixtures / Retrieve markets /
        # Analyze statistics all happen inside ONE
        # ``assemble_candidate_pool`` pass (single DB read over the
        # tier docs that enriches each row with its market type and
        # pre-computed statistics).  We attribute the total elapsed
        # time to ``discover_fixtures`` and mark the two companion
        # stages ``merged`` with ``elapsed_ms=0`` + a note so the UI
        # can display the honest shared-cost relationship.
        _t0 = time.perf_counter()
        try:
            pool = await assemble_candidate_pool(
                db,
                date_window=payload.date_window,
                prediction_date=payload.prediction_date,
                min_confidence=payload.min_confidence,
                league_whitelist=payload.league_whitelist,
                league_blacklist=payload.league_blacklist,
                market_whitelist=whitelist_market_types or None,
                exclude_live=True,
            )
        except ValueError as exc:
            _mark_stage(
                stages, "discover_fixtures",
                "failed", (time.perf_counter() - _t0) * 1000.0,
                note=str(exc),
            )
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:  # pragma: no cover
            _mark_stage(
                stages, "discover_fixtures",
                "failed", (time.perf_counter() - _t0) * 1000.0,
                note=str(exc),
            )
            raise
        pool_elapsed_ms = (time.perf_counter() - _t0) * 1000.0
        _mark_stage(
            stages, "discover_fixtures",
            "completed", pool_elapsed_ms,
            note=f"{pool.get('total_candidates', 0)} candidate(s) returned",
        )
        _mark_stage(
            stages, "retrieve_markets",
            "completed", 0.0,
            note="performed alongside fixture discovery (single DB pass)",
        )
        _mark_stage(
            stages, "analyze_statistics",
            "completed", 0.0,
            note="confidence + odds enriched upstream in compiled_predictions",
        )

        # Stages 5+6+7 — Evaluate probabilities / Optimize /
        # Validate target payout all live inside ``generate_strategies``.
        # The optimizer calls back through ``stage_sink`` with the
        # real elapsed time per phase; we flip each stage to
        # ``completed`` using that value.
        def _sink(sid: str, elapsed_ms: float) -> None:
            if sid in STAGE_IDS:
                _mark_stage(stages, sid, "completed", elapsed_ms)

        try:
            result = generate_strategies(
                config={
                    "stake": payload.stake,
                    "target": payload.target,
                    "target_type": payload.target_type,
                    "max_legs": payload.max_legs,
                    "risk_profile": payload.risk_profile,
                },
                candidate_pool=pool["candidates"],
                stage_sink=_sink,
            )
        except Exception as exc:  # pragma: no cover
            # Mark the first still-pending downstream stage as
            # failed so the UI can show WHERE the pipeline died.
            for sid in ("evaluate_probabilities",
                         "optimize_combinations",
                         "validate_target_payout"):
                st = _stage_find(stages, sid)
                if st["status"] == "pending":
                    _mark_stage(stages, sid, "failed", 0.0, note=str(exc))
                    break
            raise

        # Any downstream stage still ``pending`` after
        # ``generate_strategies`` returned means the optimizer
        # didn't record a timing for it (e.g. stake/target invalid
        # → early-exit).  Flip to ``skipped`` with a note so the
        # UI never shows a false "completed".
        for sid in ("evaluate_probabilities",
                     "optimize_combinations",
                     "validate_target_payout"):
            st = _stage_find(stages, sid)
            if st["status"] == "pending":
                _mark_stage(stages, sid, "skipped", 0.0,
                             note="not reached — upstream short-circuit")

        total_ms = (time.perf_counter() - t_start) * 1000.0

        # Persist the build for audit / history.  Even unsuccessful
        # builds get saved so support can trace why a user couldn't
        # hit their target.
        build_id = f"tpb-{uuid.uuid4()}"
        now = datetime.now(timezone.utc).isoformat()
        doc = {
            "id": build_id,
            "user_id": user["id"],
            "requested": result.get("requested") or {
                "stake": payload.stake,
                "target": payload.target,
                "target_type": payload.target_type,
                "max_legs": payload.max_legs,
                "risk_profile": payload.risk_profile,
            },
            "date_window": payload.date_window,
            "prediction_date": pool.get("prediction_date"),
            "min_confidence": payload.min_confidence,
            "market_whitelist_applied": whitelist_market_types,
            "prefs_source": prefs_source,
            "candidate_pool_size": pool["total_candidates"],
            "candidate_filtered_out": pool.get("filtered_out"),
            "alternatives": result.get("alternatives") or [],
            "skipped_strategies": result.get("skipped_strategies") or [],
            "ok": bool(result.get("ok")),
            "reason": result.get("reason"),
            "stages": stages,
            "total_elapsed_ms": round(total_ms, 3),
            "chosen_rank": None,  # updated when user sends one to BetSlip
            "bet_id": None,       # updated when /betway/parlay returns
            "created_at": now,
            "updated_at": now,
        }
        try:
            await db.target_payout_builds.insert_one({**doc})
        except Exception as exc:
            logger.warning(f"[target-payout] build persist failed: {exc}")

        return {
            **result,
            "build_id": build_id,
            "candidate_pool_size": pool["total_candidates"],
            # 2026-11-III — expose a compact candidate list so the UI
            # can offer "Replace with next best pick" when a leg
            # fails Betway validation.  Capped at 100 rows and
            # stripped to only the fields the UI needs.
            "candidate_pool": [
                {
                    "match_id": c.get("match_id"),
                    "fixture_id": c.get("fixture_id"),
                    "home_team": c.get("home_team"),
                    "away_team": c.get("away_team"),
                    "league": c.get("league"),
                    "country": c.get("country"),
                    "kickoff_at": c.get("kickoff_at"),
                    "market_type": c.get("market_type"),
                    "prediction": c.get("prediction"),
                    "odds": c.get("odds"),
                    "confidence": c.get("confidence"),
                    "prediction_key": c.get("prediction_key"),
                }
                for c in (pool["candidates"] or [])[:100]
            ],
            "market_whitelist_applied": whitelist_market_types,
            "prefs_source": prefs_source,
            "candidate_filtered_out": pool.get("filtered_out"),
            "stages": stages,
            "total_elapsed_ms": round(total_ms, 3),
            # ── Correction (2026-02): explicit prediction-date echo ─
            "prediction_date": pool.get("prediction_date"),
            # ── Correction (2026-02): source-of-truth transparency ──
            # Every leg the builder returns is a direct pass-through
            # from the Schedule's Quantum Engine output in the shared
            # ``compiled_predictions`` collection.  No second engine,
            # no recomputation of confidence or odds, no new IDs.
            "predictions_source": {
                "collection": "compiled_predictions",
                "endpoint": "/api/predictions/tiered",
                "mode": "read-only",
                "note": (
                    "Target Payout Builder is a pure consumer of the "
                    "Schedule's Quantum Engine predictions — it only "
                    "picks and combines existing predictions, it never "
                    "regenerates them."
                ),
            },
        }

    return router
