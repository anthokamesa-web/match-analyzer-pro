"""Iter 145u + 145v — Russia exclusion + Schedule live minute enrichment."""
import os
import asyncio
import requests
from datetime import datetime, timezone

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

load_dotenv("/app/backend/.env")

API_URL = os.environ.get("BACKEND_BASE_URL", "http://localhost:8001").rstrip("/")
API = f"{API_URL}/api"

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]


def test_russia_excluded_from_daily_slip_compiler_blocklist():
    """The COUNTRY_BLOCKLIST in daily_slip_compiler must contain 'russia'."""
    import sys
    sys.path.insert(0, "/app/backend")
    from daily_slip_compiler import COUNTRY_BLOCKLIST
    assert "russia" in COUNTRY_BLOCKLIST


def test_russia_excluded_from_big_league_ids():
    """League id 235 (Russia Premier League) must NOT be in BIG_LEAGUE_IDS
    so it's not pre-promoted to daily compiles."""
    import sys
    sys.path.insert(0, "/app/backend")
    from daily_compiler import BIG_LEAGUE_IDS
    assert 235 not in BIG_LEAGUE_IDS
    # And re-confirm the main server's list too.
    import server
    assert 235 not in server.BIG_LEAGUE_IDS


def _make_live_state(fid: int, minute: int, status: str = "1H", home: int = 0, away: int = 0):
    """Seed a fake live_match_state record for the schedule enrichment test."""
    async def _go():
        c = AsyncIOMotorClient(MONGO_URL)
        db = c[DB_NAME]
        await db.live_match_state.update_one(
            {"fixture_id": fid},
            {"$set": {
                "fixture_id": fid,
                "minute": minute,
                "status": status,
                "score": {"home": home, "away": away},
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
    asyncio.run(_go())


def test_schedule_live_minute_enriched_from_live_match_state():
    """If db.matches has a fixture without `minute` but db.live_match_state
    has a fresh minute for it, the /schedule/day endpoint must surface
    the live minute (Iter 145v)."""
    async def _seed_match():
        c = AsyncIOMotorClient(MONGO_URL)
        db = c[DB_NAME]
        # Use a tomorrow-ish timestamp so it lands in the test day's window.
        from datetime import timedelta as _td
        target = datetime.now(timezone.utc).replace(hour=23, minute=0, second=0, microsecond=0)
        # Ensure the day window catches it
        target_date = target.date().isoformat()
        ts = int(target.timestamp())
        await db.matches.update_one(
            {"fixture_id": 99988877},
            {"$set": {
                "fixture_id": 99988877,
                "id": "test-fixture-99988877",
                "match_id": "test-fixture-99988877",
                "timestamp": ts,
                "date": target.isoformat(),
                "status": "1H",
                "league": {"id": 999999, "name": "Test League", "country": "Testland"},
                "home_team": {"id": 1, "name": "Alpha"},
                "away_team": {"id": 2, "name": "Beta"},
                "goals_home": 0, "goals_away": 0,
            }},
            upsert=True,
        )
        return target_date
    target_date = asyncio.run(_seed_match())
    _make_live_state(99988877, minute=23, status="1H", home=0, away=1)

    r = requests.get(f"{API}/schedule/day", params={"date": target_date}, timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    found = None
    for lg in body.get("leagues", []):
        for fx in lg.get("fixtures", []):
            if fx.get("home_team", {}).get("name") == "Alpha":
                found = fx
                break
    assert found is not None, "Test fixture not surfaced by /schedule/day"
    live = found.get("live") or {}
    assert live.get("minute") == 23, f"Expected minute=23, got {live.get('minute')!r}"
    assert live.get("status_short") == "1H"
    # Cleanup
    async def _cleanup():
        c = AsyncIOMotorClient(MONGO_URL)
        db = c[DB_NAME]
        await db.matches.delete_one({"fixture_id": 99988877})
        await db.live_match_state.delete_one({"fixture_id": 99988877})
    asyncio.run(_cleanup())
