"""Iter 145m — Public share URL endpoints."""
import os
import requests
from datetime import datetime, timezone, timedelta

API_URL = os.environ.get("BACKEND_BASE_URL", "http://localhost:8001").rstrip("/")
API = f"{API_URL}/api"


def test_share_endpoint_anonymous():
    """No auth required — endpoint must be open."""
    yest = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    r = requests.get(f"{API}/share/track-record/{yest}", timeout=15)
    assert r.status_code == 200, r.text
    body = r.json()
    for k in ("date", "summary", "leaderboard", "total_fixtures"):
        assert k in body
    assert body["date"] == yest


def test_share_og_image_anonymous():
    yest = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
    r = requests.get(f"{API}/share/track-record/{yest}/og.png", timeout=15)
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("image/png")
    assert len(r.content) > 1000


def test_share_404_for_unknown_date():
    r = requests.get(f"{API}/share/track-record/1900-01-01", timeout=15)
    assert r.status_code == 404
