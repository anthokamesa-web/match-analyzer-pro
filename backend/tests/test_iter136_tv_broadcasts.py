"""Iter 136 — Where to Watch (TV Broadcasts) backend tests."""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=15)
    assert r.status_code == 200, f"login failed {r.status_code}: {r.text}"
    j = r.json()
    return j.get("access_token") or j.get("token")


@pytest.fixture(scope="module")
def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


# ---- /api/tv/countries ----
def test_tv_countries_list():
    r = requests.get(f"{BASE_URL}/api/tv/countries", timeout=15)
    assert r.status_code == 200
    data = r.json()
    assert "countries" in data
    countries = data["countries"]
    assert len(countries) == 26, f"expected 26 countries, got {len(countries)}"
    codes = {c["code"] for c in countries}
    for required in ["GB", "US", "KE", "INT"]:
        assert required in codes
    for c in countries:
        assert "code" in c and "name" in c and "flag" in c


# ---- broadcasts: positive path Arsenal vs Chelsea 2026-03-01 ----
def test_broadcasts_positive_uk_highlight():
    params = {"home": "Arsenal", "away": "Chelsea", "date": "2026-03-01", "country": "GB"}
    r = requests.get(f"{BASE_URL}/api/matches/fixture123/broadcasts", params=params, timeout=30)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "ok", f"expected status=ok, got {data}"
    channels = data["channels"]
    assert len(channels) >= 1, "expected at least one channel"
    # Find Sky Sports Premier League and Sky Sports Main Event
    sky_pl = next((c for c in channels if "sky sports premier league" in c["name"].lower()), None)
    sky_main = next((c for c in channels if "sky sports main event" in c["name"].lower()), None)
    if sky_pl:
        assert sky_pl["is_user_country"] is True, f"Sky Sports PL should be flagged user-country GB: {sky_pl}"
    if sky_main:
        assert sky_main["is_user_country"] is True, f"Sky Sports Main Event should be flagged user-country GB: {sky_main}"
    # at least one of them should exist
    assert sky_pl or sky_main, "Neither Sky Sports PL nor Main Event present in channels list"


def test_broadcasts_cache_second_hit():
    params = {"home": "Arsenal", "away": "Chelsea", "date": "2026-03-01", "country": "GB"}
    r1 = requests.get(f"{BASE_URL}/api/matches/fixture123/broadcasts", params=params, timeout=30)
    time.sleep(1)
    r2 = requests.get(f"{BASE_URL}/api/matches/fixture123/broadcasts", params=params, timeout=30)
    assert r2.status_code == 200
    data2 = r2.json()
    assert data2.get("cached") is True, f"second call should be cached=true, got {data2.get('cached')}"
    assert len(data2["channels"]) == len(r1.json()["channels"])


# ---- broadcasts: negative path ----
def test_broadcasts_negative_path():
    params = {"home": "FakeTeamFC", "away": "AnotherBogusUtd", "date": "2030-01-01"}
    r = requests.get(f"{BASE_URL}/api/matches/bogus/broadcasts", params=params, timeout=30)
    assert r.status_code == 200
    data = r.json()
    assert data["status"] in ("not_matched", "no_listings"), f"unexpected status {data}"
    assert data["channels"] == []


# ---- /api/me/tv-country auth flow ----
def test_get_tv_country_requires_auth():
    r = requests.get(f"{BASE_URL}/api/me/tv-country", timeout=15)
    assert r.status_code in (401, 403)


def test_patch_invalid_country_returns_400(auth_headers):
    r = requests.patch(
        f"{BASE_URL}/api/me/tv-country",
        json={"country_code": "XX"},
        headers=auth_headers,
        timeout=15,
    )
    assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text}"


def test_patch_tv_country_full_flow(auth_headers):
    # First reset to KE
    r = requests.patch(
        f"{BASE_URL}/api/me/tv-country",
        json={"country_code": "KE"},
        headers=auth_headers,
        timeout=15,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data.get("ok") is True
    assert data.get("country_code") == "KE"

    # Verify GET reflects it
    r2 = requests.get(f"{BASE_URL}/api/me/tv-country", headers=auth_headers, timeout=15)
    assert r2.status_code == 200
    assert r2.json().get("country_code") == "KE"

    # Verify /api/auth/me reflects tv_country
    r3 = requests.get(f"{BASE_URL}/api/auth/me", headers=auth_headers, timeout=15)
    assert r3.status_code == 200
    me = r3.json()
    assert me.get("tv_country") == "KE", f"auth/me did not surface tv_country: {me}"


def test_broadcasts_uses_profile_country_when_no_query(auth_headers):
    # Set profile to GB
    r0 = requests.patch(
        f"{BASE_URL}/api/me/tv-country",
        json={"country_code": "GB"},
        headers=auth_headers,
        timeout=15,
    )
    assert r0.status_code == 200

    # Call broadcasts WITHOUT country query param but authenticated
    params = {"home": "Arsenal", "away": "Chelsea", "date": "2026-03-01"}
    r = requests.get(
        f"{BASE_URL}/api/matches/fixture123/broadcasts",
        params=params,
        headers=auth_headers,
        timeout=30,
    )
    assert r.status_code == 200
    data = r.json()
    if data["status"] == "ok":
        uk = [c for c in data["channels"] if c.get("is_user_country")]
        # Some UK channels must be flagged via profile fallback
        assert len(uk) > 0, f"expected UK highlights via profile fallback, got {uk}"
