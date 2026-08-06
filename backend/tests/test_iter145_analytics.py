"""Iter 145 — Backend tests for confidence-trend + cold-start endpoints.

Validates schema contracts via a live test backend.  Mongo state is
exercised against real data — assertions are existence-based, not
exact-value-based, so the suite remains stable as the upstream
prediction_results / schedule_clicks volumes evolve.
"""
import os
import pytest
import requests


API_URL = os.environ.get(
    "BACKEND_BASE_URL",
    "http://localhost:8001",
).rstrip("/")
API = f"{API_URL}/api"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"


@pytest.fixture(scope="module")
def admin_token():
    r = requests.post(
        f"{API}/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        timeout=15,
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


# ---------------------------------------------------------------------------
# /api/analytics/confidence-trend
# ---------------------------------------------------------------------------
def test_analytics_trend_default():
    r = requests.get(f"{API}/analytics/confidence-trend", timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["days"] == 30
    assert isinstance(body["leagues"], list)
    if body["leagues"]:
        lg = body["leagues"][0]
        for k in (
            "league_id", "days", "total_settled", "overall_hit_rate",
            "recent_hit_rate", "drift_pp", "avg_confidence", "points",
        ):
            assert k in lg, f"missing {k}"
        assert isinstance(lg["points"], list)
        # Densification: one point per day.
        assert len(lg["points"]) == 30


def test_analytics_trend_invalid_days():
    r = requests.get(f"{API}/analytics/confidence-trend?days=400", timeout=10)
    assert r.status_code == 422  # FastAPI Query validation


def test_analytics_trend_custom_window():
    r = requests.get(f"{API}/analytics/confidence-trend?days=14&limit=3", timeout=30)
    assert r.status_code == 200
    body = r.json()
    assert body["days"] == 14
    assert len(body["leagues"]) <= 3
    for lg in body["leagues"]:
        assert len(lg["points"]) == 14


# ---------------------------------------------------------------------------
# /api/schedule/league/{league_id}/confidence-trend
# ---------------------------------------------------------------------------
def test_league_trend_known_league():
    # La Liga (140) is one of the highest-volume leagues in our test data.
    r = requests.get(
        f"{API}/schedule/league/140/confidence-trend?days=14", timeout=20,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["league_id"] == 140
    assert body["days"] == 14
    assert len(body["points"]) == 14
    for p in body["points"]:
        assert "date" in p
        assert "settled" in p and p["settled"] >= 0
        assert "hit_rate" in p and 0 <= p["hit_rate"] <= 100
        assert "avg_confidence" in p


def test_league_trend_unknown_league_returns_zero_filled():
    # A nonsense league_id returns a zero-filled trend, not 404 — keeps
    # the frontend rendering logic simple.
    r = requests.get(
        f"{API}/schedule/league/9999999/confidence-trend?days=7", timeout=10,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["total_settled"] == 0
    assert all(p["settled"] == 0 for p in body["points"])


def test_league_trend_invalid_days():
    r = requests.get(
        f"{API}/schedule/league/140/confidence-trend?days=400", timeout=10,
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# /api/admin/cold-start-leagues
# ---------------------------------------------------------------------------
def test_cold_start_requires_admin():
    r = requests.get(f"{API}/admin/cold-start-leagues", timeout=10)
    # Either 401 (no auth) or 403 (auth required) — both acceptable.
    assert r.status_code in (401, 403), r.text


def test_cold_start_admin_ok(admin_token):
    r = requests.get(
        f"{API}/admin/cold-start-leagues?days=30&limit=10&auto_sync=false",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=20,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    for k in (
        "days", "total_clicks", "total_leagues",
        "auto_sync_threshold", "auto_sync_fired_count", "leagues",
    ):
        assert k in body
    assert body["days"] == 30
    assert isinstance(body["leagues"], list)
    assert len(body["leagues"]) <= 10
    # Sorted by gap_score descending.
    scores = [lg["gap_score"] for lg in body["leagues"]]
    assert scores == sorted(scores, reverse=True)
    for lg in body["leagues"]:
        for k in (
            "league_id", "clicks", "unique_match_clicks",
            "settled_markets", "gap_score",
            "last_synced_at", "auto_sync_fired",
        ):
            assert k in lg
    # auto_sync=false → no fires this run
    assert body["auto_sync_fired_count"] == 0


def test_cold_start_manual_sync_and_cooldown(admin_token):
    """Iter 145b — first POST should trigger, second should cooldown."""
    # Pick the highest-gap league from the existing data.
    r = requests.get(
        f"{API}/admin/cold-start-leagues?days=30&limit=5&auto_sync=false",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=20,
    )
    leagues = r.json().get("leagues", [])
    if not leagues:
        pytest.skip("No cold-start leagues in dataset")
    lid = leagues[0]["league_id"]

    # First call may or may not trigger depending on prior cooldown
    # state — the contract we test is: response shape is correct.
    r1 = requests.post(
        f"{API}/admin/cold-start-leagues/{lid}/sync",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=30,
    )
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["league_id"] == lid
    assert "triggered" in body1
    if body1["triggered"]:
        assert body1["result"] is not None
        assert body1["result"]["league_id"] == lid
        # Now hit cooldown.
        r2 = requests.post(
            f"{API}/admin/cold-start-leagues/{lid}/sync",
            headers={"Authorization": f"Bearer {admin_token}"},
            timeout=10,
        )
        body2 = r2.json()
        assert body2["triggered"] is False
        assert body2["cooldown_remaining_h"] is not None
        assert body2["cooldown_remaining_h"] > 0


def test_cold_start_manual_sync_requires_admin():
    r = requests.post(f"{API}/admin/cold-start-leagues/131/sync", timeout=10)
    assert r.status_code in (401, 403)
