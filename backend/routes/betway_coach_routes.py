"""
Iter 202 — Betway Bet Coach routes.

Endpoints (mounted under ``/api/coach``):

* ``POST   /coach/slips``                — create a new slip (manual entry).
* ``GET    /coach/slips``                — list the current user's open slips
                                            with live evaluation.
* ``GET    /coach/slips/{slip_id}``      — full slip detail + per-leg
                                            traffic lights + safer-parlay
                                            swap suggestion.
* ``DELETE /coach/slips/{slip_id}``      — remove a slip (e.g. cashed out).
* ``POST   /coach/slips/{slip_id}/cashout`` — mark slip as cashed out (price).
* ``POST   /coach/slips/{slip_id}/cashout-offer`` — update Betway's
                                            current cashout offer.
* ``GET    /coach/health``               — coach engine health probe.

Auth: every route requires a logged-in NDAKUBET user (Iter 113 JWT).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Body
from pydantic import BaseModel, Field

from betway_coach_engine import (
    evaluate_slip, find_safer_alternative,
    slip_evaluation_to_dict, leg_evaluation_to_dict,
)

logger = logging.getLogger(__name__)


COACH_SLIPS_COL = "betway_coach_slips"
COACH_HISTORY_COL = "betway_coach_history"


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class LegIn(BaseModel):
    home_team: str
    away_team: str
    market: str
    selection: str
    odds: float = Field(gt=1.0)
    kickoff_at: Optional[datetime] = None
    fixture_id: Optional[int] = None


class SlipIn(BaseModel):
    legs: List[LegIn] = Field(min_length=1, max_length=20)
    stake: float = Field(gt=0)
    stake_currency: str = "KES"
    potential_payout: Optional[float] = None
    placed_at: Optional[datetime] = None
    source: str = "manual"
    cashout_offered: Optional[float] = None


class CashoutOfferIn(BaseModel):
    cashout_offered: float = Field(ge=0)


class CashedOutIn(BaseModel):
    cashout_taken: float = Field(ge=0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _name_norm(s: str) -> str:
    # Iter 203h — delegate to shared module.
    from team_name_matching import name_norm
    return name_norm(s)


def _strong_tokens(name: str) -> set:
    from team_name_matching import strong_tokens
    return strong_tokens(name)


def _name_match(a: str, b: str) -> bool:
    """Iter 203h — delegates to the shared fuzzy matcher so live-stats,
    settled-fixture, and slip-leg lookups all agree on team identity."""
    from team_name_matching import name_match
    return name_match(a, b)


async def _find_live_prediction(db, leg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Map a slip leg to a live-engine prediction (or None)."""
    if leg.get("fixture_id"):
        row = await db.live_next_goal_last.find_one(
            {"fixture_id": int(leg["fixture_id"])}, {"_id": 0}
        )
        if row:
            return _row_to_prediction(row)

    # Fuzzy lookup by team names against the v1.3 poller's cache.
    cursor = db.live_next_goal_last.find({}, {"_id": 0})
    async for row in cursor:
        if _name_match(leg.get("home_team", ""), row.get("home_team", "")) and \
           _name_match(leg.get("away_team", ""), row.get("away_team", "")):
            return _row_to_prediction(row)

    # Iter 203b fallback — the v1.3 poller iterates *only* API-Sports
    # live fixtures, so matches that exist only on BetsAPI never land in
    # `live_next_goal_last`.  Try BetsAPI inplay directly and run the
    # engine on the live snapshot.
    try:
        from betsapi_live_stats import fetch_live_stats_with_meta
        meta = await asyncio.to_thread(
            fetch_live_stats_with_meta,
            leg.get("home_team", ""), leg.get("away_team", "")
        )
    except Exception as e:
        logger.debug(f"BetsAPI inplay fallback errored: {e}")
        meta = None
    if not meta:
        # Iter 203f final fallback — match may have finished (FT/AET) and
        # dropped off both API-Sports `/fixtures?live` and BetsAPI
        # `/events/inplay`.  Reach into the daily fixtures endpoint to
        # settle 1H + full-match markets from the final + HT scores.
        try:
            from settled_fixture_finder import find_settled_fixture
            settled = await asyncio.to_thread(
                find_settled_fixture,
                leg.get("home_team", ""), leg.get("away_team", "")
            )
        except Exception as e:
            logger.debug(f"Settled-fixture finder errored: {e}")
            settled = None
        return settled
    try:
        from live_next_goal_engine import MatchSnapshot, predict
        # Normalise BetsAPI's {0: home, 1: away} into engine TeamLiveStats.
        # The keys already match what the engine expects.
        from routes.live_next_goal_routes import _normalise_team_stats
        home_stats = _normalise_team_stats(meta["stats"].get(0, {}) or {})
        away_stats = _normalise_team_stats(meta["stats"].get(1, {}) or {})
        snap = MatchSnapshot(
            fixture_id=0,
            minute=int(meta.get("minute") or 0),
            status=meta.get("status") or "LIVE",
            home_team=leg.get("home_team", ""),
            away_team=leg.get("away_team", ""),
            score_home=int(meta["score"]["home"]),
            score_away=int(meta["score"]["away"]),
            home=home_stats,
            away=away_stats,
        )
        pred = predict(snap)
        pred["score"] = {"home": snap.score_home, "away": snap.score_away}
        pred["minute"] = snap.minute
        pred["status"] = snap.status
        pred["data_source"] = "betsapi_inline"
        if meta.get("ht_score") is not None:
            pred["ht_score"] = meta["ht_score"]
        return pred
    except Exception as e:
        logger.warning(f"BetsAPI inline prediction failed: {e}")
        return None


