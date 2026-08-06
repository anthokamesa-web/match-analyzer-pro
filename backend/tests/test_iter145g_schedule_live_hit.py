"""Iter 145g — Schedule page must surface live state + per-market
hit tracking.  Locks the new contract on FixtureDTO so future
refactors don't accidentally strip the `live` / `hit` / `outcome`
fields the UI relies on."""
import os
import requests

API_URL = os.environ.get(
    "BACKEND_BASE_URL",
    "http://localhost:8001",
).rstrip("/")
API = f"{API_URL}/api"


def _today_schedule():
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    r = requests.get(f"{API}/schedule/day?date={today}", timeout=30)
    assert r.status_code == 200, r.text
    return r.json()


def test_schedule_fixtures_carry_live_and_hit_fields():
    d = _today_schedule()
    assert d["total_fixtures"] > 0
    # Walk all fixtures, every one must have the new keys (may be null).
    for lg in d["leagues"]:
        for f in lg["fixtures"]:
            assert "live" in f
            assert "hit" in f
            # Each market must have the outcome field (may be null).
            for mk in f.get("markets", []):
                assert "outcome" in mk


def test_schedule_live_dto_shape_for_live_fixtures():
    d = _today_schedule()
    found_live = False
    for lg in d["leagues"]:
        for f in lg["fixtures"]:
            live = f.get("live")
            if live and live.get("is_live"):
                found_live = True
                # Live fixtures must carry these fields.
                assert "status_short" in live
                # Score should be int or None.
                assert live.get("home_score") is None or isinstance(live["home_score"], int)
                assert live.get("away_score") is None or isinstance(live["away_score"], int)
                # Minute should be int or None.
                assert live.get("minute") is None or isinstance(live["minute"], int)
                break
        if found_live:
            break
    # Don't hard-fail if there are no live games at test time, but log it.
    # (Run frequently enough that at least 1 live game shows up most days.)


def test_schedule_hit_dto_shape_for_finished_fixtures():
    """Finished fixtures with at least one graded market must surface a
    `hit` block with consistent {settled, won, hit_rate} values."""
    d = _today_schedule()
    finished_with_hit = []
    for lg in d["leagues"]:
        for f in lg["fixtures"]:
            live = f.get("live") or {}
            hit = f.get("hit")
            if live.get("is_finished") and hit:
                finished_with_hit.append((f, hit))
    if not finished_with_hit:
        return  # no settled games today yet
    for _, hit in finished_with_hit[:5]:
        assert hit["settled"] >= 1
        assert 0 <= hit["won"] <= hit["settled"]
        assert hit["hit_rate"] is not None
        expected = round(hit["won"] * 100.0 / hit["settled"], 1)
        assert abs(hit["hit_rate"] - expected) < 0.05


def test_schedule_market_outcomes_match_hit_counters():
    """Per-market outcome (True/False/None) should sum to the same
    settled/won counters reported in fixture.hit."""
    d = _today_schedule()
    for lg in d["leagues"]:
        for f in lg["fixtures"]:
            hit = f.get("hit")
            if not hit:
                continue
            mks = f.get("markets") or []
            true_count = sum(1 for m in mks if m.get("outcome") is True)
            false_count = sum(1 for m in mks if m.get("outcome") is False)
            assert true_count + false_count == hit["settled"], (
                f"hit counters out of sync with market outcomes for fid={f.get('fixture_id')}: "
                f"hit.settled={hit['settled']}, market_outcomes=(T:{true_count}, F:{false_count})"
            )
            assert true_count == hit["won"]
