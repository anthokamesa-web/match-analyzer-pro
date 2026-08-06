"""
Iter 100 — Real Web Push (VAPID) so notifications fire when the tab is closed.

Components:
  - Subscribe / unsubscribe endpoints (`/api/notifications/...`)
  - VAPID public-key endpoint for the browser to use
  - `dispatch_push(...)` helper used by the live-alerts cron
  - Background cron `live_alerts_loop()` that polls every 60s,
    diff-compares against `db.live_match_state`, and emits push events
    for: kickoff, goal (+/-), half-time, full-time, red card.

Environment variables required:
  VAPID_PUBLIC_KEY_B64URL   — uncompressed-point pubkey, base64url-encoded
  VAPID_PRIVATE_PEM_BASE64  — PEM-encoded EC privkey, base64-encoded
  VAPID_CONTACT_EMAIL       — `mailto:` address for the VAPID `sub` claim

DB collections:
  push_subscriptions  — {user_id, endpoint, keys{p256dh,auth}, created_at}
  live_match_state    — {fixture_id, score{home,away}, status, red_cards{home,away},
                         halftime_alerted, fulltime_alerted, kickoff_alerted, updated_at}
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from pywebpush import WebPushException, webpush

logger = logging.getLogger(__name__)

LIVE_POLL_INTERVAL_S = 60
PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY_B64URL", "")
_PRIV_B64 = os.environ.get("VAPID_PRIVATE_PEM_BASE64", "")
PRIVATE_PEM = base64.b64decode(_PRIV_B64).decode() if _PRIV_B64 else ""
VAPID_CLAIMS_BASE = {
    "sub": f"mailto:{os.environ.get('VAPID_CONTACT_EMAIL', 'admin@ndakubet.com')}"
}


class PushSubscriptionInput(BaseModel):
    endpoint: str
    keys: Dict[str, str]  # {p256dh: ..., auth: ...}


def build_push_router(db, get_current_user):
    router = APIRouter()

    @router.get("/notifications/vapid-key")
    async def get_vapid_public_key():
        if not PUBLIC_KEY:
            raise HTTPException(status_code=503, detail="Web Push not configured on this server")
        return {"public_key": PUBLIC_KEY}

    @router.post("/notifications/subscribe")
    async def subscribe(
        body: PushSubscriptionInput,
        user: Dict = Depends(get_current_user),
    ):
        if not PUBLIC_KEY or not PRIVATE_PEM:
            raise HTTPException(status_code=503, detail="Web Push not configured on this server")
        await db.push_subscriptions.update_one(
            {"user_id": user["id"], "endpoint": body.endpoint},
            {"$set": {
                "user_id": user["id"],
                "endpoint": body.endpoint,
                "keys": body.keys,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }, "$setOnInsert": {
                "created_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
        return {"ok": True}

    @router.delete("/notifications/subscribe")
    async def unsubscribe(
        body: PushSubscriptionInput,
        user: Dict = Depends(get_current_user),
    ):
        result = await db.push_subscriptions.delete_one(
            {"user_id": user["id"], "endpoint": body.endpoint}
        )
        return {"ok": True, "deleted": result.deleted_count}

    return router


# ---------------------------------------------------------------------------
# Push dispatcher
# ---------------------------------------------------------------------------
def _send_one_sync(subscription: Dict, payload: Dict) -> bool:
    """Fire a single Web Push.  Returns False if the subscription is
    permanently dead (404/410) so the caller can prune it."""
    try:
        webpush(
            subscription_info={
                "endpoint": subscription["endpoint"],
                "keys": subscription["keys"],
            },
            data=json.dumps(payload),
            vapid_private_key=PRIVATE_PEM,
            vapid_claims=dict(VAPID_CLAIMS_BASE),
        )
        return True
    except WebPushException as e:
        status = getattr(e.response, "status_code", None) if e.response is not None else None
        if status in (404, 410):
            return False  # subscription expired — prune
        logger.warning(f"WebPush error (status={status}): {e}")
        return True  # non-fatal, keep subscription
    except Exception as e:
        logger.warning(f"WebPush unexpected error: {e}")
        return True


async def dispatch_push(db, user_id: str, payload: Dict) -> int:
    """Send `payload` to every subscription for `user_id`. Prunes
    dead subscriptions. Returns the number of successful sends."""
    if not PUBLIC_KEY or not PRIVATE_PEM:
        return 0
    subs: List[Dict] = []
    async for s in db.push_subscriptions.find({"user_id": user_id}, {"_id": 0}):
        subs.append(s)
    if not subs:
        return 0

    sent = 0
    dead: List[str] = []

    def _worker():
        nonlocal sent
        for s in subs:
            ok = _send_one_sync(s, payload)
            if ok:
                sent += 1
            else:
                dead.append(s["endpoint"])

    await asyncio.to_thread(_worker)

    if dead:
        await db.push_subscriptions.delete_many(
            {"user_id": user_id, "endpoint": {"$in": dead}}
        )
        logger.info(f"Pruned {len(dead)} dead push subscriptions for user {user_id}")
    return sent


# ---------------------------------------------------------------------------
# Live-alerts cron loop
# ---------------------------------------------------------------------------
async def _process_live_match(db, m: Dict, followers_by_team: Dict[int, set]) -> None:
    """Compare `m` against `db.live_match_state[fixture_id]`, dispatch
    push events to followers AND broadcast each event over the
    in-memory WS broker so connected browser clients can react in
    sub-second latency."""
    from ws_broker import ws_broker  # local import to avoid circular load

    fid = m.get("fixture_id")
    if not fid:
        return
    home = m.get("home_team") or {}
    away = m.get("away_team") or {}
    home_id = home.get("id")
    away_id = away.get("id")
    home_name = home.get("name") or "Home"
    away_name = away.get("name") or "Away"
    league = (m.get("league") or {}).get("name") or ""
    league_country = (m.get("league") or {}).get("country") or ""
    league_logo = (m.get("league") or {}).get("logo") or ""
    status = m.get("status") or ""
    minute = m.get("minute")
    score = m.get("score") or {}
    home_g = int(score.get("home") or 0)
    away_g = int(score.get("away") or 0)
    # Iter 145w — Halftime split (from API-Sports `score.halftime`).
    ht_block = m.get("ht_score") if isinstance(m.get("ht_score"), dict) else None
    if ht_block is None and isinstance(m.get("score_halftime"), dict):
        ht_block = m.get("score_halftime")
    ht_home_g: Optional[int] = None
    ht_away_g: Optional[int] = None
    if isinstance(ht_block, dict):
        ht_home_g = ht_block.get("home") if ht_block.get("home") is not None else None
        ht_away_g = ht_block.get("away") if ht_block.get("away") is not None else None
    if status == "1H" and ht_home_g is None and ht_away_g is None:
        ht_home_g, ht_away_g = home_g, away_g
    home_red = int((m.get("red_cards") or {}).get("home") or 0)
    away_red = int((m.get("red_cards") or {}).get("away") or 0)

    prev = await db.live_match_state.find_one({"fixture_id": fid}, {"_id": 0}) or {}
    prev_score = prev.get("score") or {}
    prev_h = int(prev_score.get("home") or 0)
    prev_a = int(prev_score.get("away") or 0)
    prev_red = prev.get("red_cards") or {}
    prev_red_h = int(prev_red.get("home") or 0)
    prev_red_a = int(prev_red.get("away") or 0)
    kickoff_alerted = bool(prev.get("kickoff_alerted"))
    halftime_alerted = bool(prev.get("halftime_alerted"))
    fulltime_alerted = bool(prev.get("fulltime_alerted"))

    base_url = "/match/" + str(fid)
    score_line = f"{home_name} {home_g}-{away_g} {away_name}"
    is_live = status in ("1H", "HT", "2H", "ET", "BT", "P", "LIVE")

    # Find followers (set of user_ids) — union of home + away followers
    followers: set = set()
    if home_id and home_id in followers_by_team:
        followers |= followers_by_team[home_id]
    if away_id and away_id in followers_by_team:
        followers |= followers_by_team[away_id]

    # ---- Event detection (followers-agnostic) ----
    ws_events: List[Dict[str, Any]] = []
    now_iso = datetime.now(timezone.utc).isoformat()

    common_fields = {
        "fixture_id": fid,
        "home_team": {"id": home_id, "name": home_name, "logo": home.get("logo")},
        "away_team": {"id": away_id, "name": away_name, "logo": away.get("logo")},
        "league": {"name": league, "country": league_country, "logo": league_logo},
        "score": {"home": home_g, "away": away_g},
        "status": status,
        "minute": minute,
        "ts": now_iso,
    }

    if is_live and not kickoff_alerted:
        ws_events.append({**common_fields, "type": "kickoff"})

    if home_g > prev_h or away_g > prev_a:
        scorer_home = home_g > prev_h
        ws_events.append({
            **common_fields,
            "type": "goal",
            "scorer_team_id": home_id if scorer_home else away_id,
            "scorer_team_name": home_name if scorer_home else away_name,
            "scorer_side": "home" if scorer_home else "away",
            "prev_score": {"home": prev_h, "away": prev_a},
        })

    if status == "HT" and not halftime_alerted:
        ws_events.append({**common_fields, "type": "halftime"})

    if status in ("FT", "AET", "PEN") and not fulltime_alerted:
        ws_events.append({**common_fields, "type": "fulltime"})

    if home_red > prev_red_h or away_red > prev_red_a:
        red_home = home_red > prev_red_h
        ws_events.append({
            **common_fields,
            "type": "red_card",
            "side": "home" if red_home else "away",
            "team_id": home_id if red_home else away_id,
            "team_name": home_name if red_home else away_name,
        })

    # ---- Broadcast to all WebSocket clients (sub-second fan-out) ----
    for ev in ws_events:
        try:
            await ws_broker.broadcast(ev)
        except Exception as e:
            logger.debug(f"ws broadcast failed for {ev.get('type')}: {e}")

    # ---- Per-follower Web Push (tab-closed delivery, ≤60s latency) ----
    events: List[Dict[str, Any]] = []

    # Kickoff (first time we see this fixture as live)
    if is_live and not kickoff_alerted:
        for fol in followers:
            followed_home = home_id in followers_by_team and fol in followers_by_team.get(home_id, set())
            team = home_name if followed_home else away_name
            events.append({
                "user_id": fol,
                "payload": {
                    "title": f"{team} are playing now",
                    "body": f"{score_line}\n{league}",
                    "icon": (home if followed_home else away).get("logo") or "/ndakubet-logo.jpg",
                    "tag": f"kickoff-{fid}",
                    "url": base_url,
                },
            })

    # Goal events
    if home_g > prev_h or away_g > prev_a:
        scorer_home = home_g > prev_h
        scorer_team = home_name if scorer_home else away_name
        scorer_logo = (home if scorer_home else away).get("logo")
        elapsed = f"{minute}'" if minute is not None else status
        for fol in followers:
            followed_home = home_id in followers_by_team and fol in followers_by_team.get(home_id, set())
            user_team_scored = (scorer_home and followed_home) or (not scorer_home and not followed_home)
            user_team_name = home_name if followed_home else away_name
            title = (
                f"⚽ GOAL — {user_team_name}!"
                if user_team_scored
                else f"⚠ {scorer_team} scored against {user_team_name}"
            )
            events.append({
                "user_id": fol,
                "payload": {
                    "title": title,
                    "body": f"{score_line} ({elapsed})\n{league}",
                    "icon": scorer_logo or "/ndakubet-logo.jpg",
                    "tag": f"goal-{fid}-{home_g}-{away_g}",
                    "url": base_url,
                },
            })

    # Half-time
    if status == "HT" and not halftime_alerted:
        for fol in followers:
            events.append({
                "user_id": fol,
                "payload": {
                    "title": f"⏸ HT — {score_line}",
                    "body": league or "Half-time whistle",
                    "icon": "/ndakubet-logo.jpg",
                    "tag": f"ht-{fid}",
                    "url": base_url,
                },
            })

    # Full-time
    if status in ("FT", "AET", "PEN") and not fulltime_alerted:
        for fol in followers:
            events.append({
                "user_id": fol,
                "payload": {
                    "title": f"🏁 FT — {score_line}",
                    "body": f"{league} · final whistle",
                    "icon": "/ndakubet-logo.jpg",
                    "tag": f"ft-{fid}",
                    "url": base_url,
                },
            })

    # Red card (positive delta only)
    if home_red > prev_red_h or away_red > prev_red_a:
        side = "home" if home_red > prev_red_h else "away"
        team = home_name if side == "home" else away_name
        elapsed = f"{minute}'" if minute is not None else status
        for fol in followers:
            events.append({
                "user_id": fol,
                "payload": {
                    "title": f"🟥 RED — {team}",
                    "body": f"{score_line} ({elapsed})\n{league}",
                    "icon": (home if side == "home" else away).get("logo") or "/ndakubet-logo.jpg",
                    "tag": f"red-{fid}-{home_red + away_red}",
                    "url": base_url,
                },
            })

    # Group events by user and dispatch
    by_user: Dict[str, List[Dict]] = {}
    for ev in events:
        by_user.setdefault(ev["user_id"], []).append(ev["payload"])
    for user_id, payloads in by_user.items():
        for p in payloads:
            await dispatch_push(db, user_id, p)

    # Persist new state — runs whether or not anyone is following so
    # the state machine stays in sync for the next tick.
    await db.live_match_state.update_one(
        {"fixture_id": fid},
        {"$set": {
            "fixture_id": fid,
            "score": {"home": home_g, "away": away_g},
            # Iter 145w — Persist HT split so schedule cards render
            # "LIVE · 67' · 1-1 (HT 0-1)" without an extra API hit.
            "ht_score": {"home": ht_home_g, "away": ht_away_g},
            "status": status,
            "minute": minute,  # Iter 145v — needed by schedule SSE so the "LIVE · 23'" badge has a number to render.
            "red_cards": {"home": home_red, "away": away_red},
            "kickoff_alerted": kickoff_alerted or is_live,
            "halftime_alerted": halftime_alerted or status == "HT",
            "fulltime_alerted": fulltime_alerted or status in ("FT", "AET", "PEN"),
            "updated_at": now_iso,
        }},
        upsert=True,
    )


async def run_one_alerts_pass(db, get_now_playing_callable) -> Dict[str, int]:
    """One pass of the live-alerts loop.  Public so it can be hit
    on demand from an admin endpoint, or scheduled from cron_jobs."""
    if not PUBLIC_KEY or not PRIVATE_PEM:
        return {"skipped": 1, "reason": "vapid_not_configured"}
    try:
        live_resp = await get_now_playing_callable()
    except Exception as e:
        logger.warning(f"live alerts: now-playing fetch failed: {e}")
        return {"error": 1}
    matches = (live_resp or {}).get("matches") or []

    # Build {team_id → {user_id, ...}} from db.followed_teams
    followers_by_team: Dict[int, set] = {}
    async for ft in db.followed_teams.find({}, {"_id": 0, "team_id": 1, "user_id": 1}):
        tid = ft.get("team_id")
        uid = ft.get("user_id")
        if tid and uid:
            followers_by_team.setdefault(tid, set()).add(uid)

    if not matches:
        return {"matches": 0, "followers_count": len(followers_by_team)}

    for m in matches:
        try:
            await _process_live_match(db, m, followers_by_team)
        except Exception as e:
            logger.warning(f"live alerts: process_live_match failed for {m.get('fixture_id')}: {e}")
    return {"matches": len(matches), "followers_count": len(followers_by_team)}
