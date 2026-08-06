"""
Iter 137 backend tests — TV broadcasts home-league-country + match reminders.

Covers:
  - GET /api/matches/{any}/broadcasts: event_country + is_home_league_country flags
  - POST/GET/DELETE /api/me/match-reminders idempotency, validation, lifecycle
"""
import os
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"


# -----------------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------------
@pytest.fixture(scope="session")
def auth_token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"Login failed: {r.status_code} {r.text}")
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok
    return tok


@pytest.fixture(scope="session")
def auth_headers(auth_token):
    return {"Authorization": f"Bearer {auth_token}", "Content-Type": "application/json"}


# Auto-cleanup any reminders created during these tests
@pytest.fixture(scope="session", autouse=True)
def cleanup_reminders(auth_headers):
    yield
    try:
        r = requests.get(f"{BASE_URL}/api/me/match-reminders", headers=auth_headers, timeout=30)
        if r.status_code == 200:
            for item in r.json():
                if item.get("status") == "pending":
                    requests.delete(
                        f"{BASE_URL}/api/me/match-reminders/{item['id']}",
                        headers=auth_headers, timeout=15
                    )
    except Exception:
        pass


# -----------------------------------------------------------------------------
# Broadcasts — home league country flag
# -----------------------------------------------------------------------------
class TestBroadcastsHomeLeagueCountry:
    def test_premier_league_arsenal_chelsea(self, auth_headers):
        r = requests.get(
            f"{BASE_URL}/api/matches/test-pl/broadcasts",
            params={"home": "Arsenal", "away": "Chelsea", "date": "2026-03-01"},
            headers=auth_headers, timeout=40,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "ok", data
        # event_country must be England for Premier League
        assert (data.get("event_country") or "").lower() == "england", data.get("event_country")
        home_league = [c for c in data["channels"] if c.get("is_home_league_country")]
        assert len(home_league) >= 2, f"Expected >=2 UK channels, got {len(home_league)}"
        names = {c["name"] for c in home_league}
        assert any("Sky Sports" in n for n in names), names
        # All home_league channels should have country in UK alias group
        for c in home_league:
            assert (c.get("country") or "").lower() in {"united kingdom", "england", "scotland", "wales"}

    def test_la_liga_real_barca(self, auth_headers):
        r = requests.get(
            f"{BASE_URL}/api/matches/test-laliga/broadcasts",
            params={"home": "Real Madrid", "away": "Barcelona", "date": "2025-10-26"},
            headers=auth_headers, timeout=40,
        )
        assert r.status_code == 200, r.text
        data = r.json()
        # If TheSportsDB cannot match this fixture, skip rather than fail
        if data["status"] != "ok":
            pytest.skip(f"La Liga fixture not matched upstream: status={data['status']}")
        assert (data.get("event_country") or "").lower() == "spain"
        spain_chans = [c for c in data["channels"] if c.get("is_home_league_country")]
        assert len(spain_chans) >= 1, f"Expected >=1 Spain channel, got 0"
        for c in spain_chans:
            assert (c.get("country") or "").lower() == "spain"


# -----------------------------------------------------------------------------
# Match reminders
# -----------------------------------------------------------------------------
def _kickoff_in(minutes: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


class TestMatchReminders:
    def test_create_reminder_success(self, auth_headers):
        payload = {
            "match_id": "TEST_iter137_a",
            "home_team": "Arsenal",
            "away_team": "Chelsea",
            "league": "Premier League",
            "kickoff_iso": _kickoff_in(120),  # 2 hours away
            "channel_name": "Sky Sports Premier League",
            "channel_country": "United Kingdom",
        }
        r = requests.post(f"{BASE_URL}/api/me/match-reminders", json=payload, headers=auth_headers, timeout=15)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "pending"
        assert data["match_id"] == payload["match_id"]
        assert data["channel_name"] == payload["channel_name"]
        # fire_at == kickoff - 30min (allow 5s drift)
        ko = datetime.fromisoformat(data["kickoff_iso"].replace("Z", "+00:00"))
        fa = datetime.fromisoformat(data["fire_at"].replace("Z", "+00:00"))
        delta = (ko - fa).total_seconds()
        assert 29 * 60 <= delta <= 31 * 60, f"fire_at should be ~30min before kickoff, got {delta}s"
        # Stash id for later tests via class attribute
        TestMatchReminders._created_id = data["id"]

    def test_create_reminder_too_soon_400(self, auth_headers):
        payload = {
            "match_id": "TEST_iter137_soon",
            "home_team": "A", "away_team": "B",
            "kickoff_iso": _kickoff_in(5),  # 5 min away
        }
        r = requests.post(f"{BASE_URL}/api/me/match-reminders", json=payload, headers=auth_headers, timeout=15)
        assert r.status_code == 400, r.text
        assert "30" in r.text  # error message references 30 min

    def test_create_reminder_idempotent(self, auth_headers):
        payload = {
            "match_id": "TEST_iter137_a",
            "home_team": "Arsenal", "away_team": "Chelsea",
            "league": "Premier League",
            "kickoff_iso": _kickoff_in(120),
            "channel_name": "Sky Sports Premier League",
            "channel_country": "United Kingdom",
        }
        r1 = requests.post(f"{BASE_URL}/api/me/match-reminders", json=payload, headers=auth_headers, timeout=15)
        r2 = requests.post(f"{BASE_URL}/api/me/match-reminders", json=payload, headers=auth_headers, timeout=15)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["id"] == r2.json()["id"], "Idempotent POST must return same reminder id"

    def test_list_reminders_sorted(self, auth_headers):
        # Add a 2nd reminder further out
        far = {
            "match_id": "TEST_iter137_b",
            "home_team": "X", "away_team": "Y",
            "kickoff_iso": _kickoff_in(300),
            "channel_name": "TNT Sports",
            "channel_country": "United Kingdom",
        }
        requests.post(f"{BASE_URL}/api/me/match-reminders", json=far, headers=auth_headers, timeout=15)

        r = requests.get(f"{BASE_URL}/api/me/match-reminders", headers=auth_headers, timeout=15)
        assert r.status_code == 200
        items = r.json()
        assert isinstance(items, list) and len(items) >= 2
        # Sorted ascending by fire_at
        fire_ats = [datetime.fromisoformat(i["fire_at"].replace("Z", "+00:00")) for i in items]
        assert fire_ats == sorted(fire_ats), "Reminders must be sorted asc by fire_at"

    def test_delete_reminder_cancels(self, auth_headers):
        rid = getattr(TestMatchReminders, "_created_id", None)
        assert rid, "Prior create test must have populated _created_id"
        r = requests.delete(f"{BASE_URL}/api/me/match-reminders/{rid}", headers=auth_headers, timeout=15)
        assert r.status_code == 200, r.text
        # Verify status=cancelled via list endpoint
        lst = requests.get(f"{BASE_URL}/api/me/match-reminders", headers=auth_headers, timeout=15).json()
        match = next((x for x in lst if x["id"] == rid), None)
        assert match is not None and match["status"] == "cancelled"

    def test_delete_already_cancelled_404(self, auth_headers):
        rid = getattr(TestMatchReminders, "_created_id", None)
        r = requests.delete(f"{BASE_URL}/api/me/match-reminders/{rid}", headers=auth_headers, timeout=15)
        assert r.status_code == 404, r.text

    def test_delete_nonexistent_404(self, auth_headers):
        r = requests.delete(f"{BASE_URL}/api/me/match-reminders/does-not-exist-xxx",
                             headers=auth_headers, timeout=15)
        assert r.status_code == 404

    def test_unauthenticated_blocked(self):
        r = requests.get(f"{BASE_URL}/api/me/match-reminders", timeout=15)
        assert r.status_code in (401, 403)


# -----------------------------------------------------------------------------
# Dispatch loop liveness check (via logs not directly accessible from test env;
# fallback: insert via API and assert pending appears, since loop is internal)
# -----------------------------------------------------------------------------
class TestDispatchLoopLive:
    def test_loop_started_marker_via_health(self, auth_headers):
        # Indirect: just confirm the endpoint is mounted and responsive.
        r = requests.get(f"{BASE_URL}/api/me/match-reminders", headers=auth_headers, timeout=10)
        assert r.status_code == 200
