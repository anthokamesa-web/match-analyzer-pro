"""Iter 57 — Backend endpoint smoke tests validating algo_hardening integration."""
import os
import datetime as dt
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")

TODAY = dt.datetime.utcnow().strftime("%Y-%m-%d")
YESTERDAY = (dt.datetime.utcnow() - dt.timedelta(days=1)).strftime("%Y-%m-%d")
TOMORROW = (dt.datetime.utcnow() + dt.timedelta(days=1)).strftime("%Y-%m-%d")


def _get(path, **kwargs):
    return requests.get(f"{BASE_URL}{path}", timeout=90, **kwargs)


def test_predictions_top15():
    r = _get("/api/predictions/top15")
    assert r.status_code == 200, f"Got {r.status_code}: {r.text[:400]}"
    data = r.json()
    assert isinstance(data, (list, dict))


@pytest.mark.parametrize("d", [TODAY, YESTERDAY, TOMORROW])
def test_schedule_day(d):
    r = _get(f"/api/schedule/day?date={d}")
    assert r.status_code == 200, f"date={d} got {r.status_code}: {r.text[:400]}"


@pytest.mark.parametrize("ptype", ["top20", "easywin", "x5"])
def test_picks_performance(ptype):
    r = _get(f"/api/picks/performance?type={ptype}")
    assert r.status_code == 200, f"type={ptype} got {r.status_code}: {r.text[:400]}"


def test_quantum_history_days():
    r = _get("/api/quantum/history/days")
    assert r.status_code == 200, r.text[:400]


def test_quantum_accuracy_stats():
    r = _get("/api/quantum/accuracy/stats")
    assert r.status_code == 200, r.text[:400]


def test_quantum_accuracy_track_record():
    r = _get("/api/quantum/accuracy/track_record")
    assert r.status_code == 200, r.text[:400]


def test_quantum_history_day_today():
    r = _get(f"/api/quantum/history/day?date={TODAY}")
    assert r.status_code == 200, r.text[:400]
    data = r.json()
    # Optional inspection of meta.hardening / data_quality / veto
    items = data if isinstance(data, list) else data.get("predictions") or data.get("items") or []
    for item in items[:5] if isinstance(items, list) else []:
        meta = item.get("meta") if isinstance(item, dict) else None
        if isinstance(meta, dict):
            # Just probe optional keys don't crash serialization
            _ = meta.get("hardening"), meta.get("data_quality"), meta.get("veto")


def test_gold_status_no_500():
    r = _get("/api/gold/status")
    assert r.status_code in (200, 401, 403), f"Got {r.status_code}: {r.text[:400]}"
