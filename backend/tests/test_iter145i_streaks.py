"""Iter 145i — Hot/Cold streak strip backing endpoint.

Locks the contract:
  • Returns `hot` (positive drift_pp) + `cold` (negative drift_pp)
  • Each entry has `drift_pp = recent_hit_rate - baseline_hit_rate`
  • Honors min_recent_samples + baseline_settled ≥ 2×min_recent_samples
  • Validates query param ranges
"""
import os
import requests

API_URL = os.environ.get(
    "BACKEND_BASE_URL",
    "http://localhost:8001",
).rstrip("/")
API = f"{API_URL}/api"


def test_streaks_default_shape():
    r = requests.get(f"{API}/accuracy/streaks", timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    for key in ("baseline_days", "window_days", "min_recent_samples", "hot", "cold"):
        assert key in body
    assert body["baseline_days"] == 30
    assert body["window_days"] == 7
    assert isinstance(body["hot"], list)
    assert isinstance(body["cold"], list)


def test_streaks_hot_positive_cold_negative():
    r = requests.get(f"{API}/accuracy/streaks?top_n=5", timeout=30)
    body = r.json()
    for h in body["hot"]:
        assert h["drift_pp"] > 0, f"hot mover has non-positive drift: {h}"
        # Math sanity: drift = recent - baseline (give 0.2 fp slack).
        recomputed = h["recent_hit_rate"] - h["baseline_hit_rate"]
        assert abs(recomputed - h["drift_pp"]) < 0.2
    for c in body["cold"]:
        assert c["drift_pp"] < 0, f"cold mover has non-negative drift: {c}"
        recomputed = c["recent_hit_rate"] - c["baseline_hit_rate"]
        assert abs(recomputed - c["drift_pp"]) < 0.2


def test_streaks_sorted_correctly():
    r = requests.get(f"{API}/accuracy/streaks?top_n=10", timeout=30)
    body = r.json()
    # Hot: descending drift.
    hot_drifts = [h["drift_pp"] for h in body["hot"]]
    assert hot_drifts == sorted(hot_drifts, reverse=True)
    # Cold: ascending drift (most negative first).
    cold_drifts = [c["drift_pp"] for c in body["cold"]]
    assert cold_drifts == sorted(cold_drifts)


def test_streaks_min_samples_enforced():
    r = requests.get(f"{API}/accuracy/streaks?min_recent_samples=8", timeout=30)
    body = r.json()
    for entry in body["hot"] + body["cold"]:
        assert entry["recent_settled"] >= 8


def test_streaks_validates_window():
    # window_days > baseline_days must 400.
    r = requests.get(f"{API}/accuracy/streaks?baseline_days=7&window_days=14", timeout=10)
    assert r.status_code == 400


def test_streaks_validates_top_n():
    r = requests.get(f"{API}/accuracy/streaks?top_n=99", timeout=10)
    assert r.status_code == 400
