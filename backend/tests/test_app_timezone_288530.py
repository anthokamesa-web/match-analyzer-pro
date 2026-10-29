"""Ticket 288530 - app timezone (default America/Toronto) for the Schedule page's
date grouping and labels, and the Asian Handicap absent-section skip.
Games sit at 23:30 and 00:30 Toronto time (UTC-4 in October, UTC-5 in winter)."""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest
from mongomock_motor import AsyncMongoMockClient

import app_time
import schedule_routes as sr

TOR_2330 = "2026-10-29T03:30:00+00:00"   # 23:30 on Oct 28 in Toronto
TOR_0030 = "2026-10-29T04:30:00+00:00"   # 00:30 on Oct 29 in Toronto


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _dt(s):
    return datetime.fromisoformat(s)


@pytest.fixture(autouse=True)
def _default_tz(monkeypatch):
    monkeypatch.delenv("APP_TIMEZONE", raising=False)


# ── app_time ─────────────────────────────────────────────────────────

def test_default_timezone_is_toronto_and_configurable(monkeypatch):
    assert app_time.app_timezone_name() == "America/Toronto"
    monkeypatch.setenv("APP_TIMEZONE", "Europe/Berlin")
    assert app_time.app_timezone_name() == "Europe/Berlin"
    monkeypatch.setenv("APP_TIMEZONE", "Not/AZone")
    assert app_time.app_timezone_name() == "America/Toronto"


def test_date_of_game_at_2330_and_0030_toronto():
    assert app_time.app_date_of_ts(_dt(TOR_2330).timestamp()) == "2026-10-28"
    assert app_time.app_date_of_ts(_dt(TOR_0030).timestamp()) == "2026-10-29"
    # UTC would put both on the 29th
    assert TOR_2330[:10] == TOR_0030[:10] == "2026-10-29"


def test_day_window_is_local_midnight_to_midnight_including_dst_days():
    lo, hi = app_time.app_day_window("2026-10-28")
    assert datetime.fromtimestamp(lo, timezone.utc).isoformat() == "2026-10-28T04:00:00+00:00"
    assert hi - lo == 86400
    assert _dt(TOR_2330).timestamp() < hi <= _dt(TOR_0030).timestamp()
    lo, hi = app_time.app_day_window("2026-11-01")          # fall back: 25h
    assert hi - lo == 25 * 3600
    lo, hi = app_time.app_day_window("2027-03-14")          # spring forward: 23h
    assert hi - lo == 23 * 3600
    with pytest.raises(ValueError):
        app_time.app_day_window("2026-13-40")


def test_today_and_labels_follow_toronto_not_utc():
    at_2330 = _dt(TOR_2330)                       # UTC date is already the 29th
    assert app_time.app_today_iso(at_2330) == "2026-10-28"
    assert app_time.day_label("2026-10-28", at_2330) == "today"
    assert app_time.day_label("2026-10-29", at_2330) == "tomorrow"
    assert app_time.day_label("2026-10-27", at_2330) == "yesterday"
    assert app_time.day_label("2026-11-05", at_2330) is None
    at_0030 = _dt(TOR_0030)
    assert app_time.app_today_iso(at_0030) == "2026-10-29"
    assert app_time.day_label("2026-10-29", at_0030) == "today"
    assert app_time.day_label("2026-10-30", at_0030) == "tomorrow"


# ── Schedule grouping ────────────────────────────────────────────────

def _seed(db):
    async def go():
        for i, iso in enumerate([TOR_2330, TOR_0030]):
            await db.matches.insert_one({
                "id": f"m{i}", "fixture_id": i, "timestamp": int(_dt(iso).timestamp()),
                "date": iso, "status": "1H", "elapsed": 10, "goals_home": 0, "goals_away": 0, "league": {"id": 1, "name": "L", "country": "C"},
                "home_team": {"name": f"H{i}"}, "away_team": {"name": f"A{i}"}})
    _run(go())


