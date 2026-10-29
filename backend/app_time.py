"""App timezone - the zone users read "today" / "tomorrow" and kickoff dates in.

Configured with the ``APP_TIMEZONE`` env var (IANA name, default
``America/Toronto``; an unknown name falls back to the default).  Used for
the Schedule page's date grouping and labels.

Deliberately NOT used for the X5 / T20 rollover and Daily Autopilot day keys
(``today_utc_str`` / ``_today_utc``) or their "done for the day" caches: those
stay on UTC so existing day docs, dedup keys and caches keep their meaning.
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_APP_TIMEZONE = "America/Toronto"


def app_timezone_name() -> str:
    name = (os.environ.get("APP_TIMEZONE") or DEFAULT_APP_TIMEZONE).strip()
    try:
        ZoneInfo(name)
        return name
    except Exception:
        logger.warning(f"APP_TIMEZONE={name!r} is not a valid zone; using {DEFAULT_APP_TIMEZONE}")
        return DEFAULT_APP_TIMEZONE


def app_tz() -> ZoneInfo:
    return ZoneInfo(app_timezone_name())


def app_today_iso(now: Optional[datetime] = None) -> str:
    """Current calendar date (YYYY-MM-DD) in the app timezone."""
    now = now or datetime.now(timezone.utc)
    return now.astimezone(app_tz()).strftime("%Y-%m-%d")


def app_date_of_ts(ts: float) -> str:
    """App-timezone calendar date of a unix timestamp."""
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(app_tz()).strftime("%Y-%m-%d")


def app_day_window(date_iso: str) -> Tuple[int, int]:
    """``[ts_low, ts_high)`` unix bounds of the app-timezone calendar day
    ``date_iso``.  Local midnight to next local midnight, so DST days are
    23 / 25 hours long.  Raises ValueError on a malformed date."""
    d = datetime.strptime(date_iso, "%Y-%m-%d").date()
    tz = app_tz()
    start = datetime.combine(d, time.min, tzinfo=tz)
    end = datetime.combine(d + timedelta(days=1), time.min, tzinfo=tz)
    return int(start.timestamp()), int(end.timestamp())


def day_label(date_iso: str, now: Optional[datetime] = None) -> Optional[str]:
    """'yesterday' | 'today' | 'tomorrow' relative to the app-timezone date,
    else None."""
    today = datetime.strptime(app_today_iso(now), "%Y-%m-%d").date()
    delta = (datetime.strptime(date_iso, "%Y-%m-%d").date() - today).days
    return {-1: "yesterday", 0: "today", 1: "tomorrow"}.get(delta)
