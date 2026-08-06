"""Iter 145y — Twilio WhatsApp daily-25 broadcast.

Fans out the morning Halftime Betslip to every opted-in subscriber on
the same cron tick that compiles the slate (06:45 UTC, paired with
`halftime-betslip-compile`).

Subscribers live in `db.whatsapp_subscribers` and self-manage via two
endpoints:
  POST /api/whatsapp/subscribe   {"phone": "+E.164"}
  POST /api/whatsapp/unsubscribe {"phone": "+E.164"}

Numbers MUST be E.164 (e.g. "+254712345678").  With Twilio's WhatsApp
sandbox, every subscriber has to opt-in once by sending the join
codeword from the Twilio console to +1 415-523-8886.  Once opted-in,
broadcasts land instantly.
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

E164 = re.compile(r"^\+[1-9]\d{6,14}$")
MAX_LEGS_IN_MESSAGE = 10  # WhatsApp body limit is ~1600 chars; 10 legs ≈ 1200.


def _twilio_client():
    sid = (os.environ.get("TWILIO_ACCOUNT_SID") or "").strip()
    token = (os.environ.get("TWILIO_AUTH_TOKEN") or "").strip()
    if not sid or not token:
        return None
    try:
        from twilio.rest import Client
        return Client(sid, token)
    except Exception as e:
        logger.warning("Twilio SDK init failed: %s", e)
        return None


def _from_number() -> Optional[str]:
    val = (os.environ.get("TWILIO_WHATSAPP_FROM") or "").strip()
    if not val:
        return None
    if not val.startswith("whatsapp:"):
        val = f"whatsapp:{val}"
    return val


def is_e164(phone: str) -> bool:
    return bool(phone and E164.match(phone.strip()))


def _format_message(doc: Dict[str, Any]) -> str:
    """Render the slate as a WhatsApp-friendly text message."""
    picks = doc.get("picks") or []
    if not picks:
        return ""
    date = doc.get("date") or "—"
    lines: List[str] = [
        "🏆 *NDAKUBET · Halftime Daily 25*",
        f"📅 {date} · Top Secret Intelligence",
        "",
    ]
    for i, p in enumerate(picks[:MAX_LEGS_IN_MESSAGE], start=1):
        pk = p.get("pick") or {}
        home = (p.get("home_team") or {}).get("name") or "?"
        away = (p.get("away_team") or {}).get("name") or "?"
        market = pk.get("market_short") or ""
        prediction = pk.get("prediction") or ""
        conf = pk.get("adjusted_confidence")
        league = (p.get("league") or {}).get("name") or ""
        ko = (p.get("kickoff") or "")[11:16] or ""
        lines.append(
            f"*{i}.* {home} vs {away}\n"
            f"   _{league} · {ko} UTC_\n"
            f"   🎯 {market}: *{prediction}* — {conf}%"
        )
    if len(picks) > MAX_LEGS_IN_MESSAGE:
        lines.append("")
        lines.append(f"…and {len(picks) - MAX_LEGS_IN_MESSAGE} more on the site.")
    lines.append("")
    lines.append("🔗 https://ndakubet.com/halftime")
    lines.append("_Proof, not promises._")
    return "\n".join(lines)


async def add_subscriber(db, phone: str) -> Dict[str, Any]:
    phone = (phone or "").strip()
    if not is_e164(phone):
        raise ValueError("Phone must be in E.164 format, e.g. +254712345678")
    now = datetime.now(timezone.utc).isoformat()
    await db.whatsapp_subscribers.update_one(
        {"phone": phone},
        {"$set": {"phone": phone, "active": True, "subscribed_at": now}},
        upsert=True,
    )
    return {"phone": phone, "active": True}


async def remove_subscriber(db, phone: str) -> Dict[str, Any]:
    phone = (phone or "").strip()
    if not is_e164(phone):
        raise ValueError("Phone must be in E.164 format, e.g. +254712345678")
    res = await db.whatsapp_subscribers.update_one(
        {"phone": phone}, {"$set": {"active": False}},
    )
    return {"phone": phone, "matched": res.matched_count, "active": False}


async def list_subscribers(db) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    async for d in db.whatsapp_subscribers.find({"active": True}, {"_id": 0}):
        out.append(d)
    return out


async def send_one(to_phone: str, body: str) -> Dict[str, Any]:
    """Send a single WhatsApp message.  Returns `{ok, sid|error}`."""
    client = _twilio_client()
    from_ = _from_number()
    if not client or not from_:
        return {"ok": False, "error": "twilio not configured"}
    try:
        msg = await _run_blocking(
            lambda: client.messages.create(
                from_=from_,
                to=f"whatsapp:{to_phone}" if not to_phone.startswith("whatsapp:") else to_phone,
                body=body,
            )
        )
        return {"ok": True, "sid": msg.sid}
    except Exception as e:
        return {"ok": False, "error": str(e)[:200]}


async def _run_blocking(fn):
    import asyncio
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, fn)


def _format_daily_double_message(doc: Dict[str, Any]) -> str:
    """Render the Safe Daily Double accumulator as a WhatsApp message."""
    legs = doc.get("legs") or []
    if not legs or (doc.get("status") or "") != "live":
        return ""
    date = doc.get("date") or "—"
    combined = doc.get("combined_odds")
    n = doc.get("n_legs") or len(legs)
    avg_conf = doc.get("avg_confidence")
    min_conf = doc.get("min_leg_confidence")

    lines: List[str] = [
        "💰 *NDAKUBET · Safe Daily Double*",
        f"📅 {date} · {n}-leg fold targeting ~2.00 combined",
        "",
        f"🎯 *Combined odds: {combined}x*  ·  avg conf {avg_conf}% · weakest {min_conf}%",
        "",
    ]
    for i, leg in enumerate(legs[:MAX_LEGS_IN_MESSAGE], start=1):
        home = (leg.get("home_team") or {}).get("name") or "?"
        away = (leg.get("away_team") or {}).get("name") or "?"
        market = leg.get("market") or ""
        prediction = leg.get("prediction") or ""
        conf = leg.get("confidence")
        odds = leg.get("odds")
        bookie = leg.get("bookmaker") or "API-Sports"
        league = (leg.get("league") or {}).get("name") or ""
        ko = (leg.get("kickoff") or "")[11:16] or ""
        lines.append(
            f"*{i}.* {home} vs {away}\n"
            f"   _{league} · {ko} UTC_\n"
            f"   🎯 {market}: *{prediction}* — {conf}% @ *{odds}* ({bookie})"
        )
    lines.append("")
    lines.append("🔗 https://ndakubet.com/")
    lines.append("_Proof, not promises. Real bookmaker odds._")
    return "\n".join(lines)


async def _fan_out(db, body: str, kind: str, date: str, stamp_field: str) -> Dict[str, Any]:
    """Shared fan-out path: send `body` to every active subscriber,
    log the broadcast, and stamp each recipient on `stamp_field`."""
    subs = await list_subscribers(db)
    if not subs:
        return {"sent": 0, "skipped": 0, "reason": "no subscribers"}

    if not _twilio_client() or not _from_number():
        return {"sent": 0, "skipped": len(subs), "reason": "twilio not configured"}

    sent = 0
    failed = 0
    failures: List[Dict[str, Any]] = []
    broadcast_ts = datetime.now(timezone.utc).isoformat()
    for s in subs:
        res = await send_one(s["phone"], body)
        if res.get("ok"):
            sent += 1
            await db.whatsapp_subscribers.update_one(
                {"phone": s["phone"]},
                {"$set": {stamp_field: broadcast_ts, "last_broadcast_at": broadcast_ts}},
            )
        else:
            failed += 1
            failures.append({"phone": s["phone"], "error": res.get("error")})

    await db.whatsapp_broadcast_log.insert_one({
        "kind": kind,
        "date": date,
        "n_subscribers": len(subs),
        "sent": sent,
        "failed": failed,
        "failures": failures[:20],
        "broadcast_at": broadcast_ts,
    })
    logger.info("[whatsapp] %s broadcast: sent=%d failed=%d", kind, sent, failed)
    return {"sent": sent, "failed": failed, "n_subscribers": len(subs), "date": date}


async def broadcast_halftime_slate(db) -> Dict[str, Any]:
    """Send today's slate to every active subscriber.  Returns counts."""
    from halftime_betslip_compiler import get_halftime_betslip_for_date
    doc = await get_halftime_betslip_for_date(db)
    body = _format_message(doc)
    if not body:
        return {"sent": 0, "skipped": 0, "reason": "empty slate"}
    return await _fan_out(
        db, body,
        kind="halftime_daily_25",
        date=doc.get("date") or "",
        stamp_field="last_broadcast_at",
    )


async def broadcast_daily_double(db) -> Dict[str, Any]:
    """Iter 145aj — Send today's Safe Daily Double accumulator to every
    active subscriber.  Fires at 07:05 UTC, 10 min after the compile."""
    from daily_double_compiler import get_daily_double
    doc = await get_daily_double(db)
    body = _format_daily_double_message(doc)
    if not body:
        return {
            "sent": 0,
            "skipped": 0,
            "reason": f"no live slip (status={doc.get('status')})",
        }
    return await _fan_out(
        db, body,
        kind="daily_double",
        date=doc.get("date") or "",
        stamp_field="last_double_broadcast_at",
    )
