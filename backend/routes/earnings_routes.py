"""Iter 125 — Personal Earnings Tracker.

Lets every user log a daily P/L entry and view it as a calendar grid +
monthly / all-time summary, streak counter, and personal records.

Collection `user_earnings_entries`:
    {user_id, date (YYYY-MM-DD), stake, return_amount, pnl, currency, note,
     created_at, updated_at}

Compound unique index on (user_id, date) — at most one entry per user-day.

Endpoints (all behind `Depends(get_current_user)`):
    GET    /api/me/earnings/monthly?year=&month=        → calendar grid
    POST   /api/me/earnings                              → upsert one day
    DELETE /api/me/earnings/{date}                       → remove
    GET    /api/me/earnings/summary                      → all-time + streaks + records
    GET    /api/me/earnings/year?year=                   → 365-day heatmap data
"""
from __future__ import annotations

import logging
from calendar import monthrange
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


# ─────────────────────────── Request bodies ──────────────────────────

class EarningsEntryIn(BaseModel):
    date: str = Field(..., description="YYYY-MM-DD")
    stake: float = Field(..., ge=0, description="Amount wagered")
    return_amount: float = Field(..., ge=0, description="Total returned (0 if lost)")
    note: Optional[str] = Field(None, max_length=140)
    currency: Optional[str] = Field("USD", max_length=8)


# ─────────────────────────── Helpers ─────────────────────────────────

def _validate_date(d: str) -> datetime:
    try:
        return datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")


def _to_entry(doc: dict) -> dict:
    """Strip Mongo ObjectId; round numeric fields."""
    if not doc:
        return {}
    return {
        "date": doc.get("date"),
        "stake": round(float(doc.get("stake") or 0), 2),
        "return_amount": round(float(doc.get("return_amount") or 0), 2),
        "pnl": round(float(doc.get("pnl") or 0), 2),
        "currency": doc.get("currency", "USD"),
        "note": doc.get("note") or "",
        "updated_at": doc.get("updated_at"),
    }


async def _ensure_index(db):
    try:
        await db.user_earnings_entries.create_index(
            [("user_id", 1), ("date", 1)], unique=True, background=True,
        )
    except Exception as e:
        logger.warning(f"earnings index: {e}")


# ─────────────────────────── Router ──────────────────────────────────

