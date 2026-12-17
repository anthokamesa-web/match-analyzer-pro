"""Ticket 335223 - booking codes don't exist on Betway's global/Canadian
site, so booking_code runs there must stop before any browser opens."""
import asyncio
import contextlib
import os
import sys

import pytest

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import betway_automation as ba  # noqa: E402
import placement_lock as pl  # noqa: E402

LEG = {"match_id": "m1", "market_label": "1X2", "pick": "Home",
       "home_team": "A", "away_team": "B"}


@pytest.mark.parametrize("url,ok", [
    (None, False),
    ("https://betway.com/g/en/sports", False),
    ("https://betway.com/g/en-ca/", False),
    ("https://www.betway.com", False),
    ("https://sports.betway.com/en/sports", False),
    ("https://www.betway.ca", False),
    ("https://www.betway.com.gh", True),
    ("https://www.betway.co.za", True),
])
def test_booking_codes_supported(url, ok, monkeypatch):
    monkeypatch.setattr(ba, "BETWAY_URL", "https://www.betway.com")
    assert ba.booking_codes_supported(url) is ok


def _call(monkeypatch, **kw):
    calls = []

    async def fake_run(**k):
        calls.append(k)
        return {"success": True, "stage": "reached_run"}

    @contextlib.asynccontextmanager
    async def fake_lock(**_k):
        yield

    monkeypatch.setattr(ba, "_run", fake_run)
    monkeypatch.setattr(pl, "placement_lock", fake_lock)
    args = dict(username="u", password="p", stake=1.0, selections=[LEG])
    args.update(kw)
    res = asyncio.new_event_loop().run_until_complete(ba.run_betway_parlay(**args))
    return res, calls


def test_booking_code_on_canadian_site_stops_before_browser(monkeypatch):
    res, calls = _call(monkeypatch, betway_url="https://betway.com/g/en/sports",
                       action="booking_code", app_user_id="user-1")
    assert calls == []
    assert res["success"] is False
    assert res["stage"] == "booking_code_unavailable"
    assert "Canadian" in res["message"] and res["skipped_selections"] == []


def test_place_on_canadian_site_still_runs(monkeypatch):
    res, calls = _call(monkeypatch, betway_url="https://betway.com/g/en/sports", action="place")
    assert res["stage"] == "reached_run" and calls[0]["action"] == "place"


def test_booking_code_on_regional_site_still_runs(monkeypatch):
    res, calls = _call(monkeypatch, betway_url="https://www.betway.com.gh", action="booking_code")
    assert res["stage"] == "reached_run" and calls[0]["action"] == "booking_code"
