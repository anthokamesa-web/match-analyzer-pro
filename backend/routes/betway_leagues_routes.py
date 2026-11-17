"""Admin routes for the Betway supported-leagues whitelist.

Mounted at /api/betway-leagues/*.  Powers the admin page where the user
can see / add / remove / restore leagues.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import build_auth_deps
import betway_supported_leagues as bsl


class LeagueIn(BaseModel):
    betway_name: str = Field(min_length=1, max_length=120)
    country: Optional[str] = Field(default=None, max_length=80)
    is_international: bool = False
    app_aliases: Optional[List[str]] = None


class LeagueUpdateIn(BaseModel):
    id: str = Field(min_length=1)
    betway_name: str = Field(min_length=1, max_length=120)
    country: Optional[str] = Field(default=None, max_length=80)
    is_international: bool = False
    app_aliases: Optional[List[str]] = None


class ToggleIn(BaseModel):
    betway_name: str
    country: Optional[str] = None
    manually_disabled: Optional[bool] = None
    auto_disabled: Optional[bool] = None  # setting False = restore


def build_betway_leagues_router(db) -> APIRouter:
    router = APIRouter(prefix="/betway-leagues", tags=["betway-leagues"])
    get_current_user = build_auth_deps(db)

    @router.post("/seed")
    async def seed(_user=Depends(get_current_user)):
        return await bsl.seed_if_empty(db)

    @router.get("/list")
    async def list_leagues(_user=Depends(get_current_user)):
        # Pull with _id so the admin UI can target rows by id for edits.
        rows: List[Dict[str, Any]] = []
        async for doc in db[bsl.COLLECTION].find({}).sort([
            ("is_international", -1), ("country", 1), ("betway_name", 1),
        ]):
            doc["id"] = str(doc.pop("_id"))
            rows.append(doc)
        # Attach latest match-not-found counts for the admin UI.
        hist = await bsl.get_history(db)
        for r in rows:
            nk = bsl._key(r.get("betway_name"))
            ck = bsl._key(r.get("country"))
            r["match_not_found_count"] = int(hist["mnf"].get((nk, ck), 0))
            for a in r.get("app_aliases") or []:
                r["match_not_found_count"] = max(
                    r["match_not_found_count"],
                    int(hist["mnf"].get((bsl._key(a), ck), 0)),
                )
        return {"items": rows, "count": len(rows)}

    @router.post("/add")
    async def add(payload: LeagueIn, _user=Depends(get_current_user)):
        if not payload.betway_name.strip():
            raise HTTPException(400, "betway_name required")
        if payload.is_international and payload.country:
            raise HTTPException(400,
                                "international competitions must have country=null")
        if not payload.is_international and not (payload.country or "").strip():
            raise HTTPException(400,
                                "country required for non-international leagues")
        # Iter 302 — re-adding a league clears its tombstone so the
        # soft-delete record no longer blocks startup backfill.
        try:
            await bsl.clear_tombstone(
                db,
                betway_name=payload.betway_name,
                country=payload.country,
            )
        except Exception:
            pass
        return await bsl.add_league(
            db,
            betway_name=payload.betway_name,
            country=payload.country,
            is_international=payload.is_international,
            app_aliases=payload.app_aliases or [],
        )

    @router.post("/update")
    async def update(payload: LeagueUpdateIn, _user=Depends(get_current_user)):
        try:
            doc = await bsl.update_league(
                db,
                league_id=payload.id,
                betway_name=payload.betway_name,
                country=payload.country,
                is_international=payload.is_international,
                app_aliases=payload.app_aliases or [],
            )
        except LookupError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(400, str(e))
        if doc and doc.get("_id") is not None:
            doc["id"] = str(doc.pop("_id"))
        return doc

    @router.post("/toggle")
    async def toggle(payload: ToggleIn, _user=Depends(get_current_user)):
        n = await bsl.set_disabled(
            db, betway_name=payload.betway_name, country=payload.country,
            manually_disabled=payload.manually_disabled,
            auto_disabled=payload.auto_disabled,
        )
        return {"modified": n}

    @router.post("/delete")
    async def delete(payload: ToggleIn, _user=Depends(get_current_user)):
        n = await bsl.delete_league(
            db, betway_name=payload.betway_name, country=payload.country,
        )
        return {"deleted": n}

    @router.get("/preview-today")
    async def preview_today(
        date: Optional[str] = None, _user=Depends(get_current_user),
    ):
        """Show today's games kept and removed by the current whitelist."""
        from datetime import datetime, timezone
        from schedule_routes import get_day_schedule
        date_iso = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        payload = await get_day_schedule(db, date_iso, engine="standard")
        payload = payload.model_dump() if hasattr(payload, "model_dump") else payload
        items: List[Dict[str, Any]] = []
        for lg in (payload or {}).get("leagues") or []:
            for f in lg.get("fixtures") or []:
                items.append({
                    "match_id": f.get("match_id"),
                    "home": (f.get("home_team") or {}).get("name"),
                    "away": (f.get("away_team") or {}).get("name"),
                    "kickoff_iso": f.get("kickoff_iso"),
                    "league_name": lg.get("league_name"),
                    "league_country": lg.get("league_country"),
                })
        history = await bsl.get_history(db)
        kept: List[Dict[str, Any]] = []
        removed: List[Dict[str, Any]] = []
        for it in items:
            ok, why = bsl.verdict(history, it["league_name"], it["league_country"])
            (kept if ok else removed).append({**it, "reason": why})
        return {
            "date": date_iso,
            "total": len(items),
            "kept": len(kept),
            "removed": len(removed),
            "kept_items": kept[:200],
            "removed_items": removed[:200],
        }

    @router.get("/unmapped")
    async def unmapped(_user=Depends(get_current_user)):
        """Return seed rows whose (country + any alias) didn't match a
        real league in the fixture / prediction history → user should
        either rename the alias or ignore if the league is not currently
        played.
        """
        seen: set = set()
        async for d in db.prediction_results.aggregate([
            {"$match": {"league_name": {"$exists": True}}},
            {"$group": {"_id": {"league_name": "$league_name",
                                 "country": "$country"}}},
        ]):
            seen.add((bsl._key(d["_id"].get("league_name")),
                      bsl._key(d["_id"].get("country"))))

        out: List[Dict[str, Any]] = []
        async for row in db[bsl.COLLECTION].find({}, {"_id": 0}):
            ck = bsl._key(row.get("country"))
            hit = any(
                (bsl._key(a), ck) in seen
                for a in [row.get("betway_name"), *(row.get("app_aliases") or [])]
            )
            if not hit and not row.get("is_international"):
                out.append({
                    "betway_name": row["betway_name"],
                    "country": row.get("country"),
                    "app_aliases": row.get("app_aliases") or [],
                })
        return {"items": out, "count": len(out)}

    return router