def build_router(db, get_current_user):
    router = APIRouter()

    @router.get("/me/earnings/monthly")
    async def monthly(
        year: int = Query(..., ge=2020, le=2100),
        month: int = Query(..., ge=1, le=12),
        current=Depends(get_current_user),
    ):
        """Return all entries for a single month + a month summary block."""
        days_in_month = monthrange(year, month)[1]
        start = f"{year:04d}-{month:02d}-01"
        end = f"{year:04d}-{month:02d}-{days_in_month:02d}"
        cursor = db.user_earnings_entries.find(
            {"user_id": current["id"], "date": {"$gte": start, "$lte": end}},
            {"_id": 0},
        )
        entries = [_to_entry(d) async for d in cursor]
        # Aggregate
        total_pnl = sum(e["pnl"] for e in entries)
        total_stake = sum(e["stake"] for e in entries)
        win_days = sum(1 for e in entries if e["pnl"] > 0)
        loss_days = sum(1 for e in entries if e["pnl"] < 0)
        best_day = max(entries, key=lambda e: e["pnl"], default=None)
        worst_day = min(entries, key=lambda e: e["pnl"], default=None)
        roi_pct = (total_pnl / total_stake * 100) if total_stake > 0 else 0
        return {
            "year": year,
            "month": month,
            "days_in_month": days_in_month,
            "first_weekday": datetime(year, month, 1).weekday(),  # 0=Mon
            "entries": entries,
            "summary": {
                "pnl": round(total_pnl, 2),
                "stake": round(total_stake, 2),
                "roi_pct": round(roi_pct, 1),
                "days_tracked": len(entries),
                "win_days": win_days,
                "loss_days": loss_days,
                "best_day": best_day,
                "worst_day": worst_day,
            },
        }

    @router.post("/me/earnings")
    async def upsert_entry(
        body: EarningsEntryIn, current=Depends(get_current_user)
    ):
        _validate_date(body.date)
        pnl = round(body.return_amount - body.stake, 2)
        now = datetime.now(timezone.utc).isoformat()
        await _ensure_index(db)
        await db.user_earnings_entries.update_one(
            {"user_id": current["id"], "date": body.date},
            {"$set": {
                "user_id": current["id"],
                "date": body.date,
                "stake": round(body.stake, 2),
                "return_amount": round(body.return_amount, 2),
                "pnl": pnl,
                "currency": body.currency or "USD",
                "note": (body.note or "").strip()[:140],
                "updated_at": now,
            }, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        doc = await db.user_earnings_entries.find_one(
            {"user_id": current["id"], "date": body.date}, {"_id": 0}
        )
        return _to_entry(doc)

    @router.delete("/me/earnings/{date}")
    async def delete_entry(date: str, current=Depends(get_current_user)):
        _validate_date(date)
        r = await db.user_earnings_entries.delete_one(
            {"user_id": current["id"], "date": date}
        )
        return {"deleted": r.deleted_count}

    @router.get("/me/earnings/summary")
    async def all_time_summary(current=Depends(get_current_user)):
        """All-time totals + streak counter + personal records."""
        cursor = db.user_earnings_entries.find(
            {"user_id": current["id"]},
            {"_id": 0, "date": 1, "stake": 1, "return_amount": 1, "pnl": 1},
        ).sort("date", 1)
        rows = await cursor.to_list(length=None)
        if not rows:
            return {
                "pnl": 0, "stake": 0, "roi_pct": 0, "days_tracked": 0,
                "win_days": 0, "loss_days": 0,
                "current_streak": 0, "best_streak": 0,
                "records": {},
                "cumulative": [],
            }
        total_pnl = sum(r.get("pnl") or 0 for r in rows)
        total_stake = sum(r.get("stake") or 0 for r in rows)
        win_days = sum(1 for r in rows if (r.get("pnl") or 0) > 0)
        loss_days = sum(1 for r in rows if (r.get("pnl") or 0) < 0)
        roi_pct = (total_pnl / total_stake * 100) if total_stake > 0 else 0
        # Streaks of consecutive winning days (must be tracked consecutively).
        best_streak = 0
        cur = 0
        for r in rows:
            if (r.get("pnl") or 0) > 0:
                cur += 1
                best_streak = max(best_streak, cur)
            else:
                cur = 0
        # current streak — walk from the end of `rows`
        current_streak = 0
        for r in reversed(rows):
            if (r.get("pnl") or 0) > 0:
                current_streak += 1
            else:
                break
        # Personal records
        best = max(rows, key=lambda r: r.get("pnl") or 0)
        worst = min(rows, key=lambda r: r.get("pnl") or 0)
        # Biggest comeback — largest single-day pnl after a losing day
        comeback = None
        for i, r in enumerate(rows):
            if i == 0:
                continue
            prev = rows[i - 1]
            if (prev.get("pnl") or 0) < 0 and (r.get("pnl") or 0) > 0:
                if comeback is None or (r["pnl"] > (comeback["pnl"] or 0)):
                    comeback = r
        # Cumulative bankroll sparkline
        cumulative = []
        running = 0.0
        for r in rows:
            running += float(r.get("pnl") or 0)
            cumulative.append({"date": r["date"], "balance": round(running, 2)})
        return {
            "pnl": round(total_pnl, 2),
            "stake": round(total_stake, 2),
            "roi_pct": round(roi_pct, 1),
            "days_tracked": len(rows),
            "win_days": win_days,
            "loss_days": loss_days,
            "win_rate_pct": round(win_days / len(rows) * 100, 1) if rows else 0,
            "current_streak": current_streak,
            "best_streak": best_streak,
            "records": {
                "best_day": _to_entry(best),
                "worst_day": _to_entry(worst),
                "biggest_comeback": _to_entry(comeback) if comeback else None,
            },
            "cumulative": cumulative,
        }

    @router.get("/me/earnings/year")
    async def year_heatmap(
        year: int = Query(..., ge=2020, le=2100),
        current=Depends(get_current_user),
    ):
        """Sparse map `{date: pnl}` for every day with an entry that year.
        Frontend builds a GitHub-style 365-cell heatmap from this."""
        start = f"{year:04d}-01-01"
        end = f"{year:04d}-12-31"
        cursor = db.user_earnings_entries.find(
            {"user_id": current["id"], "date": {"$gte": start, "$lte": end}},
            {"_id": 0, "date": 1, "pnl": 1},
        )
        return {r["date"]: round(float(r["pnl"] or 0), 2) async for r in cursor}

    return router
