"""
Iter 275n — Backend endpoint verification after competition_context integration.

Verifies that prediction / schedule / picks-performance / gold endpoints still
return HTTP 200 with sensible schema after `competition_context._form_weight`
was wired into precision_engine.py and team_statistics.py.
"""
import os
import datetime as dt
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # fallback (public URL from review_request) — REACT_APP_BACKEND_URL not
    # exported into the pytest process by default
    BASE_URL = "https://match-analyzer-pro-30.preview.emergentagent.com"

TIMEOUT = 90


# ---------- competition_context module import sanity ----------
def test_competition_context_imports_cleanly():
    from backend import competition_context as cc  # noqa: F401
    # Actual API surface (module uses classify_context, not classify_match).
    assert hasattr(cc, "classify_context")
    assert hasattr(cc, "is_friendly")
    assert hasattr(cc, "relevance_weight")
    assert hasattr(cc, "filter_relevant_matches")
    # Sanity: friendly classification via classify_context
    fr_ctx = cc.classify_context({"league": {"name": "Friendlies", "country": "World", "type": "League"}})
    assert cc.is_friendly(fr_ctx), f"expected friendly, got {fr_ctx}"
    # League classification
    lg_ctx = cc.classify_context({"league": {"name": "Premier League", "country": "England", "type": "League"}})
    assert not cc.is_friendly(lg_ctx)
    # Down-weight of friendly historical rows when upcoming is league
    w = cc.relevance_weight(fr_ctx, lg_ctx)
    assert 0.0 <= w < 1.0, f"friendly→league weight should be <1.0, got {w}"


def test_precision_engine_imports():
    # If competition_context wiring broke the import, this raises.
    from backend import precision_engine  # noqa: F401


def test_team_statistics_imports():
    from backend import team_statistics  # noqa: F401


# ---------- /api/predictions/top15 ----------
class TestTop15:
    def test_top15_returns_200(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=TIMEOUT)
        assert r.status_code == 200, r.text[:400]
        data = r.json()
        assert isinstance(data, (list, dict))

    def test_top15_item_schema(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=TIMEOUT)
        assert r.status_code == 200
        data = r.json()
        items = data if isinstance(data, list) else (
            data.get("predictions") or data.get("items") or data.get("data") or []
        )
        if not items:
            pytest.skip("Cold cache — top15 returned empty list; no schema to validate")
        first = items[0]
        assert isinstance(first, dict)
        # Common fields — accept several possible names.
        has_teams = any(k in first for k in ("home", "home_team", "match", "teams"))
        has_market = any(k in first for k in ("market", "market_type", "top_predictions", "prediction"))
        assert has_teams, f"missing team fields: keys={list(first.keys())[:15]}"
        assert has_market, f"missing market/prediction fields: keys={list(first.keys())[:15]}"

    def test_top15_day_today(self):
        r = requests.get(
            f"{BASE_URL}/api/predictions/top15",
            params={"day": "today"},
            timeout=TIMEOUT,
        )
        assert r.status_code == 200, r.text[:400]

    def test_top15_day_tomorrow(self):
        r = requests.get(
            f"{BASE_URL}/api/predictions/top15",
            params={"day": "tomorrow"},
            timeout=TIMEOUT,
        )
        assert r.status_code == 200, r.text[:400]


# ---------- /api/schedule/day ----------
def _dates_around_today():
    today = dt.datetime.utcnow().date()
    return [
        (today - dt.timedelta(days=1)).isoformat(),
        today.isoformat(),
        (today + dt.timedelta(days=1)).isoformat(),
    ]


@pytest.mark.parametrize("date_str", _dates_around_today())
def test_schedule_day(date_str):
    r = requests.get(
        f"{BASE_URL}/api/schedule/day",
        params={"date": date_str},
        timeout=TIMEOUT,
    )
    assert r.status_code == 200, f"date={date_str} status={r.status_code} body={r.text[:400]}"
    data = r.json()
    assert isinstance(data, dict), f"schedule/day expected dict payload, got {type(data)}"


# ---------- /api/picks/performance ----------
@pytest.mark.parametrize("pick_type", ["top20", "x5", "easywin"])
def test_picks_performance(pick_type):
    r = requests.get(
        f"{BASE_URL}/api/picks/performance",
        params={"type": pick_type},
        timeout=TIMEOUT,
    )
    assert r.status_code == 200, f"type={pick_type} status={r.status_code} body={r.text[:400]}"
    data = r.json()
    assert isinstance(data, dict)


# ---------- Quantum endpoints ----------
class TestQuantum:
    def test_quantum_accuracy_stats(self):
        # This is the closest analogue to a quantum top-list; verifies quantum
        # pipeline still evaluates without ImportError from competition_context.
        r = requests.get(f"{BASE_URL}/api/quantum/accuracy/stats", timeout=TIMEOUT)
        assert r.status_code in (200, 204), r.text[:400]

    def test_quantum_history_days(self):
        r = requests.get(f"{BASE_URL}/api/quantum/history/days", timeout=TIMEOUT)
        assert r.status_code == 200, r.text[:400]


# ---------- Gold pipeline ----------
def test_gold_daily_picks():
    r = requests.get(f"{BASE_URL}/api/gold/daily-picks", timeout=TIMEOUT)
    # daily-picks may require membership — accept 200 or 401/403; must NOT be 500.
    assert r.status_code in (200, 401, 403), f"status={r.status_code} body={r.text[:400]}"
    if r.status_code == 200:
        data = r.json()
        assert isinstance(data, (list, dict))


def test_gold_status_public():
    r = requests.get(f"{BASE_URL}/api/gold/status", timeout=TIMEOUT)
    assert r.status_code in (200, 401, 403), r.text[:400]


# ---------- Regression: no 500s on core endpoints ----------
ENDPOINTS_NO_500 = [
    "/api/predictions/top15",
    "/api/big-leagues/predictions",
    "/api/elite-leagues/week?league=premier-league&window=7d",
    "/api/live/now-playing",
    "/api/quantum/accuracy/stats",
    "/api/quantum/history/days",
    "/api/gold/status",
    "/api/gold/daily-picks",
]


@pytest.mark.parametrize("path", ENDPOINTS_NO_500)
def test_no_500_regression(path):
    r = requests.get(f"{BASE_URL}{path}", timeout=TIMEOUT)
    assert r.status_code < 500, f"{path} → {r.status_code}: {r.text[:400]}"
