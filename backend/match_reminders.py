"""
Iter 137 — Match reminders ("Remind me 30 min before kickoff").
==============================================================

Lets a logged-in user attach a one-shot reminder to a specific fixture
+ TV channel.  Stored in `db.match_reminders` and flushed once per
minute by `_reminder_dispatch_loop` — each due reminder fires a Web
Push via the existing VAPID infra (`web_push.dispatch_push`).

Schema (`match_reminders`)
--------------------------
{
  id:           uuid str
  user_id:      str
  match_id:     str   (whatever the frontend passes — typically the API
                       -Sports fixture id, but anything unique works)
  home_team:    str
  away_team:    str
  league:       str | null
  kickoff_iso:  str   (ISO-8601 UTC kickoff)
  channel_name: str | null  (which channel the user wants to remember to
                             tune into)
  channel_country: str | null
  fire_at:      datetime    (kickoff_iso - 30 minutes, UTC)
  status:       "pending" | "sent" | "missed" | "cancelled"
  created_at:   datetime
  sent_at:      datetime | null
}

The frontend POSTs {match_id, home_team, away_team, kickoff_iso,
channel_name, channel_country?, league?} and we compute `fire_at`
server-side so the schedule is authoritative.

No fabrication: reminders are only sent if the original match still
exists in the source-of-truth (we don't enforce that strictly — the
reminder is just "30m before this kickoff fires a push" — but we
skip any reminders whose `fire_at` is older than 30 minutes ago to
avoid spamming users about long-past events on cron resume).
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


REMINDER_LEAD_MINUTES = 30
_DISPATCH_INTERVAL_SECONDS = 30        # poll every 30s


class ReminderInput(BaseModel):
    match_id: str
    home_team: str
    away_team: str
    kickoff_iso: str
    league: Optional[str] = None
    channel_name: Optional[str] = None
    channel_country: Optional[str] = None


class ReminderOut(BaseModel):
    id: str
    match_id: str
    home_team: str
    away_team: str
    league: Optional[str] = None
    kickoff_iso: str
    channel_name: Optional[str] = None
    channel_country: Optional[str] = None
    fire_at: str
    status: str
    created_at: str
    sent_at: Optional[str] = None


def _parse_kickoff(iso: str) -> datetime:
    s = (iso or "").strip()
    if not s:
        raise HTTPException(status_code=400, detail="kickoff_iso is required")
    # Accept trailing "Z" as UTC indicator (fromisoformat doesn't pre-3.11).
    try:
        if s.endswith("Z"):
            dt = datetime.fromisoformat(s[:-1]).replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid kickoff_iso: {exc}")


async def ensure_indexes(db) -> None:
    try:
        await db.match_reminders.create_index(
            [("user_id", 1), ("match_id", 1), ("channel_name", 1)],
            name="user_match_channel_uniq",
            unique=True,
        )
        await db.match_reminders.create_index(
            [("status", 1), ("fire_at", 1)],
            name="dispatch_due_idx",
        )
    except Exception as exc:  # pragma: no cover
        logger.warning("match_reminders index creation failed: %s", exc)


async def _dispatch_one(db, reminder: Dict[str, Any], dispatch_push) -> None:
    """Send a single reminder push.  Marks the document as sent/missed.

    Iter 137 fix (post-review): the previous "skip if fire_at is more
    than _MAX_LATE_DISPATCH_MINUTES in the past" rule was too strict —
    a server restart longer than 30 minutes would silently drop
    reminders whose KICKOFF is still in the future.  We now key the
    cutoff on `kickoff_iso`: if kickoff has already happened, mark
    missed; otherwise still fire (with a shorter lead in the body).
    """
    fire_at: datetime = reminder["fire_at"]
    if fire_at.tzinfo is None:
        fire_at = fire_at.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)

    # Parse kickoff for "too late" cutoff and minutes-to-kickoff messaging.
    kickoff: Optional[datetime] = None
    try:
        s = (reminder.get("kickoff_iso") or "").strip()
        if s:
            if s.endswith("Z"):
                kickoff = datetime.fromisoformat(s[:-1]).replace(tzinfo=timezone.utc)
            else:
                kickoff = datetime.fromisoformat(s)
                if kickoff.tzinfo is None:
                    kickoff = kickoff.replace(tzinfo=timezone.utc)
    except Exception:
        kickoff = None

    if kickoff is not None and now >= kickoff:
        # Kickoff has already happened — too late to be useful.
        await db.match_reminders.update_one(
            {"id": reminder["id"]},
            {"$set": {"status": "missed", "sent_at": now.isoformat()}},
        )
        return

    home = reminder.get("home_team") or "Home"
    away = reminder.get("away_team") or "Away"
    channel = reminder.get("channel_name")

    if kickoff is not None:
        mins_to_ko = max(1, int((kickoff - now).total_seconds() // 60))
        title = f"⏰ {home} vs {away} kicks off in {mins_to_ko} min"
    else:
        title = f"⏰ {home} vs {away} kicks off soon"

    body = (
        f"Tune into {channel}" if channel else "Don't miss kickoff!"
    )
    payload = {
        "title": title,
        "body": body,
        "url": f"/match/{reminder.get('match_id', '')}",
        "tag": f"reminder-{reminder.get('match_id', '')}",
    }
    try:
        sent = await dispatch_push(db, reminder["user_id"], payload)
    except Exception as exc:
        logger.warning("reminder dispatch failed: %s", exc)
        sent = 0

    await db.match_reminders.update_one(
        {"id": reminder["id"]},
        {"$set": {
            "status": "sent" if sent > 0 else "missed",
            "sent_at": now.isoformat(),
            "push_count": int(sent),
        }},
    )


async def _reminder_dispatch_loop(db, dispatch_push) -> None:
    """Background loop: every 30s, find pending reminders whose fire_at
    has passed and dispatch them."""
    logger.info("[reminders] dispatch loop started")
    while True:
        try:
            now = datetime.now(timezone.utc)
            cursor = db.match_reminders.find({
                "status": "pending",
                "fire_at": {"$lte": now},
            })
            due: List[Dict[str, Any]] = []
            async for d in cursor:
                due.append(d)
            for r in due:
                await _dispatch_one(db, r, dispatch_push)
        except Exception as exc:
            logger.warning("[reminders] loop iteration failed: %s", exc)
        await asyncio.sleep(_DISPATCH_INTERVAL_SECONDS)


def _to_out(doc: Dict[str, Any]) -> ReminderOut:
    fire_at = doc.get("fire_at")
    created_at = doc.get("created_at")
    sent_at = doc.get("sent_at")
    return ReminderOut(
        id=doc["id"],
        match_id=doc["match_id"],
        home_team=doc.get("home_team", ""),
        away_team=doc.get("away_team", ""),
        league=doc.get("league"),
        kickoff_iso=doc.get("kickoff_iso", ""),
        channel_name=doc.get("channel_name"),
        channel_country=doc.get("channel_country"),
        fire_at=fire_at.isoformat() if isinstance(fire_at, datetime) else str(fire_at or ""),
        status=doc.get("status", "pending"),
        created_at=created_at.isoformat() if isinstance(created_at, datetime) else str(created_at or ""),
        sent_at=sent_at if isinstance(sent_at, str) else (sent_at.isoformat() if isinstance(sent_at, datetime) else None),
    )


def build_reminders_router(db, get_current_user_required):
    router = APIRouter()

    @router.post("/me/match-reminders", response_model=ReminderOut)
    async def create_reminder(
        body: ReminderInput = Body(...),
        user=Depends(get_current_user_required),
    ):
        ko = _parse_kickoff(body.kickoff_iso)
        fire_at = ko - timedelta(minutes=REMINDER_LEAD_MINUTES)
        now = datetime.now(timezone.utc)
        if fire_at <= now:
            raise HTTPException(
                status_code=400,
                detail=f"Kickoff is less than {REMINDER_LEAD_MINUTES} min away — no time to remind.",
            )

        # Upsert on (user_id, match_id, channel_name) so re-clicking the
        # same row is idempotent and updates the channel if changed.
        key = {
            "user_id": user["id"],
            "match_id": body.match_id,
            "channel_name": body.channel_name,
        }
        existing = await db.match_reminders.find_one(key)
        if existing and existing.get("status") in ("pending",):
            return _to_out(existing)

        rid = existing["id"] if existing else str(uuid.uuid4())
        doc = {
            "id": rid,
            "user_id": user["id"],
            "match_id": body.match_id,
            "home_team": body.home_team,
            "away_team": body.away_team,
            "league": body.league,
            "kickoff_iso": ko.isoformat(),
            "channel_name": body.channel_name,
            "channel_country": body.channel_country,
            "fire_at": fire_at,
            "status": "pending",
            "created_at": now,
            "sent_at": None,
            "push_count": 0,
        }
        await db.match_reminders.update_one(key, {"$set": doc}, upsert=True)
        return _to_out(doc)

    @router.get("/me/match-reminders", response_model=List[ReminderOut])
    async def list_reminders(user=Depends(get_current_user_required)):
        out: List[ReminderOut] = []
        cursor = db.match_reminders.find(
            {"user_id": user["id"]},
            {"_id": 0},
        ).sort("fire_at", 1)
        async for d in cursor:
            out.append(_to_out(d))
        return out

    @router.delete("/me/match-reminders/{reminder_id}")
    async def cancel_reminder(
        reminder_id: str,
        user=Depends(get_current_user_required),
    ):
        result = await db.match_reminders.update_one(
            {"id": reminder_id, "user_id": user["id"], "status": "pending"},
            {"$set": {"status": "cancelled"}},
        )
        if result.matched_count == 0:
            raise HTTPException(status_code=404, detail="Reminder not found or already fired")
        return {"ok": True, "id": reminder_id}

    return router
