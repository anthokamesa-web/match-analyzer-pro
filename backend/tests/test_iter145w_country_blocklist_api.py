"""Iter 145w — Admin country-blocklist API + HT score in schedule live state."""
import os
import requests

API_URL = os.environ.get("BACKEND_BASE_URL", "http://localhost:8001").rstrip("/")
API = f"{API_URL}/api"


def _admin_token():
    r = requests.post(f"{API}/auth/login", json={"email": "admin@ndakubet.com", "password": "adminpass123"}, timeout=15)
    assert r.status_code == 200
    return r.json()["access_token"]


def _user_token():
    r = requests.post(f"{API}/auth/login", json={"email": "testuser1@ndakubet.com", "password": "strongpass123"}, timeout=15)
    assert r.status_code == 200
    return r.json()["access_token"]


def test_get_country_blocklist_returns_default():
    h = {"Authorization": f"Bearer {_admin_token()}"}
    r = requests.get(f"{API}/admin/country-blocklist", headers=h, timeout=15)
    assert r.status_code == 200
    body = r.json()
    assert "russia" in body["default"]
    assert "current" in body
    assert "count" in body


def test_put_country_blocklist_lowercases_and_sorts():
    h = {"Authorization": f"Bearer {_admin_token()}"}
    r = requests.put(
        f"{API}/admin/country-blocklist",
        headers=h,
        json={"countries": ["Russia", "  North-Korea ", "italy", ""]},
        timeout=15,
    )
    assert r.status_code == 200
    body = r.json()
    # Lowercased + sorted + empty filtered out.
    assert body["current"] == ["italy", "north-korea", "russia"]
    assert body["count"] == 3

    # Restore to default to keep DB clean for other tests.
    requests.put(f"{API}/admin/country-blocklist", headers=h, json={"countries": ["russia"]}, timeout=15)


def test_put_country_blocklist_rejects_bad_payload():
    h = {"Authorization": f"Bearer {_admin_token()}"}
    r = requests.put(f"{API}/admin/country-blocklist", headers=h, json={"countries": "russia"}, timeout=15)
    assert r.status_code == 400


def test_country_blocklist_admin_only():
    h = {"Authorization": f"Bearer {_user_token()}"}
    r = requests.get(f"{API}/admin/country-blocklist", headers=h, timeout=15)
    assert r.status_code in (401, 403)
    r = requests.put(f"{API}/admin/country-blocklist", headers=h, json={"countries": []}, timeout=15)
    assert r.status_code in (401, 403)
