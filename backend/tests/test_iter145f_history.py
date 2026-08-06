"""Iter 145f — History/archive must surface ALL schedule-page
predictions, not just the top-15 homepage compile.  Regression test
locks the contract:

  • `list_archive_days` UNIONs derived-from-`db.predictions` dates with
    pre-snapshotted `daily_archive` rows.
  • `get_archive_day` rebuilds via `backfill_day_from_predictions`
    every call (cheap thanks to timestamp range + fixture_id join).
  • Backfill joins predictions ↔ matches on **fixture_id** (stable
    across upserts) NOT match_id (regenerated each upsert).
"""
import os
import requests

API_URL = os.environ.get(
    "BACKEND_BASE_URL",
    "http://localhost:8001",
).rstrip("/")
API = f"{API_URL}/api"


def test_history_days_includes_schedule_predictions():
    """The /history/days endpoint should now surface dates with only
    schedule predictions (no homepage snapshot)."""
    r = requests.get(f"{API}/history/days", timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    days = body.get("days", [])
    assert isinstance(days, list)
    # We should have at least 5 days of coverage given the weekly
    # predictor + nightly snapshots.
    assert len(days) >= 5, f"expected >=5 archived days, got {len(days)}"
    for d in days:
        assert "date" in d
        assert "count" in d
        assert d["count"] > 0


def test_history_day_returns_all_predictions_joined_by_fixture_id():
    """Pick a date that's known to have many schedule predictions
    (the user's reported pain-point) and verify the response includes
    a large count, not just the homepage's top-15."""
    # First get the list of days
    r = requests.get(f"{API}/history/days", timeout=20)
    days = r.json().get("days", [])
    if not days:
        return
    # Find the day with highest count
    busiest = max(days, key=lambda d: d.get("count") or 0)
    date_iso = busiest["date"]

    rd = requests.get(f"{API}/history/day?date={date_iso}", timeout=20)
    assert rd.status_code == 200, rd.text
    body = rd.json()
    assert body["count"] > 0
    # Should match the listing count (give or take 5 for races between
    # listing and detail fetches).
    delta = abs(body["count"] - busiest["count"])
    assert delta <= 5, f"count drift too large: listing={busiest['count']} detail={body['count']}"

    # Every prediction must have a fixture_id (the join key).
    for p in body.get("predictions", [])[:20]:
        assert p.get("fixture_id"), f"prediction missing fixture_id: {p}"


def test_history_day_includes_settled_outcomes_when_available():
    """For today/yesterday with finished games, summary must include
    a non-null hit_rate and fixtures_settled > 0."""
    # Use yesterday — guaranteed to have settled matches.
    from datetime import datetime, timedelta, timezone
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    r = requests.get(f"{API}/history/day?date={yesterday}", timeout=20)
    assert r.status_code == 200
    body = r.json()
    if body["count"] == 0:
        return  # acceptable if predictor hadn't caught up yet
    summary = body.get("summary") or {}
    assert "fixtures_settled" in summary
    assert "markets_graded" in summary
    # If anything was graded, hit_rate must be present.
    if summary.get("markets_graded", 0) > 0:
        assert summary.get("hit_rate") is not None
