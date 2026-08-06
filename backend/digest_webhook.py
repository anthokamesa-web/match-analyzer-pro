"""Iter 145o — Slack / Discord daily digest webhook.

Posts a once-a-day summary of:
 - Yesterday's hit rate (from daily_archive)
 - Top 3 hot leagues (positive drift_pp)
 - Top 3 cooling leagues (negative drift_pp)
 - Slip ROI snapshot (last 7d)
 - Nudge A/B headline lift (if ready)

Two destinations supported via env vars (either or both):
 - SLACK_WEBHOOK_URL   — incoming webhook URL from a Slack app
 - DISCORD_WEBHOOK_URL — discord channel webhook URL

Wired from `cron_jobs.py` as `slack-discord-digest@08:00 UTC`.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger(__name__)


def _slack_url() -> Optional[str]:
    return (os.environ.get("SLACK_WEBHOOK_URL") or "").strip() or None


def _discord_url() -> Optional[str]:
    return (os.environ.get("DISCORD_WEBHOOK_URL") or "").strip() or None


async def _compose_digest(db) -> Dict[str, Any]:
    """Pull stats for the digest body."""
    from daily_archive import get_archive_day
    from schedule_routes import get_analytics_trend

    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    arch: Optional[Dict[str, Any]] = None
    try:
        arch = await get_archive_day(db, yesterday)
    except Exception as e:
        logger.debug("digest archive lookup failed: %s", e)

    summary = (arch or {}).get("summary") or {}

    trend = await get_analytics_trend(db, days=30, limit=50)
    hot = sorted(
        [L for L in trend.leagues if L.drift_pp > 0],
        key=lambda L: -L.drift_pp,
    )[:3]
    cold = sorted(
        [L for L in trend.leagues if L.drift_pp < 0],
        key=lambda L: L.drift_pp,
    )[:3]

    # 7d slip ROI
    slip_roi = None
    try:
        from daily_slip_routes import _roi_for_window  # type: ignore
        slip_roi = await _roi_for_window(db, days=7)
    except Exception:
        slip_roi = None

    return {
        "date": yesterday,
        "hit_rate": summary.get("hit_rate"),
        "markets_correct": summary.get("markets_correct"),
        "markets_graded": summary.get("markets_graded"),
        "fixtures_total": summary.get("fixtures_total"),
        "fixtures_settled": summary.get("fixtures_settled"),
        "hot_leagues": [
            {"name": L.league_name, "country": L.country, "drift_pp": L.drift_pp, "recent_hr": L.recent_hit_rate}
            for L in hot
        ],
        "cold_leagues": [
            {"name": L.league_name, "country": L.country, "drift_pp": L.drift_pp, "recent_hr": L.recent_hit_rate}
            for L in cold
        ],
        "slip_roi_7d": slip_roi,
    }


def _format_pct(n: Optional[float]) -> str:
    return f"{n:.1f}%" if isinstance(n, (int, float)) else "—"


def _slack_blocks(d: Dict[str, Any]) -> Dict[str, Any]:
    hot_lines = [
        f"• {L['name']} ({L.get('country') or '—'}): {L['recent_hr']}% (+{L['drift_pp']}pp)"
        for L in d["hot_leagues"]
    ] or ["• _No leagues drifted above +20pp_"]
    cold_lines = [
        f"• {L['name']} ({L.get('country') or '—'}): {L['recent_hr']}% ({L['drift_pp']}pp)"
        for L in d["cold_leagues"]
    ] or ["• _No leagues drifted below −20pp_"]
    headline = (
        f"*NDAKUBET · Daily Digest · {d['date']}*\n"
        f"Yesterday: *{_format_pct(d['hit_rate'])}* hit rate "
        f"({d.get('markets_correct') or 0}/{d.get('markets_graded') or 0} markets, "
        f"{d.get('fixtures_settled') or 0} of {d.get('fixtures_total') or 0} fixtures)."
    )
    text = (
        f"{headline}\n\n"
        "*🔥 Hot leagues (recent 7d):*\n" + "\n".join(hot_lines) + "\n\n"
        "*❄️ Cooling leagues (recent 7d):*\n" + "\n".join(cold_lines)
    )
    return {"text": text}


def _discord_payload(d: Dict[str, Any]) -> Dict[str, Any]:
    hot_lines = [
        f"• **{L['name']}** ({L.get('country') or '—'}): {L['recent_hr']}% (+{L['drift_pp']}pp)"
        for L in d["hot_leagues"]
    ] or ["• *No leagues drifted above +20pp*"]
    cold_lines = [
        f"• **{L['name']}** ({L.get('country') or '—'}): {L['recent_hr']}% ({L['drift_pp']}pp)"
        for L in d["cold_leagues"]
    ] or ["• *No leagues drifted below −20pp*"]
    embed = {
        "title": f"NDAKUBET · Daily Digest · {d['date']}",
        "description": (
            f"Yesterday: **{_format_pct(d['hit_rate'])}** hit rate "
            f"({d.get('markets_correct') or 0}/{d.get('markets_graded') or 0} markets, "
            f"{d.get('fixtures_settled') or 0} of {d.get('fixtures_total') or 0} fixtures)."
        ),
        "color": 0x38BDF8,
        "fields": [
            {"name": "🔥 Hot leagues", "value": "\n".join(hot_lines)[:1024], "inline": False},
            {"name": "❄️ Cooling leagues", "value": "\n".join(cold_lines)[:1024], "inline": False},
        ],
        "footer": {"text": "Proof, not promises."},
    }
    return {"embeds": [embed]}


async def _post(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(url, json=payload)
        return {"status": r.status_code, "body": r.text[:200]}


async def send_digest(db) -> Dict[str, Any]:
    slack = _slack_url()
    discord = _discord_url()
    if not slack and not discord:
        return {"sent": False, "reason": "no webhook URLs configured"}

    digest = await _compose_digest(db)
    results: Dict[str, Any] = {"date": digest["date"]}

    if slack:
        try:
            results["slack"] = await _post(slack, _slack_blocks(digest))
        except Exception as e:
            results["slack"] = {"error": str(e)}
    if discord:
        try:
            results["discord"] = await _post(discord, _discord_payload(digest))
        except Exception as e:
            results["discord"] = {"error": str(e)}

    results["sent"] = True
    results["hot_n"] = len(digest["hot_leagues"])
    results["cold_n"] = len(digest["cold_leagues"])
    logger.info(
        "daily digest dispatched slack=%s discord=%s hot=%d cold=%d",
        bool(slack), bool(discord), results["hot_n"], results["cold_n"],
    )
    return results
