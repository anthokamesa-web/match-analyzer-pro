"""Iter 56 backend endpoint regression tests — verify scope_form integration does not break existing endpoints."""
import os
import datetime
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # Fall back to frontend/.env
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
    except Exception:
        pass

TODAY = datetime.datetime.utcnow().date()
YESTERDAY = TODAY - datetime.timedelta(days=1)
TOMORROW = TODAY + datetime.timedelta(days=1)


@pytest.fixture(scope="module")
def sess():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _ok(resp, allowed=(200,)):
    assert resp.status_code in allowed, f"{resp.request.method} {resp.request.url} -> {resp.status_code}: {resp.text[:400]}"


# ---- predictions / schedule ----

def test_predictions_top15(sess):
    r = sess.get(f"{BASE_URL}/api/predictions/top15", timeout=60)
    _ok(r)
    data = r.json()
    assert isinstance(data, (list, dict))


@pytest.mark.parametrize("d", [TODAY, YESTERDAY, TOMORROW])
def test_schedule_day(sess, d):
    r = sess.get(f"{BASE_URL}/api/schedule/day", params={"date": d.isoformat()}, timeout=60)
    _ok(r)


# ---- picks/performance ----

@pytest.mark.parametrize("t", ["top20", "easywin", "x5"])
def test_picks_performance(sess, t):
    r = sess.get(f"{BASE_URL}/api/picks/performance", params={"type": t}, timeout=60)
    _ok(r)


# ---- quantum ----

def test_quantum_history_days(sess):
    r = sess.get(f"{BASE_URL}/api/quantum/history/days", timeout=60)
    _ok(r)


def test_quantum_accuracy_stats(sess):
    r = sess.get(f"{BASE_URL}/api/quantum/accuracy/stats", timeout=60)
    _ok(r)


def test_quantum_accuracy_track_record(sess):
    r = sess.get(f"{BASE_URL}/api/quantum/accuracy/track_record", timeout=60)
    _ok(r)


def test_quantum_history_day(sess):
    r = sess.get(f"{BASE_URL}/api/quantum/history/day", params={"date": TODAY.isoformat()}, timeout=60)
    _ok(r)
    data = r.json()
    # Look for scope_form key if any predictions returned
    preds = data if isinstance(data, list) else data.get("predictions") or data.get("items") or []
    found_scope = False
    for p in preds if isinstance(preds, list) else []:
        meta = (p or {}).get("meta") or {}
        if "scope_form" in meta:
            found_scope = True
            sf = meta["scope_form"]
            assert isinstance(sf, dict)
            break
    print(f"[quantum/history/day] scope_form key seen in payload: {found_scope}")


# ---- gold status (gated) ----

def test_gold_status(sess):
    r = sess.get(f"{BASE_URL}/api/gold/status", timeout=60)
    assert r.status_code in (200, 401, 403), f"{r.status_code}: {r.text[:400]}"
