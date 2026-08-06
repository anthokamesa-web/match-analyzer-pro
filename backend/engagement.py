"""
Iter 98 — Engagement features module
====================================

Bundles four new endpoints into one file to keep `server.py` from
ballooning further:

1. **Acca ROI tracking** — `/acca/place`, `/acca/roi`, `/acca/recent`.
   Records a placed HT-BTTS slip and computes real-world ROI once all
   legs settle in `prediction_results`.

2. **Followed teams** — `/me/followed-teams` GET/POST/DELETE. Stars
   teams the user wants notifications for. The frontend service worker
   polls `/live/now-playing` and fires browser notifications when a
   followed team appears in the live list.

3. **Tournament Hub** — `/tournaments/active`, `/tournaments/{slug}`.
   Auto-detects which of the international windows (UCL, Europa,
   Conference, Nations League, World Cup, AFCON, Euro, Club WC) has
   matches in the next 14 days, returns standings + bracket + winner
   odds.

4. **SHAP-style "why" panel** — `/predictions/{fid}/why?market=…`.
   Exposes the per-adjustment breakdown for one market: base model
   probability → calibration shrink → posterior shrink → lineup fade →
   precision tuning → final confidence. Sources the existing
   `rationale` string when no granular trail exists.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Backend constants — mirror those in server.py for the Tournament Hub
TOURNAMENT_LEAGUES: Dict[str, Dict[str, Any]] = {
    "champions-league":  {"id": 2,   "name": "UEFA Champions League",      "type": "club",   "flag": "🏆"},
    "europa-league":     {"id": 3,   "name": "UEFA Europa League",         "type": "club",   "flag": "🥈"},
    "conference-league": {"id": 848, "name": "UEFA Europa Conference League","type": "club", "flag": "🥉"},
    "nations-league":    {"id": 5,   "name": "UEFA Nations League",        "type": "national","flag": "🇪🇺"},
    "world-cup":         {"id": 1,   "name": "FIFA World Cup",             "type": "national","flag": "🌍"},
    "afcon":             {"id": 6,   "name": "Africa Cup of Nations",      "type": "national","flag": "🌍"},
    "euro":              {"id": 4,   "name": "UEFA Euro Championship",     "type": "national","flag": "🇪🇺"},
    "copa-america":      {"id": 9,   "name": "Copa America",               "type": "national","flag": "🌎"},
    "club-world-cup":    {"id": 15,  "name": "FIFA Club World Cup",        "type": "club",    "flag": "🌍"},
}


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------
class AccaLegInput(BaseModel):
    fixture_id: int
    home_team: str
    away_team: str
    market_type: str
    prediction: str
    confidence: float


class AccaPlacementInput(BaseModel):
    legs: List[AccaLegInput] = Field(..., min_length=2, max_length=10)
    combined_probability_pct: Optional[float] = None
    implied_odds: Optional[float] = None
    stake: Optional[float] = 0.0  # currency-agnostic


class FollowedTeamInput(BaseModel):
    team_id: int
    team_name: str


class LanguageInput(BaseModel):
    language: str = Field(min_length=2, max_length=8)


class CurrencyInput(BaseModel):
    currency: str = Field(min_length=3, max_length=4)


class PreferencesInput(BaseModel):
    """Iter 109 — UX-level toggles surfaced on /account.  Each field is
    optional so callers can patch one toggle at a time."""
    goal_alerts_enabled: Optional[bool] = None
    goal_sound_enabled: Optional[bool] = None
    goal_push_enabled: Optional[bool] = None


# ---------------------------------------------------------------------------
def build_engagement_router(db, get_current_user):
    """Return an APIRouter mounted under `/api`.  All endpoints below
    sit at `/api/...` once the parent server includes this router."""
    router = APIRouter()

    # =====================================================================
    # 1. ACCA ROI TRACKING
    # =====================================================================
    @router.post("/acca/place")
    async def place_acca(
        body: AccaPlacementInput,
        user: Dict = Depends(get_current_user),
    ):
        """Record an HT-BTTS Acca placement. Outcome is settled async by
        a cron job once every leg's prediction_results row arrives."""
        doc = {
            "user_id": user["id"],
            "user_email": user.get("email"),
            "placed_at": datetime.now(timezone.utc).isoformat(),
            "legs": [leg.model_dump() for leg in body.legs],
            "legs_count": len(body.legs),
            "combined_probability_pct": body.combined_probability_pct,
            "implied_odds": body.implied_odds,
            "stake": float(body.stake or 0.0),
            "outcome": None,            # True / False / None=pending
            "settled_at": None,
            "legs_won": 0,
            "legs_lost": 0,
            "legs_pending": len(body.legs),
            "payout": None,
        }
        result = await db.acca_placements.insert_one(doc)
        return {
            "ok": True,
            "placement_id": str(result.inserted_id),
            "legs_count": len(body.legs),
        }

    @router.get("/acca/roi")
    async def get_acca_roi(user: Dict = Depends(get_current_user), days: int = 30):
        """Aggregate ROI across this user's recent acca placements."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        cur = db.acca_placements.find(
            {"user_id": user["id"], "placed_at": {"$gte": cutoff}},
            {"_id": 0},
        ).sort("placed_at", -1)
        placements = await cur.to_list(500)

        total_stake = 0.0
        total_payout = 0.0
        won, lost, pending = 0, 0, 0
        for p in placements:
            stake = float(p.get("stake") or 0)
            total_stake += stake
            outcome = p.get("outcome")
            if outcome is True:
                won += 1
                if p.get("payout") is not None:
                    total_payout += float(p["payout"])
                elif stake and p.get("implied_odds"):
                    total_payout += stake * float(p["implied_odds"])
            elif outcome is False:
                lost += 1
            else:
                pending += 1

        roi_pct = None
        if total_stake > 0 and (won + lost) > 0:
            net = total_payout - total_stake + (total_stake * lost / max(1, won + lost) * 0)  # losses already excluded from payout
            roi_pct = round((net / total_stake) * 100, 1)

        return {
            "days": days,
            "n_placements": len(placements),
            "won": won,
            "lost": lost,
            "pending": pending,
            "win_rate_pct": round(won / max(1, won + lost) * 100, 1) if (won + lost) > 0 else None,
            "total_stake": round(total_stake, 2),
            "total_payout": round(total_payout, 2),
            "roi_pct": roi_pct,
        }

    @router.get("/acca/recent")
    async def list_recent_accas(user: Dict = Depends(get_current_user), limit: int = 10):
        cur = db.acca_placements.find(
            {"user_id": user["id"]},
            {"_id": 0},
        ).sort("placed_at", -1).limit(max(1, min(int(limit), 50)))
        return {"placements": await cur.to_list(50)}

    @router.post("/admin/acca/settle")
    async def settle_pending_accas():
        """Run periodically — settles any acca whose every leg has a
        gradable outcome in prediction_results.  Idempotent."""
        cur = db.acca_placements.find({"outcome": None}, {"_id": 1, "legs": 1, "stake": 1, "implied_odds": 1})
        settled = 0
        async for p in cur:
            legs_won, legs_lost, legs_pending = 0, 0, 0
            for leg in p.get("legs") or []:
                pr = await db.prediction_results.find_one(
                    {"fixture_id": leg["fixture_id"]},
                    {"_id": 0, "results": 1},
                )
                if not pr:
                    legs_pending += 1
                    continue
                outcome = None
                for r in pr.get("results") or []:
                    if r.get("market_type") == leg["market_type"]:
                        outcome = r.get("outcome")
                        break
                if outcome is None:
                    legs_pending += 1
                elif outcome:
                    legs_won += 1
                else:
                    legs_lost += 1
            if legs_pending == 0:
                acca_won = (legs_lost == 0)
                stake = float(p.get("stake") or 0)
                payout = stake * float(p.get("implied_odds") or 0) if acca_won else 0.0
                await db.acca_placements.update_one(
                    {"_id": p["_id"]},
                    {"$set": {
                        "outcome": acca_won,
                        "legs_won": legs_won,
                        "legs_lost": legs_lost,
                        "legs_pending": 0,
                        "payout": round(payout, 2),
                        "settled_at": datetime.now(timezone.utc).isoformat(),
                    }},
                )
                settled += 1
            else:
                await db.acca_placements.update_one(
                    {"_id": p["_id"]},
                    {"$set": {
                        "legs_won": legs_won,
                        "legs_lost": legs_lost,
                        "legs_pending": legs_pending,
                    }},
                )
        return {"settled": settled}

    # =====================================================================
    # 2. FOLLOWED TEAMS
    # =====================================================================
    @router.get("/me/followed-teams")
    async def list_followed_teams(user: Dict = Depends(get_current_user)):
        cur = db.followed_teams.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1)
        return {"teams": await cur.to_list(200)}

    @router.post("/me/followed-teams")
    async def follow_team(
        body: FollowedTeamInput,
        user: Dict = Depends(get_current_user),
    ):
        existing = await db.followed_teams.find_one({"user_id": user["id"], "team_id": body.team_id})
        if existing:
            return {"ok": True, "already_followed": True}
        await db.followed_teams.insert_one({
            "user_id": user["id"],
            "team_id": body.team_id,
            "team_name": body.team_name,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        return {"ok": True, "followed": True}

    @router.delete("/me/followed-teams/{team_id}")
    async def unfollow_team(team_id: int, user: Dict = Depends(get_current_user)):
        result = await db.followed_teams.delete_one({"user_id": user["id"], "team_id": team_id})
        return {"ok": True, "deleted": result.deleted_count}

    # Iter 106 — language preference (synced across devices for logged-in users)
    SUPPORTED_LANGS = {"en", "fr", "es", "ln"}

    @router.patch("/me/language")
    async def set_language(
        body: LanguageInput = Body(...),
        user: Dict = Depends(get_current_user),
    ):
        code = (body.language or "").lower().strip()
        if code not in SUPPORTED_LANGS:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported language. Choose one of: {sorted(SUPPORTED_LANGS)}",
            )
        await db.users.update_one(
            {"id": user["id"]},
            {"$set": {"language": code, "language_updated_at": datetime.now(timezone.utc).isoformat()}},
        )
        return {"ok": True, "language": code}

    # Iter 128 — currency preference (syncs across devices for logged-in users)
    SUPPORTED_CURRENCIES = {"USD", "EUR", "GBP", "ZAR", "KES", "NGN", "GHS", "XOF", "CAD"}

    @router.patch("/me/currency")
    async def set_currency(
        body: CurrencyInput = Body(...),
        user: Dict = Depends(get_current_user),
    ):
        code = (body.currency or "").upper().strip()
        if code not in SUPPORTED_CURRENCIES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported currency. Choose one of: {sorted(SUPPORTED_CURRENCIES)}",
            )
        await db.users.update_one(
            {"id": user["id"]},
            {"$set": {"currency": code, "currency_updated_at": datetime.now(timezone.utc).isoformat()}},
        )
        return {"ok": True, "currency": code}

    # Iter 109 — Goal-alert preferences (sound + push notifications).
    # Default values when the user has never touched the toggle:
    #   goal_alerts_enabled = True   (master switch — ON)
    #   goal_sound_enabled  = True
    #   goal_push_enabled   = True
    DEFAULT_PREFS = {
        "goal_alerts_enabled": True,
        "goal_sound_enabled": True,
        "goal_push_enabled": True,
    }

    def _user_prefs(user: Dict) -> Dict:
        prefs = dict(DEFAULT_PREFS)
        for k in DEFAULT_PREFS:
            if k in user and user[k] is not None:
                prefs[k] = bool(user[k])
        return prefs

    @router.get("/me/preferences")
    async def get_preferences(user: Dict = Depends(get_current_user)):
        return _user_prefs(user)

    @router.patch("/me/preferences")
    async def set_preferences(
        body: PreferencesInput = Body(...),
        user: Dict = Depends(get_current_user),
    ):
        update: Dict = {}
        for field in ("goal_alerts_enabled", "goal_sound_enabled", "goal_push_enabled"):
            v = getattr(body, field)
            if v is not None:
                update[field] = bool(v)
        if not update:
            raise HTTPException(status_code=400, detail="No preferences provided.")
        update["preferences_updated_at"] = datetime.now(timezone.utc).isoformat()
        await db.users.update_one({"id": user["id"]}, {"$set": update})
        # Return the merged effective set so the client can sync state.
        merged = {**_user_prefs(user), **{k: v for k, v in update.items() if k != "preferences_updated_at"}}
        return {"ok": True, **merged}

    @router.get("/me/teams-fixtures")
    async def my_teams_fixtures(user: Dict = Depends(get_current_user), days: int = 7):
        """Iter 102 — "My Teams" page payload.

        Returns each followed team plus their next `days` of fixtures
        (upcoming + live + settled in the same window) so the user has
        a one-stop view of all their teams' calendars."""
        now_ts = int(datetime.now(timezone.utc).timestamp())
        end_ts = now_ts + max(1, min(int(days), 30)) * 86400
        lookback_ts = now_ts - 3 * 86400  # show last-3d settled too for context

        followed: List[Dict] = []
        async for ft in db.followed_teams.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1):
            followed.append(ft)
        if not followed:
            return {"days": days, "teams": []}

        out: List[Dict] = []
        for ft in followed:
            tid = ft["team_id"]
            cur = db.matches.find(
                {
                    "$or": [{"home_team.id": tid}, {"away_team.id": tid}],
                    "timestamp": {"$gte": lookback_ts, "$lte": end_ts},
                },
                {"_id": 0},
            ).sort("timestamp", 1).limit(20)
            fixtures = await cur.to_list(20)
            upcoming, live, settled = [], [], []
            for f in fixtures:
                st = f.get("status") or "NS"
                if st in ("1H", "HT", "2H", "ET", "BT", "P", "LIVE"):
                    live.append(f)
                elif st in ("FT", "AET", "PEN"):
                    settled.append(f)
                else:
                    upcoming.append(f)
            out.append({
                "team_id": tid,
                "team_name": ft["team_name"],
                "followed_since": ft.get("created_at"),
                "next_fixture": upcoming[0] if upcoming else None,
                "live": live,
                "upcoming": upcoming,
                "recent_settled": settled,
                "fixtures_total": len(fixtures),
            })
        return {"days": days, "teams": out, "count": len(out)}

    @router.get("/goals/feed")
    async def goals_feed(minutes: int = 30, limit: int = 50):
        """Iter 102 — "Goals Wall" public ticker payload.

        Powered by `db.live_match_state` which is updated every 60s by
        the Web Push cron (Iter 100).  Returns goals scored in any
        live match in the last `minutes` minutes, newest first.

        We approximate goal moments by taking the `updated_at` ts of
        each fixture state — within a 60s polling jitter this is
        accurate enough for a ticker."""
        from datetime import datetime as _dt
        cutoff_iso = (datetime.now(timezone.utc) - timedelta(minutes=max(1, min(int(minutes), 360)))).isoformat()
        feed: List[Dict] = []
        async for s in db.live_match_state.find(
            {
                "updated_at": {"$gte": cutoff_iso},
                "$or": [
                    {"score.home": {"$gt": 0}},
                    {"score.away": {"$gt": 0}},
                ],
            },
            {"_id": 0},
        ).sort("updated_at", -1).limit(int(limit)):
            fid = s.get("fixture_id")
            # Look up team names from db.matches
            m = await db.matches.find_one(
                {"fixture_id": fid},
                {"_id": 0, "home_team": 1, "away_team": 1, "league": 1, "minute": 1, "status": 1},
            )
            if not m:
                continue
            score = s.get("score") or {}
            feed.append({
                "fixture_id": fid,
                "home_team": m.get("home_team", {}).get("name"),
                "away_team": m.get("away_team", {}).get("name"),
                "home_logo": m.get("home_team", {}).get("logo"),
                "away_logo": m.get("away_team", {}).get("logo"),
                "league_name": (m.get("league") or {}).get("name"),
                "league_country": (m.get("league") or {}).get("country"),
                "score_home": score.get("home", 0),
                "score_away": score.get("away", 0),
                # Iter 244 — prefer live snapshot for minute fields, fall
                # back to db.matches metadata when the snapshot is sparse.
                "minute": s.get("minute") if s.get("minute") is not None else m.get("minute"),
                "minute_extra": s.get("minute_extra") if s.get("minute_extra") is not None else m.get("minute_extra"),
                "status": s.get("status") or m.get("status"),
                "updated_at": s.get("updated_at"),
            })
        return {
            "minutes": minutes,
            "count": len(feed),
            "feed": feed,
        }

    # =====================================================================
    # 3. TOURNAMENT HUB
    # =====================================================================
    @router.get("/tournaments/active")
    async def list_active_tournaments():
        """Returns the slugs of tournaments that have ≥1 fixture in the
        next 14 days. Frontend nav uses this to show/hide the hub link
        and hero badge."""
        now_ts = int(datetime.now(timezone.utc).timestamp())
        end_ts = now_ts + 14 * 86400
        active: List[Dict] = []
        for slug, meta in TOURNAMENT_LEAGUES.items():
            count = await db.matches.count_documents({
                "league.id": meta["id"],
                "timestamp": {"$gte": now_ts - 3 * 3600, "$lte": end_ts},
            })
            if count > 0:
                active.append({**meta, "slug": slug, "fixtures_in_window": count})
        active.sort(key=lambda x: -x["fixtures_in_window"])
        return {"active": active, "total_active": len(active), "checked": list(TOURNAMENT_LEAGUES)}

    @router.get("/tournaments/{slug}")
    async def get_tournament(slug: str):
        """Returns:
          - upcoming  : NS fixtures in next 30d
          - live      : currently in-play (1H/HT/2H/ET) with score
          - settled   : last 30d FT/AET/PEN with final score
          - standings : league table (last 90d)
          - winner_odds: model-implied tournament winner
          - eliminated: team_ids that lost a knockout fixture (2+ losses)
        """
        meta = TOURNAMENT_LEAGUES.get(slug)
        if not meta:
            raise HTTPException(status_code=404, detail=f"Unknown tournament '{slug}'")
        league_id = meta["id"]
        now_ts = int(datetime.now(timezone.utc).timestamp())
        end_ts = now_ts + 30 * 86400
        settled_lookback_ts = now_ts - 30 * 86400

        # Upcoming + live fixtures (3h lookback)
        upcoming, live = [], []
        async for f in db.matches.find(
            {"league.id": league_id, "timestamp": {"$gte": now_ts - 3 * 3600, "$lte": end_ts}},
            {"_id": 0},
        ).sort("timestamp", 1).limit(120):
            status = f.get("status") or "NS"
            if status in ("1H", "HT", "2H", "ET", "BT", "P", "LIVE"):
                live.append(f)
            else:
                upcoming.append(f)

        # Settled fixtures (last 30d)
        settled = []
        async for f in db.matches.find(
            {
                "league.id": league_id,
                "timestamp": {"$gte": settled_lookback_ts, "$lt": now_ts - 3 * 3600},
                "status": {"$in": ["FT", "AET", "PEN"]},
            },
            {"_id": 0},
        ).sort("timestamp", -1).limit(60):
            settled.append(f)

        # Standings + elimination tracking — walk last 90d settled
        team_score: Dict[int, Dict[str, Any]] = {}
        team_losses: Dict[int, int] = {}
        async for f in db.matches.find(
            {"league.id": league_id, "timestamp": {"$gte": now_ts - 90 * 86400}},
            {"_id": 0},
        ).limit(500):
            home = f.get("home_team") or {}
            away = f.get("away_team") or {}
            for side, t, oth in [("home", home, away), ("away", away, home)]:
                tid = t.get("id")
                if not tid:
                    continue
                rec = team_score.setdefault(tid, {
                    "team_id": tid, "team_name": t.get("name"), "logo": t.get("logo"),
                    "matches": 0, "wins": 0, "draws": 0, "losses": 0, "score": 0.0,
                })
                if f.get("status") in ("FT", "AET", "PEN"):
                    rec["matches"] += 1
                    gh, ga = f.get("goals_home"), f.get("goals_away")
                    if gh is not None and ga is not None:
                        if (side == "home" and gh > ga) or (side == "away" and ga > gh):
                            rec["wins"] += 1
                            rec["score"] += 3
                        elif gh == ga:
                            rec["draws"] += 1
                            rec["score"] += 1
                        else:
                            rec["losses"] += 1
                            team_losses[tid] = team_losses.get(tid, 0) + 1

        # Eliminated heuristic — for knockout-style tournaments (UCL/Europa/
        # Conference/WC/AFCON/Euro/Copa America from group stage onward),
        # 2+ losses without progressing pretty reliably means eliminated.
        # For league-style (Nations League group), 3+ losses.
        knockout_slugs = {"champions-league", "europa-league", "conference-league",
                          "world-cup", "afcon", "euro", "copa-america", "club-world-cup"}
        loss_threshold = 2 if slug in knockout_slugs else 3
        eliminated_ids = {tid for tid, n in team_losses.items() if n >= loss_threshold}

        for r in team_score.values():
            r["eliminated"] = r["team_id"] in eliminated_ids

        teams = sorted(team_score.values(), key=lambda r: -r["score"])[:24]
        # Winner odds — exclude eliminated teams
        non_elim = [r for r in teams if not r["eliminated"]]
        total_score = sum(r["score"] for r in non_elim) or 1
        winner_odds = []
        for r in non_elim[:12]:
            implied_p = max(0.005, min(0.7, r["score"] / total_score))
            winner_odds.append({
                "team_id": r["team_id"],
                "team_name": r["team_name"],
                "logo": r["logo"],
                "matches_played": r["matches"],
                "wins": r["wins"],
                "draws": r["draws"],
                "losses": r["losses"],
                "implied_probability_pct": round(implied_p * 100, 1),
                "fair_decimal_odds": round(1 / implied_p, 2),
            })

        # Bracket — group settled + upcoming knockout fixtures into rounds
        # by date proximity.  For league-stage tournaments returns empty.
        bracket: List[Dict] = []
        if slug in knockout_slugs:
            all_kn = settled + live + upcoming
            all_kn.sort(key=lambda f: f.get("timestamp") or 0)
            # Bucket fixtures into rounds — adjacent dates within 4 days form one round
            current_round: List[Dict] = []
            current_start = None
            for f in all_kn:
                ts = f.get("timestamp") or 0
                if current_start is None or ts - current_start > 4 * 86400:
                    if current_round:
                        bracket.append({"fixtures": current_round})
                    current_round = []
                    current_start = ts
                gh, ga = f.get("goals_home"), f.get("goals_away")
                current_round.append({
                    "fixture_id": f.get("fixture_id"),
                    "date": f.get("date"),
                    "status": f.get("status"),
                    "home_team": f.get("home_team"),
                    "away_team": f.get("away_team"),
                    "goals_home": gh,
                    "goals_away": ga,
                    "is_settled": f.get("status") in ("FT", "AET", "PEN"),
                })
            if current_round:
                bracket.append({"fixtures": current_round})
            # Label rounds by inferred stage (count of fixtures = 8→QF, 4→SF, 2→F, 1→Final)
            stage_labels = {16: "Round of 16", 8: "Quarter-finals", 4: "Semi-finals",
                            2: "Final", 1: "Final"}
            for r in bracket:
                r["stage"] = stage_labels.get(len(r["fixtures"]), f"{len(r['fixtures'])} fixtures")

        return {
            "tournament": {**meta, "slug": slug},
            "fixtures_count": len(upcoming) + len(live),
            "fixtures": upcoming,         # back-compat key
            "upcoming": upcoming,
            "live": live,
            "settled": settled,
            "standings": teams,
            "winner_odds": winner_odds,
            "eliminated_count": len(eliminated_ids),
            "bracket": bracket,
            "loss_threshold_for_elimination": loss_threshold,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "data_source_note": (
                f"Settled scope: last 30d. Standings + winner-odds: last 90d. "
                f"Elimination: ≥{loss_threshold} losses in window "
                f"({'knockout' if slug in knockout_slugs else 'group'} mode)."
            ),
        }

    # =====================================================================
    # 4. SHAP-STYLE "WHY" PANEL
    # =====================================================================
    @router.get("/predictions/{fixture_id}/why")
    async def explain_prediction(fixture_id: int, market: str):
        """Returns the per-adjustment breakdown for ONE market:
            base → calibration → posterior shrink → lineup → precision → final.

        Pulls any explicit `confidence_adjustments` array if it exists
        (post-Iter 98 we'll start writing these), otherwise parses
        adjustments out of the existing `rationale` string."""
        pred = await db.predictions.find_one({"fixture_id": fixture_id}, {"_id": 0})
        if not pred:
            raise HTTPException(status_code=404, detail="No prediction found for fixture")

        match = pred.get("match") or {}
        target_market = None
        for m in (pred.get("markets") or pred.get("top_predictions") or []):
            if m.get("market_type") == market:
                target_market = m
                break
        if not target_market:
            raise HTTPException(status_code=404, detail=f"Market '{market}' not on this prediction")

        rationale = target_market.get("rationale") or ""
        adjustments: List[Dict[str, Any]] = []

        # Adjustments encoded in rationale by other modules (lineup_monitor,
        # calibration, etc).  Pattern: "· <tag> ↓5pp" or "· <tag> ↑3pp".
        import re
        for m in re.finditer(r"·\s*([^·↑↓\n]+?)\s*([↑↓])\s*([0-9.]+)\s*pp", rationale):
            tag = m.group(1).strip()
            sign = -1 if m.group(2) == "↓" else 1
            mag = float(m.group(3))
            adjustments.append({
                "stage": tag,
                "delta_pp": round(sign * mag, 1),
                "source": "rationale_parse",
            })

        # Trust score components — the platform already tracks 5 of these
        ts = target_market.get("trust_components") or {}
        if ts:
            for k, v in ts.items():
                adjustments.append({
                    "stage": f"trust:{k}",
                    "value": v,
                    "source": "trust_components",
                })

        return {
            "fixture_id": fixture_id,
            "match": {
                "home_team": (match.get("home_team") or {}).get("name"),
                "away_team": (match.get("away_team") or {}).get("name"),
                "league": (match.get("league") or {}).get("name"),
            },
            "market_type": market,
            "prediction": target_market.get("prediction"),
            "final_confidence_pct": target_market.get("confidence"),
            "trust_score": target_market.get("trust_score"),
            "rationale": rationale,
            "adjustments": adjustments,
            "note": (
                "Adjustments parsed from rationale + trust_components. "
                "From Iter 98 forward, each pipeline stage will write "
                "an explicit `confidence_adjustments[]` entry with "
                "before/after probabilities."
            ),
        }

    return router
