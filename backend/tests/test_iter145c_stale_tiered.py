"""Iter 145c — Stale tiered-cache regression test.

Reproduces the production bug where `/api/predictions/tiered` was
returning May-9 data on May-18 because the `compiled_predictions`
documents are keyed on the relative labels "today" / "tomorrow" with
no built-in expiry check.  The freshness guard now rejects docs whose
`date` field doesn't match the actual calendar date the label resolves to.
"""
import os
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
import requests

load_dotenv("/app/backend/.env")

API_URL = os.environ.get(
    "BACKEND_BASE_URL",
    "http://localhost:8001",
).rstrip("/")
API = f"{API_URL}/api"


@pytest.fixture(scope="module")
def db():
    c = AsyncIOMotorClient(os.environ["MONGO_URL"])
    return c[os.environ["DB_NAME"]]


def _insert_stale(db, day_label: str, tier: str, days_ago: int):
    now = datetime.now(timezone.utc)
    stale = now - timedelta(days=days_ago)
    doc = {
        "day": day_label,
        "tier": tier,
        "date": stale.replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
        "predictions": [{"match": {"id": "stale-fixture-id", "date": stale.isoformat()}}],
        "stats": {"total": 1, "tier": tier.capitalize(), "description": "stale", "avg_confidence": 0.0},
        "compiled_at": stale.isoformat(),
        "expires_at": (stale + timedelta(days=2)).isoformat(),
    }
    return asyncio.get_event_loop().run_until_complete(
        db.compiled_predictions.update_one(
            {"day": day_label, "tier": tier}, {"$set": doc}, upsert=True,
        )
    )


def test_tiered_rejects_stale_today_cache(db):
    """Insert a 9-day-old 'today' cache doc → API must 404 with a
    'Stale...' detail message rather than returning the stale data."""
    # Use bronze so we don't disturb the live silver/gold/platinum docs.
    asyncio.get_event_loop().run_until_complete(
        db.compiled_predictions.update_one(
            {"day": "today", "tier": "bronze"},
            {"$set": {
                "day": "today",
                "tier": "bronze",
                "date": (datetime.now(timezone.utc) - timedelta(days=9))
                    .replace(hour=0, minute=0, second=0, microsecond=0).isoformat(),
                "predictions": [{"match": {"id": "stale", "date": "2026-05-09T00:00:00+00:00"}}],
                "stats": {"total": 1, "tier": "Bronze", "description": "test stale"},
                "compiled_at": (datetime.now(timezone.utc) - timedelta(days=9)).isoformat(),
                "expires_at": (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(),
            }},
            upsert=True,
        )
    )

    r = requests.get(f"{API}/predictions/tiered?day=today&tier=bronze", timeout=10)
    assert r.status_code == 404, r.text
    detail = r.json().get("detail", "")
    assert "Stale" in detail or "stale" in detail.lower()

    # Cleanup
    asyncio.get_event_loop().run_until_complete(
        db.compiled_predictions.delete_one({"day": "today", "tier": "bronze"})
    )


def test_tiered_accepts_fresh_today_cache(db):
    """A freshly-compiled doc whose `date` matches today's UTC date
    must be served as-is."""
    now = datetime.now(timezone.utc)
    today_date = now.replace(hour=0, minute=0, second=0, microsecond=0)
    asyncio.get_event_loop().run_until_complete(
        db.compiled_predictions.update_one(
            {"day": "today", "tier": "bronze"},
            {"$set": {
                "day": "today",
                "tier": "bronze",
                "date": today_date.isoformat(),
                "predictions": [{"match": {"id": "fresh", "date": today_date.isoformat()}}],
                "stats": {"total": 1, "tier": "Bronze", "description": "test fresh"},
                "compiled_at": now.isoformat(),
                "expires_at": (now + timedelta(days=2)).isoformat(),
            }},
            upsert=True,
        )
    )
    r = requests.get(f"{API}/predictions/tiered?day=today&tier=bronze", timeout=10)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["day"] == "Today"
    assert len(body["predictions"]) == 1

    # Cleanup
    asyncio.get_event_loop().run_until_complete(
        db.compiled_predictions.delete_one({"day": "today", "tier": "bronze"})
    )
