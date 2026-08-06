"""
Iter 119 — SendGrid email digest pipeline.

Tests the pure-function bits (token signing, HTML rendering) without
hitting SendGrid.  Network sends are intentionally not invoked.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("JWT_SECRET", "test-secret-for-unsub-signing")


def test_unsubscribe_round_trip():
    from email_service import unsubscribe_url, verify_unsubscribe_token
    import urllib.parse as up
    url = unsubscribe_url("user-abc-123", "curated_slips")
    q = up.parse_qs(up.urlparse(url).query)
    assert "u" in q and "k" in q and "t" in q
    token = q["t"][0]
    assert verify_unsubscribe_token("user-abc-123", "curated_slips", token)
    # Wrong key → fails
    assert not verify_unsubscribe_token("user-abc-123", "featured_picks", token)
    # Wrong user → fails
    assert not verify_unsubscribe_token("user-other", "curated_slips", token)
    # Wrong token → fails
    assert not verify_unsubscribe_token("user-abc-123", "curated_slips", "WRONG")


def test_render_curated_slip_email_includes_required_fields():
    from email_service import render_curated_slip_email
    slip = {
        "date": "2026-05-11",
        "avg_leg_confidence": 76.2,
        "combined_odds_decimal": 142.3,
        "legs": [
            {
                "home_team": "Porto", "away_team": "Benfica",
                "league": "Primeira Liga", "country": "Portugal",
                "market_type": "BTTS", "prediction": "No",
                "confidence": 80.0, "fixture_id": 1,
            },
        ],
    }
    rendered = render_curated_slip_email(slip, {"id": "u1", "email": "x@y.com"}, "morning")
    assert "Morning Curated Slip" in rendered["subject"]
    assert "Porto" in rendered["html"]
    assert "Benfica" in rendered["html"]
    assert "Primeira Liga" in rendered["html"]
    assert "BTTS" in rendered["html"]
    assert "80%" in rendered["html"]
    # Unsubscribe link present
    assert "unsubscribe" in rendered["html"]
    assert "curated_slips" in rendered["html"]


def test_render_evening_slot_label():
    from email_service import render_curated_slip_email
    slip = {"date": "2026-05-11", "avg_leg_confidence": 80, "legs": []}
    r = render_curated_slip_email(slip, {"id": "u", "email": "x@y.com"}, "evening")
    assert "Tonight" in r["subject"] or "Evening" in r["subject"] or "Bonus" in r["subject"]


def test_render_featured_picks_skips_empty_sections():
    from email_service import render_featured_picks_email
    user = {"id": "u1", "email": "x@y.com"}
    r = render_featured_picks_email(
        user, today_top=[
            {"home_team": "A", "away_team": "B", "league": "L",
             "country": "Spain", "market_type": "1X2", "prediction": "A",
             "confidence": 70.0, "fixture_id": 1},
        ],
        htbtts_acca=[], weekend_slate=[], elite_week=[], halftime=[],
    )
    assert "Today's Top Picks" in r["html"]
    # Empty sections are NOT rendered as empty headers
    assert "HT BTTS Acca" not in r["html"]
    assert "Weekend Big Slate" not in r["html"]


def test_render_featured_includes_all_sections_when_populated():
    from email_service import render_featured_picks_email
    user = {"id": "u1", "email": "x@y.com"}
    leg = {"home_team": "A", "away_team": "B", "league": "L", "country": "Spain",
           "market_type": "1X2", "prediction": "A", "confidence": 70.0, "fixture_id": 1}
    r = render_featured_picks_email(
        user, today_top=[leg], htbtts_acca=[leg], weekend_slate=[leg],
        elite_week=[leg], halftime=[leg],
    )
    for section in (
        "Today's Top Picks", "HT BTTS Acca", "Weekend Big Slate",
        "Elite Leagues", "Halftime",
    ):
        assert section in r["html"], f"missing section: {section}"


def test_send_email_swallows_missing_api_key(monkeypatch):
    """When SENDGRID_API_KEY is unset, send_email must log + return 0
    rather than crash — production needs graceful degradation."""
    import asyncio
    monkeypatch.delenv("SENDGRID_API_KEY", raising=False)
    # Reload module to pick up the missing key
    import importlib, email_service
    importlib.reload(email_service)
    code = asyncio.get_event_loop().run_until_complete(
        email_service.send_email("x@y.com", "test", "<p>hi</p>")
    )
    assert code == 0  # 0 == graceful skip


def test_user_subscribed_helper():
    from email_service import _user_subscribed
    assert _user_subscribed({"email_subscriptions": {"curated_slips": True}}, "curated_slips") is True
    assert _user_subscribed({"email_subscriptions": {"curated_slips": False}}, "curated_slips") is False
    assert _user_subscribed({}, "curated_slips") is False
    assert _user_subscribed(None, "curated_slips") is False