def _homes(dto):
    return sorted(f.home_team["name"] for lg in dto.leagues for f in lg.fixtures)


def test_schedule_groups_2330_and_0030_toronto_games_on_their_toronto_day():
    db = AsyncMongoMockClient()["t"]
    _seed(db)
    assert _homes(_run(sr.get_day_schedule(db, "2026-10-28", app_tz=True))) == ["H0"]
    assert _homes(_run(sr.get_day_schedule(db, "2026-10-29", app_tz=True))) == ["H1"]


def test_default_get_day_schedule_stays_on_the_utc_day_for_rollover_callers():
    db = AsyncMongoMockClient()["t"]
    _seed(db)
    assert _homes(_run(sr.get_day_schedule(db, "2026-10-28"))) == []
    assert _homes(_run(sr.get_day_schedule(db, "2026-10-29"))) == ["H0", "H1"]


def test_live_snapshot_window_matches_the_schedule_day():
    db = AsyncMongoMockClient()["t"]
    _seed(db)
    snap = _run(sr._build_live_snapshot(db, "2026-10-28", app_tz=True))
    assert [f["fixture_id"] for f in snap["fixtures"]] == [0]
    assert _run(sr._build_live_snapshot(db, "2026-10-28"))["fixtures"] == []


def test_http_schedule_routes_use_the_app_timezone_and_rollover_keys_do_not():
    src = open(os.path.join(os.path.dirname(__file__), "..", "schedule_routes.py")).read()
    assert src.count("app_tz=True") >= 4          # day, top20-elite, x5-elite, live stream
    import x5_rollover_engine as x5
    import routes.autopilot_routes as ap
    from unittest import mock
    late = _dt(TOR_2330)                          # 23:30 Toronto == the 29th in UTC
    with mock.patch.object(x5, "datetime") as dt, mock.patch.object(ap, "datetime") as dt2:
        dt.now.return_value = late
        dt2.now.return_value = late
        assert x5.today_utc_str() == "2026-10-29"      # rollover day key stays UTC
        assert ap._today_utc() == "2026-10-29"


def test_schedule_config_endpoint_reports_timezone_and_today():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    app.include_router(sr.build_schedule_router(AsyncMongoMockClient()["t"], lambda: None),
                       prefix="/api")
    body = TestClient(app).get("/api/schedule/config").json()
    assert body["timezone"] == "America/Toronto"
    assert body["tomorrow"] > body["today"]


# ── Asian Handicap ───────────────────────────────────────────────────

def test_asian_handicap_absent_section_is_skipped_with_clear_reason():
    import betway_automation as ba
    why = ba._asian_handicap_skip_reason("Asian Handicap", False, "Milan", "Bologna")
    assert why.startswith("Asian Handicap not offered on Betway CA")
    assert "Milan vs Bologna" in why
    assert ba._asian_handicap_skip_reason("Handicap -1.5", False)          # "handicap" markets too


def test_asian_handicap_present_or_other_markets_are_not_skipped():
    import betway_automation as ba
    assert ba._asian_handicap_skip_reason("Asian Handicap", True, "A", "B") is None
    for m in ("Double Chance", "Over/Under 2.5", "BTTS", "HT BTTS", ""):
        assert ba._asian_handicap_skip_reason(m, False, "A", "B") is None


def test_ah_skip_runs_before_the_slip_is_touched():
    src = open(os.path.join(os.path.dirname(__file__), "..", "betway_automation.py")).read()
    call = src.index("_asian_handicap_skip_reason(\n                    market, expanded_section_locator")
    assert call < src.index("# Iter 238 — HT sub-tab requirement.")   # before sub-tab / outcome clicks
    assert call < src.index("added += 1", call)                        # before the leg is added
    block = src[call:call + 1600]
    assert "skipped.append" in block and "asian_handicap_not_offered" in block and "continue" in block
