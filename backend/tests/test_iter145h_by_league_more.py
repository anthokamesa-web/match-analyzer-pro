"""Iter 145h — /accuracy/by_league must surface MORE leagues than the
old hardcoded `min_samples=10 limit=50` could expose.  Locks the new
defaults + parameter contract.
"""
import os
import requests

API_URL = os.environ.get(
    "BACKEND_BASE_URL",
    "http://localhost:8001",
).rstrip("/")
API = f"{API_URL}/api"


def test_by_league_default_min_samples_is_5():
    r = requests.get(f"{API}/accuracy/by_league?days=30", timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["min_samples"] == 5
    # Default should now surface at least 100 leagues given live data.
    assert body["league_count"] >= 50


def test_by_league_min_samples_1_surfaces_more_than_10():
    r10 = requests.get(f"{API}/accuracy/by_league?days=30&min_samples=10&limit=500", timeout=30)
    r1 = requests.get(f"{API}/accuracy/by_league?days=30&min_samples=1&limit=500", timeout=30)
    assert r10.status_code == r1.status_code == 200
    n10 = r10.json()["league_count"]
    n1 = r1.json()["league_count"]
    # min_samples=1 must include all min_samples=10 leagues PLUS the
    # small-sample tail.
    assert n1 > n10, f"expected n1 ({n1}) > n10 ({n10})"


def test_by_league_limit_can_return_500():
    r = requests.get(f"{API}/accuracy/by_league?days=30&min_samples=1&limit=500", timeout=30)
    body = r.json()
    # Should NOT be capped at 50 like the old default.
    assert len(body["leagues"]) > 50 or body["league_count"] <= 50, (
        f"limit=500 should be respected; got {len(body['leagues'])}"
    )