import asyncio  # used by the inline fallback above


def _row_to_prediction(row: Dict[str, Any]) -> Dict[str, Any]:
    pred = row.get("prediction") or {}
    pred["score"] = {"home": row.get("score_home", 0), "away": row.get("score_away", 0)}
    pred["minute"] = row.get("minute", 0)
    pred["status"] = row.get("status")
    if row.get("ht_score") is not None:
        pred["ht_score"] = row["ht_score"]
    # Mark FT/AET/PEN snapshots as definitively settled so the coach
    # auto-settle hook moves the slip into the lifetime history ledger.
    if (row.get("status") or "").upper() in {"FT", "AET", "PEN", "AWD", "WO"}:
        pred["settled"] = True
    return pred


async def _fetch_safer_candidates(db) -> List[Dict[str, Any]]:
    """
    Pull pre-compiled high-confidence picks from the Halftime Week's Best,
    Daily Double, and Double Chance compilers — they're already the
    *cream* of the prediction backlog and make great safer-leg swaps.
    """
    out: List[Dict[str, Any]] = []
    now = _now()

    # Halftime betslip — daily snapshot.
    try:
        ht = await db.halftime_betslip_daily.find_one({}, sort=[("created_at", -1)])
        if ht:
            for p in (ht.get("picks") or [])[:30]:
                ko = p.get("kickoff_at") or p.get("ko") or p.get("commence_time")
                conf = p.get("confidence_pct") or p.get("confidence") or 0
                out.append({
                    "fixture_id": p.get("fixture_id"),
                    "home_team": p.get("home_team") or p.get("home"),
                    "away_team": p.get("away_team") or p.get("away"),
                    "kickoff_at": ko,
                    "market": p.get("market", "Halftime"),
                    "selection": p.get("selection") or p.get("pick"),
                    "odds": p.get("odds") or 1.85,
                    "confidence_pct": float(conf or 0),
                    "reason": p.get("reason") or p.get("rationale") or "Halftime Week's Best pick",
                    "source": "halftime",
                })
    except Exception as e:
        logger.debug(f"safer pool halftime: {e}")

    # Double Chance — daily snapshot.
    try:
        dc = await db.double_chance_betslip_daily.find_one({}, sort=[("created_at", -1)])
        if dc:
            for p in (dc.get("picks") or [])[:30]:
                ko = p.get("kickoff_at") or p.get("ko")
                conf = p.get("confidence_pct") or p.get("confidence") or 0
                out.append({
                    "fixture_id": p.get("fixture_id"),
                    "home_team": p.get("home_team") or p.get("home"),
                    "away_team": p.get("away_team") or p.get("away"),
                    "kickoff_at": ko,
                    "market": "Double Chance",
                    "selection": p.get("selection") or p.get("pick"),
                    "odds": p.get("odds") or 1.45,
                    "confidence_pct": float(conf or 0),
                    "reason": p.get("reason") or "Double Chance Daily 25",
                    "source": "double_chance",
                })
    except Exception as e:
        logger.debug(f"safer pool dc: {e}")

    # Drop picks whose kickoff already passed by > 15 min — they're not
    # actionable for a swap.
    actionable: List[Dict[str, Any]] = []
    for c in out:
        ko = c.get("kickoff_at")
        if isinstance(ko, datetime):
            if ko.tzinfo is None:
                ko = ko.replace(tzinfo=timezone.utc)
            if (ko - now).total_seconds() < -900:
                continue
        actionable.append(c)
    return actionable


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

