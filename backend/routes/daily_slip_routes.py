"""
Per-day curated betslip endpoints (account-gated for history, public for today).

  GET  /api/account/daily-slip/today           — today's curated 20-leg slip
  GET  /api/account/daily-slip/history?days=30 — last 30 days of slips
  POST /api/admin/daily-slip/rebuild?date=YYYY-MM-DD — admin-only manual recompile

The slip is platform-wide (every user sees the same morning slip).
"""

import logging
import os
from datetime import datetime, timezone
from typing import Optional, Dict, Any

from fastapi import APIRouter, HTTPException, Depends, Query

from daily_slip_compiler import (
    build_daily_slip_for_date,
    get_daily_slip,
    list_daily_slips,
)

logger = logging.getLogger(__name__)


# Statuses that indicate the match is currently in-play.  Matches sitting
# in these statuses haven't been graded yet so they shouldn't show "PENDING"
# (which implies "hasn't kicked off") — they should show "LIVE" + score.
LIVE_STATUSES = {"1H", "HT", "2H", "ET", "P", "BT", "LIVE"}


def build_daily_slip_router(db, get_current_user, require_admin=None) -> APIRouter:
    router = APIRouter(prefix="/account", tags=["daily-slip"])

    async def _ensure_settled(slip: Optional[Dict[str, Any]]):
        """
        Lazily run the settle pipeline for any leg whose match has finished
        but isn't in `db.prediction_results` yet.  Without this, users open
        /account/betslips after a slip's matches have finished but get
        "PENDING" because the every-15m settle cron hasn't fired yet.

        Idempotent — `update_results_for_finished_matches` skips fixtures
        already in `prediction_results`.
        """
        if not slip or not slip.get("legs"):
            return
        api_key = os.environ.get("RAPIDAPI_KEY", "").strip()
        if not api_key:
            return
        fids_to_check = [int(leg.get("fixture_id") or 0) for leg in slip["legs"] if leg.get("fixture_id")]
        if not fids_to_check:
            return

        # Trigger the settle pipeline whenever ANY leg's kickoff was >=110 min
        # ago (a full match + slack) and we still have no `prediction_results`
        # row.  We deliberately do NOT rely on `db.matches.status` here — the
        # daily fixtures-sync only runs at 00:30 UTC, so a match that
        # kicked-off and finished after midnight can sit at status="NS"
        # locally for hours even though it's clearly over upstream.  The
        # settle function itself queries API-Sports live, so it will pull
        # the real current state.
        graded_fids = set()
        async for r in db.prediction_results.find(
            {"fixture_id": {"$in": fids_to_check}}, {"_id": 0, "fixture_id": 1}
        ):
            graded_fids.add(int(r["fixture_id"]))

        from datetime import datetime as _dt, timezone as _tz, timedelta as _td
        now = _dt.now(_tz.utc)
        finish_cutoff = now - _td(minutes=110)

        ungraded_finished = 0
        async for m in db.matches.find(
            {"fixture_id": {"$in": fids_to_check}},
            {"_id": 0, "fixture_id": 1, "date": 1, "status": 1},
        ):
            fid = int(m.get("fixture_id") or 0)
            if fid in graded_fids:
                continue
            d = m.get("date")
            if not d:
                continue
            try:
                ko = _dt.fromisoformat(str(d).replace("Z", "+00:00"))
            except Exception:
                continue
            if ko <= finish_cutoff:
                ungraded_finished += 1

        if ungraded_finished > 0:
            # Fire-and-forget — settling can take 10-60s depending on
            # API-Sports latency, and we don't want to block the user's
            # initial page load.  The next /history refresh (or the
            # 15-min cron) will pick up the freshly-graded results.
            try:
                from accuracy_tracker import update_results_for_finished_matches
                logger.info(
                    f"[daily-slip] background settle queued: {ungraded_finished} legs "
                    f"with kickoff >=110m ago and no prediction_results"
                )
                import asyncio as _asyncio
                _asyncio.create_task(
                    update_results_for_finished_matches(db, api_key, lookback_hours=24)
                )
            except Exception as e:
                logger.warning(f"lazy settle queue failed: {e}")

    async def _fetch_settlement_caches(
        all_fids: list,
        skip_live_snapshot: bool = False,
    ) -> Dict[str, Dict[int, Any]]:
        """
        Bulk-fetch the three caches used by `_apply_leg_settlement`:
          - prediction_results by fixture_id
          - db.matches.status by fixture_id
          - live snapshot by fixture_id (single API-Sports call, NOT per-slip)
        Returns {"by_fid": {...}, "match_status_by_fid": {...}, "live_by_fid": {...}}.
        Single round-trip per data source, regardless of how many slips need them.
        """
        by_fid: Dict[int, Dict[str, Any]] = {}
        match_status_by_fid: Dict[int, str] = {}
        live_by_fid: Dict[int, Dict[str, Any]] = {}
        if not all_fids:
            return {"by_fid": by_fid, "match_status_by_fid": match_status_by_fid, "live_by_fid": live_by_fid}

        import asyncio as _asyncio

        async def _pred_results():
            try:
                cur = db.prediction_results.find(
                    {"fixture_id": {"$in": all_fids}},
                    {"_id": 0, "fixture_id": 1, "actual_score": 1, "results": 1,
                     "market_outcomes": 1, "markets": 1, "settled_at": 1},
                )
                async for r in cur:
                    by_fid[int(r["fixture_id"])] = r
            except Exception as e:
                logger.debug(f"daily-slip prediction_results bulk: {e}")

        async def _match_statuses():
            try:
                cur = db.matches.find(
                    {"fixture_id": {"$in": all_fids}}, {"_id": 0, "fixture_id": 1, "status": 1}
                )
                async for r in cur:
                    match_status_by_fid[int(r["fixture_id"])] = (r.get("status") or "").upper()
            except Exception:
                pass

        async def _live_snap():
            if skip_live_snapshot:
                return
            try:
                api_key = os.environ.get("RAPIDAPI_KEY", "").strip()
                if not api_key:
                    return
                from live_snapshot import get_live_snapshot
                snap = await _asyncio.wait_for(
                    _asyncio.to_thread(get_live_snapshot, api_key),
                    timeout=2.5,
                )
                for k, v in (snap.get("fixtures") or {}).items():
                    try:
                        live_by_fid[int(k)] = v
                    except Exception:
                        pass
            except Exception as e:
                logger.debug(f"live snapshot fetch failed (continuing without overlay): {e}")

        # Fire all three concurrently — they're independent.
        await _asyncio.gather(_pred_results(), _match_statuses(), _live_snap())
        return {
            "by_fid": by_fid,
            "match_status_by_fid": match_status_by_fid,
            "live_by_fid": live_by_fid,
        }

    def _apply_leg_settlement_with_caches(
        slip: Dict[str, Any],
        caches: Dict[str, Dict[int, Any]],
    ) -> Dict[str, Any]:
        """Pure CPU walk — applies pre-fetched caches to a slip's legs.
        No DB / network calls.  Safe to invoke in a tight loop."""
        if not slip or not slip.get("legs"):
            return slip
        by_fid = caches["by_fid"]
        match_status_by_fid = caches["match_status_by_fid"]
        live_by_fid = caches["live_by_fid"]
        won = lost = void = pending = live = 0
        for leg in slip["legs"]:
            fid = int(leg.get("fixture_id") or 0)
            r = by_fid.get(fid)
            if r:
                outcomes = (
                    r.get("results") or r.get("market_outcomes") or r.get("markets") or []
                )
                verdict = None
                market_found_in_outcomes = False
                for o in outcomes:
                    if o.get("market_type") != leg.get("market_type"):
                        continue
                    market_found_in_outcomes = True
                    raw = o.get("outcome")
                    if isinstance(raw, bool):
                        verdict = "WON" if raw else "LOST"
                    elif isinstance(raw, str):
                        s = raw.upper()
                        if s in ("WIN", "WON", "HIT", "TRUE"):
                            verdict = "WON"
                        elif s in ("LOSS", "LOST", "MISS", "FALSE"):
                            verdict = "LOST"
                        elif s in ("VOID", "PUSH", "N/A"):
                            verdict = "VOID"
                    elif raw is None:
                        # outcome=None means the market is un-gradable
                        # (e.g. DNB push on draw, Corners/Cards not tracked).
                        verdict = "VOID"
                    if verdict:
                        break
                if not verdict:
                    if not market_found_in_outcomes:
                        # Match is graded but THIS market wasn't recorded —
                        # most likely accuracy_tracker doesn't grade it yet
                        # (Corners / Cards) OR HT score missing.  Show
                        # PENDING — not VOID.
                        leg["settlement"] = {
                            "status": "PENDING",
                            "actual_score": r.get("actual_score"),  # show FT score even though not graded
                            "note": "market not graded yet",
                        }
                        pending += 1
                        continue
                    verdict = "VOID"
                leg["settlement"] = {
                    "status": verdict,
                    "actual_score": r.get("actual_score"),
                    "settled_at": r.get("settled_at"),
                }
                if verdict == "WON":
                    won += 1
                elif verdict == "LOST":
                    lost += 1
                else:
                    void += 1
            elif fid in live_by_fid or match_status_by_fid.get(fid, "") in LIVE_STATUSES:
                lv = live_by_fid.get(fid) or {}
                leg["settlement"] = {
                    "status": "LIVE",
                    "minute": lv.get("minute"),
                    "score_str": lv.get("score_str"),
                    "match_status": lv.get("status") or match_status_by_fid.get(fid),
                    "home_red_cards": lv.get("home_red_cards", 0) or 0,
                    "away_red_cards": lv.get("away_red_cards", 0) or 0,
                    "red_card_events": lv.get("red_card_events") or [],
                }
                live += 1
            else:
                # Match hasn't kicked off yet OR finished but settle still
                # hasn't graded — both are "PENDING" from the user's view.
                leg["settlement"] = {"status": "PENDING"}
                pending += 1

        slip["leg_rollup"] = {
            "won": won,
            "lost": lost,
            "void": void,
            "live": live,
            "pending": pending,
            "total": len(slip["legs"]),
        }
        # Recompute slip-level status from leg rollup so it reflects today's
        # actual results (compile-time always says OPEN).
        if pending > 0 or live > 0:
            slip["status"] = "OPEN"
        elif lost == 0 and won > 0:
            slip["status"] = "WON"
        elif won == 0:
            slip["status"] = "LOST"
        else:
            slip["status"] = "SETTLED"
        return slip

    async def _attach_leg_settlement(slip: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Single-slip enrichment (kept as a thin wrapper around the bulk
        path so the `/today` endpoint stays unchanged).  Triggers the lazy
        settle pipeline, then fetches caches scoped to just this slip's fids."""
        if not slip or not slip.get("legs"):
            return slip
        await _ensure_settled(slip)
        fids = list({int(leg.get("fixture_id") or 0) for leg in slip["legs"] if leg.get("fixture_id")})
        if not fids:
            return slip
        caches = await _fetch_settlement_caches(fids)
        return _apply_leg_settlement_with_caches(slip, caches)

    async def _attach_leg_settlement_bulk(
        slips: list,
        skip_live_snapshot: bool = False,
    ) -> None:
        """Bulk variant — fetches all caches ONCE for all slips combined,
        then walks each slip applying the caches.  Eliminates the N×live-
        snapshot + N×prediction_results round-trip storm that pinned the
        old `/history` + `/roi` endpoints.

        `skip_live_snapshot=True` for `/roi` (historic slips don't need a
        LIVE overlay) to skip the only remaining network hop entirely.
        """
        if not slips:
            return
        all_fids: set = set()
        for s in slips:
            for leg in s.get("legs") or []:
                fid = leg.get("fixture_id")
                if fid:
                    try:
                        all_fids.add(int(fid))
                    except Exception:
                        pass
        if not all_fids:
            return
        caches = await _fetch_settlement_caches(list(all_fids), skip_live_snapshot=skip_live_snapshot)
        for s in slips:
            try:
                _apply_leg_settlement_with_caches(s, caches)
            except Exception as e:
                logger.debug(f"bulk settlement attach skipped one slip: {e}")

    @router.get("/daily-slip/today")
    async def daily_slip_today(current=Depends(get_current_user)):
        """Return today's curated slips: morning (always) + evening (if past 16:00 UTC).

        Iter 111 — Hardened against cold-cache 504s.  We bound the
        total request time to 14s; if `get_daily_slip` hasn't returned
        a slip in that window (auto-compile chain too slow) we fall
        back to whatever's already persisted in `db.daily_slips`
        rather than letting Cloudflare time us out at 60-100s.

        Response shape:
          {
            "today": "YYYY-MM-DD",
            "morning": {...slip...} | None,
            "evening": {...slip...} | None,
            # Back-compat: the morning slip is also unpacked at the top
            # level so existing clients keep working.
            "slip_id", "legs", "leg_rollup", ...
          }
        """
        import asyncio as _asyncio

        async def _read_slot(slot: str):
            try:
                return await _asyncio.wait_for(get_daily_slip(db, slot=slot), timeout=10.0)
            except _asyncio.TimeoutError:
                # Auto-compile is taking too long — serve the persisted
                # slip directly (may be None on first-ever cold cache).
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                # Trigger a background rebuild so the NEXT poll has it.
                try:
                    from daily_slip_compiler import build_daily_slip_for_date
                    _asyncio.create_task(build_daily_slip_for_date(db, today_str, slot=slot))
                except Exception:
                    pass
                slip_id = f"evening-{today_str}" if slot == "evening" else f"daily-{today_str}"
                return await db.daily_slips.find_one({"slip_id": slip_id}, {"_id": 0})

        morning, evening, smart = await _asyncio.gather(
            _read_slot("morning"), _read_slot("evening"), _read_slot("smart")
        )
        if not morning and not evening and not smart:
            raise HTTPException(status_code=503, detail="Slip compile in progress")
        # Settlement attach is best-effort; bound it tightly so a slow
        # API-Sports live snapshot can't pin the whole request.
        try:
            if morning:
                morning = await _asyncio.wait_for(_attach_leg_settlement(morning), timeout=4.0)
            if evening:
                evening = await _asyncio.wait_for(_attach_leg_settlement(evening), timeout=4.0)
            if smart:
                smart = await _asyncio.wait_for(_attach_leg_settlement(smart), timeout=4.0)
        except _asyncio.TimeoutError:
            logger.warning("[daily-slip] settlement attach exceeded 4s budget — serving without overlay")
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        # Back-compat: top-level fields mirror the morning slip.
        base = dict(morning) if morning else {}
        base.update({
            "today": now,
            "morning": morning,
            "evening": evening,
            "smart": smart,
        })
        return base

    @router.get("/daily-slip/history")
    async def daily_slip_history(
        days: int = Query(30, ge=1, le=180),
        current=Depends(get_current_user),
    ):
        """Last `days` of daily slips, newest first.  Includes both
        morning + evening slots when present.

        Iter 111 — Hardened against 504 on long histories.  The
        settlement attach pipeline is bounded by a 12s total budget
        across ALL slips; if it exceeds that, we return the slips
        without the leg-by-leg overlay so the user still sees their
        history rather than getting an error.

        Iter 127 (Feb 2026) — Replaced the per-slip loop with a
        single bulk fetch (one prediction_results query + one matches
        query + one live snapshot for ALL slips combined) which cuts
        cold p95 from ~12s to <2s and eliminates the 504s we were
        seeing on prod.
        """
        import asyncio as _asyncio
        slips = await list_daily_slips(db, days=days)

        try:
            await _asyncio.wait_for(_attach_leg_settlement_bulk(slips), timeout=8.0)
        except _asyncio.TimeoutError:
            logger.warning(
                f"[daily-slip] history bulk settlement exceeded 8s budget "
                f"(slips={len(slips)}, days={days}) — serving without per-leg overlay"
            )
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return {
            "today": now,
            "count": len(slips),
            "slips": slips,
        }

    @router.get("/daily-slip/roi")
    async def daily_slip_roi(
        days: int = Query(30, ge=1, le=180),
        current=Depends(get_current_user),
    ):
        """Aggregate per-slot ROI over the last N days.

        ROI is computed under a unit-stake (1u per slip) accumulator model:
          - Each slip has `combined_odds` set at compile time.
          - If every gradable leg WON → return = combined_odds (profit = combined_odds - 1).
          - If any leg LOST → stake lost (return = 0).
          - VOID legs don't change the slip's outcome but reduce combined
            odds by the void leg's implied odds (treated as @1.00).
          - Slips with any PENDING/LIVE leg are excluded from settled ROI.

        Returns one entry per slot: morning, evening, total.

        Iter 127 (Feb 2026) — Switched to bulk settlement fetch (one
        Mongo query for all fids + skip the live snapshot since history
        ROI doesn't need a LIVE overlay) + hard 8s outer timeout.
        Replaces the old per-slip loop that was the main 504 culprit.
        """
        import asyncio as _asyncio
        slips = await list_daily_slips(db, days=days)
        try:
            await _asyncio.wait_for(
                _attach_leg_settlement_bulk(slips, skip_live_snapshot=True),
                timeout=8.0,
            )
        except _asyncio.TimeoutError:
            logger.warning(
                f"[daily-slip] ROI bulk settlement exceeded 8s budget "
                f"(slips={len(slips)}, days={days}) — falling back to compile-time rollups"
            )

        # Compute ROI per slot.
        def _roi_for(slot_filter):
            stake_units = 0.0
            return_units = 0.0
            settled = 0
            won = 0
            lost = 0
            pending = 0
            for s in slips:
                if slot_filter and s.get("slot") != slot_filter:
                    continue
                # Only legacy slips (no slot field) count as morning.
                if not slot_filter:
                    pass
                rollup = s.get("leg_rollup") or {}
                p = rollup.get("pending", 0) or 0
                lv = rollup.get("live", 0) or 0
                if p > 0 or lv > 0:
                    pending += 1
                    continue
                # Settled-or-mixed slip (won + lost + void = total).
                won_legs = rollup.get("won", 0) or 0
                lost_legs = rollup.get("lost", 0) or 0
                void_legs = rollup.get("void", 0) or 0
                total_legs = rollup.get("total", 0) or 0
                if total_legs == 0:
                    continue
                stake_units += 1.0
                settled += 1
                if lost_legs > 0:
                    lost += 1
                    # accumulator lost → return 0
                    continue
                # All gradable legs won (voids count as 1.00 multiplier).
                if won_legs == 0 and void_legs == total_legs:
                    # entire slip voided → push, return stake
                    return_units += 1.0
                    continue
                won += 1
                # Recompute effective combined odds after voids.  Each leg's
                # implied odds is 1/p where p = leg.confidence/100.
                eff_odds = 1.0
                for leg in s.get("legs") or []:
                    settle = (leg.get("settlement") or {}).get("status")
                    if settle == "VOID":
                        continue  # voided leg → ×1.00
                    c = max(0.01, min(0.99, float(leg.get("confidence", 50)) / 100))
                    eff_odds *= 1.0 / c
                return_units += eff_odds
            roi_pct = (
                round((return_units - stake_units) / stake_units * 100, 1)
                if stake_units > 0 else None
            )
            return {
                "settled_slips": settled,
                "won_slips": won,
                "lost_slips": lost,
                "pending_slips": pending,
                "stake_units": round(stake_units, 2),
                "return_units": round(return_units, 2),
                "profit_units": round(return_units - stake_units, 2) if stake_units else 0,
                "roi_pct": roi_pct,
            }

        return {
            "days": days,
            "morning": _roi_for("morning"),
            "evening": _roi_for("evening"),
            "smart":   _roi_for("smart"),
            "all": _roi_for(None),
        }

    return router


def build_daily_slip_admin_router(db) -> APIRouter:
    """Admin-only endpoint to manually rebuild a slip — wired separately so
    it picks up the existing admin auth on /api/admin/*."""
    router = APIRouter(prefix="/admin/daily-slip", tags=["admin-daily-slip"])

    @router.post("/rebuild")
    async def rebuild_slip(date: Optional[str] = None, slot: str = "morning"):
        slip = await build_daily_slip_for_date(db, date_str=date, slot=slot)
        return {
            "success": True,
            "slip_id": slip["slip_id"],
            "slot": slip.get("slot", slot),
            "date": slip["date"],
            "legs_count": slip["legs_count"],
            "avg_leg_confidence": slip["avg_leg_confidence"],
            "combined_odds": slip["combined_odds"],
        }

    @router.get("/learning")
    async def slip_learning_view():
        """Iter 86 — Inspect the slip-learning gate state.

        Returns the current adaptive floor, every (market, league,
        bucket) signature with sample size + hit-rate, and which ones
        the gate is rejecting/admitting from future slips.
        """
        from slip_learning import slip_learning_insights
        return await slip_learning_insights(db)

    return router