def build_coach_router(db, user_dep) -> APIRouter:
    router = APIRouter(prefix="/coach", tags=["Betway Coach"])

    @router.get("/health")
    async def health() -> Dict[str, Any]:
        return {"ok": True, "engine_version": "betway-coach-v1.1.0"}

    # ── Upcoming Betway events + NDAKUBET predictions ───────────────────
    @router.get("/upcoming")
    async def get_upcoming(day: str = "today",
                           user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        """
        Returns Betway's upcoming event list for ``today`` or ``tomorrow``,
        cross-matched with NDAKUBET's schedule predictions (API-Sports
        primary, BetsAPI fallback).

        Result is cached in ``betway_upcoming_cache`` for 30 min so
        consecutive page loads don't trigger a fresh Playwright run.
        """
        if day not in ("today", "tomorrow"):
            raise HTTPException(status_code=400, detail="day must be today|tomorrow")

        cache_key = f"upcoming:{day}"
        cutoff = _now() - timedelta(minutes=30)
        cached = await db.betway_upcoming_cache.find_one(
            {"key": cache_key, "fetched_at": {"$gte": cutoff}}, {"_id": 0}
        )
        if cached and cached.get("payload"):
            return cached["payload"]

        # Scrape Betway upcoming.
        try:
            from betway_upcoming_scraper import fetch_upcoming
            scraped = await fetch_upcoming(day=day)
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"Upcoming scraper failed: {e}")

        events = scraped.get("events") or []

        # Cross-match with NDAKUBET schedule for the target date.
        target_date = (_now() + timedelta(days=0 if day == "today" else 1)).strftime("%Y-%m-%d")
        sched = []
        try:
            sched_doc = await db.matches.find(
                {"date": target_date},
                {"_id": 0, "match_id": 1, "home_team": 1, "away_team": 1,
                 "league_name": 1, "league_country": 1, "kickoff": 1,
                 "kick_off_utc": 1, "ml_prediction": 1, "ai_prediction": 1,
                 "predicted_market": 1, "confidence": 1, "ai_confidence": 1,
                 "predicted_score": 1, "outcome": 1},
            ).to_list(length=2000)
            sched = sched_doc
        except Exception as e:
            logger.warning(f"upcoming: schedule lookup failed: {e}")

        # Build a fast index keyed by normalised home+away.
        def norm(s: str) -> str:
            return (s or "").lower().strip().replace(".", "").replace("-", " ")

        idx = {}
        for m in sched:
            k = f"{norm(m.get('home_team'))}|{norm(m.get('away_team'))}"
            idx[k] = m

        enriched: List[Dict[str, Any]] = []
        for ev in events:
            k = f"{norm(ev.get('home_team'))}|{norm(ev.get('away_team'))}"
            sched_row = idx.get(k)
            # Fuzzy fallback (contain match).
            if not sched_row:
                h, a = norm(ev.get("home_team")), norm(ev.get("away_team"))
                for kk, mm in idx.items():
                    if h and a and h in kk and a in kk:
                        sched_row = mm
                        break
            prediction = None
            source = "betway_only"
            if sched_row:
                source = "ndakubet+betway"
                prediction = {
                    "match_id": sched_row.get("match_id"),
                    "league": sched_row.get("league_name"),
                    "country": sched_row.get("league_country"),
                    "kickoff": sched_row.get("kickoff") or sched_row.get("kick_off_utc"),
                    "ml_pick": sched_row.get("ml_prediction") or sched_row.get("ai_prediction"),
                    "market": sched_row.get("predicted_market"),
                    "predicted_score": sched_row.get("predicted_score"),
                    "confidence_pct": sched_row.get("confidence") or sched_row.get("ai_confidence"),
                    "outcome": sched_row.get("outcome"),
                }
            enriched.append({**ev, "prediction": prediction, "source": source})

        payload = {
            "day": day,
            "date": target_date,
            "count": len(enriched),
            "events": enriched,
            "fetched_at": _now().isoformat(),
            "scraper_ok": scraped.get("ok"),
            "scraper_message": scraped.get("message"),
        }
        # Cache.
        await db.betway_upcoming_cache.update_one(
            {"key": cache_key},
            {"$set": {"key": cache_key, "fetched_at": _now(), "payload": payload}},
            upsert=True,
        )
        return payload

    # ── Hit-rate / self-learning tracker ────────────────────────────────
    @router.get("/hit-rate")
    async def hit_rate(user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        """
        Aggregate the user's coach memory.

        For every settled slip (won, lost, cashed_out), we track:
          - The coach's last *recommendation* and *combined probability*
          - Whether the slip *actually* landed (per Betway settlement)
          - Per-market hit-rate (1X2, BTTS, Over/Under, etc.)

        We use this for self-learning — markets where the engine
        consistently overestimates probability get a calibration nudge
        on subsequent predictions.
        """
        hist_cursor = db[COACH_HISTORY_COL].find(
            {"user_id": user["id"]}, {"_id": 0},
            sort=[("settled_at", -1)],
        )
        rows: List[Dict[str, Any]] = await hist_cursor.to_list(length=500)

        total = len(rows)
        wins = sum(1 for r in rows if r.get("outcome") == "won")
        losses = sum(1 for r in rows if r.get("outcome") == "lost")
        cashed = sum(1 for r in rows if r.get("outcome") == "cashed_out")

        # Per-market accuracy.
        by_market: Dict[str, Dict[str, int]] = {}
        for r in rows:
            for leg in (r.get("legs") or []):
                mk = (leg.get("market") or "Unknown").strip()
                b = by_market.setdefault(mk, {"total": 0, "won": 0, "lost": 0})
                b["total"] += 1
                if leg.get("status") == "won":
                    b["won"] += 1
                elif leg.get("status") == "lost":
                    b["lost"] += 1
        for mk, b in by_market.items():
            b["hit_rate_pct"] = round(100.0 * b["won"] / max(b["total"], 1), 1)

        # Coach recommendation accuracy.
        rec_stats: Dict[str, Dict[str, int]] = {}
        for r in rows:
            ev = r.get("last_evaluation") or {}
            rec = ev.get("recommendation") or "?"
            outc = r.get("outcome") or "?"
            b = rec_stats.setdefault(rec, {"total": 0, "won": 0, "lost": 0, "cashed_out": 0})
            b["total"] += 1
            if outc in b:
                b[outc] += 1
        for rec, b in rec_stats.items():
            b["hit_rate_pct"] = round(100.0 * b["won"] / max(b["total"], 1), 1)

        # ROI calculation (assumes uniform stake or uses stored stake).
        roi_net = 0.0
        total_stake = 0.0
        for r in rows:
            stake = float(r.get("stake") or 0)
            payout = float(r.get("potential_payout") or 0)
            cashed_amt = float(r.get("cashout_taken") or 0)
            total_stake += stake
            if r.get("outcome") == "won":
                roi_net += (payout - stake)
            elif r.get("outcome") == "lost":
                roi_net -= stake
            elif r.get("outcome") == "cashed_out":
                roi_net += (cashed_amt - stake)
        roi_pct = (roi_net / total_stake * 100) if total_stake > 0 else 0.0

        return {
            "summary": {
                "total_settled_slips": total,
                "won": wins,
                "lost": losses,
                "cashed_out": cashed,
                "win_rate_pct": round(100.0 * wins / max(total, 1), 1),
                "roi_currency": rows[0].get("stake_currency") if rows else "USD",
                "roi_net": round(roi_net, 2),
                "roi_pct": round(roi_pct, 1),
            },
            "by_market": [
                {"market": m, **stats} for m, stats in sorted(by_market.items(), key=lambda kv: -kv[1]["total"])
            ],
            "by_recommendation": [
                {"recommendation": r, **stats} for r, stats in rec_stats.items()
            ],
            "recent": [
                {
                    "id": r.get("id"),
                    "settled_at": (r.get("settled_at").isoformat() if isinstance(r.get("settled_at"), datetime) else r.get("settled_at")),
                    "outcome": r.get("outcome"),
                    "stake": r.get("stake"),
                    "currency": r.get("stake_currency"),
                    "n_legs": len(r.get("legs") or []),
                    "last_recommendation": (r.get("last_evaluation") or {}).get("recommendation"),
                }
                for r in rows[:20]
            ],
        }

    @router.post("/sync-from-betway")
    async def sync_from_betway(user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        """
        Best-effort: log into Betway with the configured credentials,
        scrape the My Bets page, and upsert each slip into the user's
        coach inbox.  Returns the scraper status so the UI can surface
        failure modes (CAPTCHA, IP block, layout drift).
        """
        try:
            from betway_my_bets_scraper import fetch_my_open_bets
        except Exception as e:
            raise HTTPException(status_code=503, detail=f"Scraper module unavailable: {e}")

        scraper_res = await fetch_my_open_bets(debug=False)
        synced = 0
        for s in scraper_res.get("slips") or []:
            legs = s.get("legs") or []
            if not legs:
                continue
            # De-dup by external_ref or by leg-fingerprint.
            fp = s.get("external_ref") or "|".join(
                f"{l.get('home_team')}-{l.get('away_team')}-{l.get('market')}-{l.get('selection')}"
                for l in legs
            )
            existing = await db[COACH_SLIPS_COL].find_one(
                {"user_id": user["id"], "source": "betway_scraper", "fingerprint": fp,
                 "status": "open"},
                {"_id": 0},
            )
            if existing:
                # Just refresh cashout_offered on a re-sync.
                if s.get("cashout_offered") is not None:
                    await db[COACH_SLIPS_COL].update_one(
                        {"id": existing["id"]},
                        {"$set": {"cashout_offered": s["cashout_offered"], "updated_at": _now()}},
                    )
                continue
            slip_id = str(uuid.uuid4())
            product_odds = 1.0
            for i, leg in enumerate(legs):
                leg["status"] = "open"
                leg["leg_index"] = i
                product_odds *= float(leg.get("odds", 1.0))
            stake = s.get("stake") or 0
            payout = s.get("potential_payout") or round(stake * product_odds, 2)
            await db[COACH_SLIPS_COL].insert_one({
                "id": slip_id,
                "user_id": user["id"],
                "source": "betway_scraper",
                "external_ref": s.get("external_ref"),
                "fingerprint": fp,
                "placed_at": _now(),
                "stake": stake,
                "stake_currency": s.get("stake_currency", "USD"),
                "potential_payout": payout,
                "cashout_offered": s.get("cashout_offered"),
                "legs": legs,
                "status": "open",
                "created_at": _now(),
                "updated_at": _now(),
            })
            synced += 1
        return {
            "ok": scraper_res.get("ok", False),
            "message": scraper_res.get("message", ""),
            "scraped_count": len(scraper_res.get("slips") or []),
            "newly_synced": synced,
        }


    @router.post("/slips")
    async def create_slip(payload: SlipIn,
                          user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        slip_id = str(uuid.uuid4())
        legs = []
        product_odds = 1.0
        for i, leg in enumerate(payload.legs):
            d = leg.model_dump()
            d["status"] = "open"
            d["leg_index"] = i
            legs.append(d)
            product_odds *= leg.odds

        payout = payload.potential_payout
        if payout is None:
            payout = round(payload.stake * product_odds, 2)

        doc = {
            "id": slip_id,
            "user_id": user["id"],
            "source": payload.source,
            "placed_at": payload.placed_at or _now(),
            "stake": payload.stake,
            "stake_currency": payload.stake_currency,
            "potential_payout": payout,
            "cashout_offered": payload.cashout_offered,
            "legs": legs,
            "status": "open",
            "created_at": _now(),
            "updated_at": _now(),
        }
        await db[COACH_SLIPS_COL].insert_one(doc)
        return await _evaluate_and_serialise(db, doc)

    @router.get("/slips")
    async def list_slips(user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        rows = await db[COACH_SLIPS_COL].find(
            {"user_id": user["id"], "status": "open"},
            {"_id": 0},
            sort=[("placed_at", -1)],
        ).to_list(length=50)
        out = []
        for r in rows:
            out.append(await _evaluate_and_serialise(db, r, include_swap=False))
        return {"count": len(out), "slips": out}

    @router.get("/slips/{slip_id}")
    async def slip_detail(slip_id: str,
                          user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        row = await db[COACH_SLIPS_COL].find_one(
            {"id": slip_id, "user_id": user["id"]}, {"_id": 0}
        )
        if not row:
            raise HTTPException(status_code=404, detail="Slip not found")
        return await _evaluate_and_serialise(db, row, include_swap=True)

    @router.delete("/slips/{slip_id}")
    async def delete_slip(slip_id: str,
                          user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        res = await db[COACH_SLIPS_COL].delete_one({"id": slip_id, "user_id": user["id"]})
        if not res.deleted_count:
            raise HTTPException(status_code=404, detail="Slip not found")
        return {"ok": True}

    @router.post("/slips/{slip_id}/cashout-offer")
    async def update_cashout(slip_id: str,
                             payload: CashoutOfferIn,
                             user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        res = await db[COACH_SLIPS_COL].update_one(
            {"id": slip_id, "user_id": user["id"]},
            {"$set": {"cashout_offered": payload.cashout_offered, "updated_at": _now()}},
        )
        if not res.matched_count:
            raise HTTPException(status_code=404, detail="Slip not found")
        row = await db[COACH_SLIPS_COL].find_one({"id": slip_id, "user_id": user["id"]}, {"_id": 0})
        return await _evaluate_and_serialise(db, row, include_swap=True)

    @router.post("/slips/{slip_id}/cashout")
    async def take_cashout(slip_id: str,
                           payload: CashedOutIn,
                           user: Dict[str, Any] = Depends(user_dep)) -> Dict[str, Any]:
        res = await db[COACH_SLIPS_COL].update_one(
            {"id": slip_id, "user_id": user["id"]},
            {"$set": {
                "status": "cashed_out",
                "cashout_taken": payload.cashout_taken,
                "settled_at": _now(),
                "updated_at": _now(),
            }},
        )
        if not res.matched_count:
            raise HTTPException(status_code=404, detail="Slip not found")
        # Append to history for coach memory.
        slip = await db[COACH_SLIPS_COL].find_one({"id": slip_id}, {"_id": 0})
        await db[COACH_HISTORY_COL].insert_one({
            **slip,
            "outcome": "cashed_out",
            "history_id": str(uuid.uuid4()),
        })
        return {"ok": True}

    async def _maybe_settle_slip(db, slip: Dict[str, Any], se, preds: List[Optional[Dict[str, Any]]]) -> None:
        """Auto-settle the slip into the lifetime history ledger.

        Iter 203h — *partial-settle* semantics.  A leg is **resolved**
        when its current_p is 0.0 or 1.0 AND the underlying prediction
        comes from a settled source (FT settled-fixture finder OR a 1st-
        half market locked by HT score).  A leg is **unsupported** when
        the engine couldn't map its market (current_p is None) *despite*
        the underlying match being settled (FT) — these are recorded as
        ``unsupported`` and excluded from the parlay outcome, instead of
        blocking the whole slip from being moved to history.  A leg with
        an *open / in-play* match keeps the slip on the Open list.
        """
        legs_eval = list(se.legs)
        if not legs_eval:
            return

        per_leg_outcomes: List[Dict[str, Any]] = []
        any_open = False
        for leg_ev, pred, leg_def in zip(legs_eval, preds, slip.get("legs") or []):
            p = leg_ev.current_probability
            settled_ft = bool(pred and pred.get("settled"))
            market_lc = (leg_def.get("market") or "").lower()
            is_first_half = (
                "1st half" in market_lc or "first half" in market_lc
                or " 1h" in market_lc or "ht " in market_lc
            )
            ht_locked = bool(
                pred and (pred.get("ht_score") or {}).get("home") is not None
                and int(pred.get("minute") or 0) >= 45
                and is_first_half
            )

            base_row = {
                "leg_index": leg_ev.leg_index,
                "home_team": leg_ev.home_team,
                "away_team": leg_ev.away_team,
                "market": leg_ev.market,
                "selection": leg_ev.selection,
                "odds": leg_ev.odds,
                "final_score": (pred or {}).get("score"),
                "ht_score": (pred or {}).get("ht_score"),
                "match_status": (pred or {}).get("status"),
            }

            if p is None:
                # The market couldn't be mapped to the engine.  If the
                # underlying match is settled we still keep moving — flag
                # this leg "unsupported" so the user sees it on the
                # history record without blocking the rest.  If the match
                # isn't settled, keep the slip Open.
                if settled_ft:
                    per_leg_outcomes.append({**base_row, "status": "unsupported"})
                    continue
                any_open = True
                continue

            if not (settled_ft or ht_locked):
                # The leg has a live probability but isn't definitively
                # resolved yet (in-play).
                any_open = True
                continue

            if p >= 1.0:
                per_leg_outcomes.append({**base_row, "status": "won"})
            elif p <= 0.0:
                per_leg_outcomes.append({**base_row, "status": "lost"})
            else:
                # HT-locked / FT-locked legs always resolve to 0 or 1.
                # Anything in-between is a bug elsewhere — keep the slip
                # Open so we don't bake bad data into the ledger.
                any_open = True

        if any_open:
            return
        if not per_leg_outcomes:
            return

        # Parlay outcome: WON iff every *resolved* (won/lost) leg won AND
        # there are no lost legs.  Unsupported legs are excluded from
        # parlay math — they're tracked but don't decide the bet.
        resolved = [l for l in per_leg_outcomes if l["status"] in ("won", "lost")]
        unsupported_count = sum(1 for l in per_leg_outcomes if l["status"] == "unsupported")
        if not resolved:
            # Every leg is unsupported — nothing meaningful to record.
            return
        any_lost = any(l["status"] == "lost" for l in resolved)
        if unsupported_count and not any_lost:
            slip_outcome = "partial"        # some legs uncountable
        elif any_lost:
            slip_outcome = "lost"
        else:
            slip_outcome = "won"

        stake = float(slip.get("stake") or 0)
        payout = float(slip.get("potential_payout") or 0)
        history_doc = {
            "id": slip["id"],
            "user_id": slip["user_id"],
            "source": slip.get("source", "manual"),
            "external_ref": slip.get("external_ref"),
            "placed_at": slip.get("placed_at"),
            "settled_at": _now(),
            "stake": stake,
            "stake_currency": slip.get("stake_currency", "USD"),
            "potential_payout": payout,
            "outcome": slip_outcome,
            "unsupported_leg_count": unsupported_count,
            "resolved_leg_count": len(resolved),
            "legs": per_leg_outcomes,
            "last_evaluation": {
                "combined_probability_pct": se.combined_probability * 100,
                "recommendation": se.recommendation,
                "risk_summary": se.risk_summary,
            },
        }
        try:
            await db[COACH_HISTORY_COL].update_one(
                {"id": slip["id"]},
                {"$set": history_doc},
                upsert=True,
            )
            await db[COACH_SLIPS_COL].update_one(
                {"id": slip["id"]},
                {"$set": {"status": "settled", "settled_at": _now(),
                          "final_outcome": slip_outcome, "updated_at": _now()}},
            )
            won = sum(1 for l in resolved if l["status"] == "won")
            logger.info(
                f"Coach: slip {slip['id']} auto-settled as {slip_outcome.upper()} "
                f"({won}/{len(resolved)} legs won, {unsupported_count} unsupported)."
            )
        except Exception as e:
            logger.warning(f"Coach auto-settle persist failed for {slip['id']}: {e}")


    async def _evaluate_and_serialise(db, slip: Dict[str, Any],
                                      include_swap: bool = True) -> Dict[str, Any]:
        # Build leg predictions in order.
        legs = slip.get("legs") or []
        preds: List[Optional[Dict[str, Any]]] = []
        for leg in legs:
            preds.append(await _find_live_prediction(db, leg))

        se = evaluate_slip(slip, preds)

        # Iter 203f — auto-settle the slip once every leg has reached a
        # definitive 0/1 outcome (either from a 1H half-time settlement
        # or from the FT settled-fixture finder).  Once settled we move
        # the slip into the lifetime history collection so the user
        # always sees a clean separation between Open and Settled bets,
        # and the W/L/ROI ledger keeps a permanent record.
        if slip.get("status") == "open":
            await _maybe_settle_slip(db, slip, se, preds)

        out = {
            "id": slip["id"],
            "user_id": slip["user_id"],
            "source": slip.get("source", "manual"),
            "placed_at": (slip.get("placed_at") or _now()).isoformat() if isinstance(slip.get("placed_at"), datetime) else slip.get("placed_at"),
            "stake": slip.get("stake"),
            "stake_currency": slip.get("stake_currency"),
            "potential_payout": slip.get("potential_payout"),
            "status": slip.get("status", "open"),
            "evaluation": slip_evaluation_to_dict(se),
        }

        if include_swap:
            # Find safer alternatives for any red leg.
            red_legs = [le for le in se.legs if le.traffic_light == "red"]
            if red_legs:
                candidates = await _fetch_safer_candidates(db)
                swaps = []
                for rl in red_legs[:3]:                 # cap to 3 swaps
                    s = find_safer_alternative(rl, candidates)
                    if s:
                        swaps.append(s)
                out["safer_parlay_swaps"] = swaps
            else:
                out["safer_parlay_swaps"] = []
        return out

    return router
