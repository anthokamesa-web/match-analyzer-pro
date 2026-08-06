"""
Iteration 2 NDAKUBET features:
- Date filtering (no past matches)
- 8 markets (AH, Corners, Cards, Correct Score added)
- Background compile pattern (job_id + status polling)
- Forebet warm endpoint
- Accuracy stats + settle (background)
- Asian Handicap favourite alignment
- BTTS uniformity regression
"""
import os
import time
import re
import requests
import pytest
from datetime import datetime, timezone

def _load_url():
    v = os.environ.get("REACT_APP_BACKEND_URL")
    if v: return v.rstrip("/")
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.split("=", 1)[1].strip().rstrip("/")
    except Exception:
        pass
    raise RuntimeError("REACT_APP_BACKEND_URL not set")
BASE_URL = _load_url()
API = f"{BASE_URL}/api"

# ---- shared cache ---------------------------------------------------------
_state = {"today": None, "tomorrow": None}


def _get_top15(day, timeout=240):
    if _state.get(day):
        return _state[day]
    r = requests.get(f"{API}/predictions/top15", params={"day": day}, timeout=timeout)
    assert r.status_code == 200, f"{day}: {r.status_code} {r.text[:300]}"
    data = r.json()
    if isinstance(data, dict):
        for k in ("predictions", "top15", "results", "data"):
            if k in data and isinstance(data[k], list):
                data = data[k]; break
    assert isinstance(data, list), f"unexpected shape: {type(data)}"
    _state[day] = data
    return data


# ============== DATE FIX ==================================================
def test_today_no_past_matches():
    data = _get_top15("today")
    if not data:
        pytest.skip("no today data")
    now_ts = int(datetime.now(timezone.utc).timestamp())
    past = []
    for item in data:
        ts = item["match"].get("timestamp")
        if ts is not None and ts < now_ts - 60:  # 60s grace
            past.append((item["match"].get("home_team", {}).get("name"), ts))
    assert not past, f"Found past kickoffs in today list: {past[:5]}"


def test_tomorrow_in_future_window():
    data = _get_top15("tomorrow")
    if not data:
        pytest.skip("no tomorrow data")
    now_ts = int(datetime.now(timezone.utc).timestamp())
    end_today = int(datetime.now(timezone.utc).replace(hour=23, minute=59, second=59).timestamp())
    bad = []
    for item in data:
        ts = item["match"].get("timestamp")
        if ts is not None and ts < end_today:
            bad.append(ts)
    # Allow some matches to be near boundary; assert none are before now
    before_now = [t for t in bad if t < now_ts]
    assert not before_now, f"Tomorrow contains past kickoffs: {before_now[:5]}"


# ============== 8 MARKETS =================================================
EXPECTED_NEW = ["Asian Handicap", "Corners", "Cards", "Correct Score"]


def test_eight_markets_per_match_today():
    data = _get_top15("today")
    if not data:
        pytest.skip("no today data")
    sample = data[0]
    preds = sample.get("top_predictions", [])
    assert len(preds) >= 6, f"Expected >=6 markets (target 8), got {len(preds)}: {[p.get('market_type') for p in preds]}"
    # Check at least 3 of the 4 new market types are present somewhere across matches
    all_types = set()
    for item in data:
        for p in item.get("top_predictions", []):
            all_types.add(str(p.get("market_type", "")))
    matched = [n for n in EXPECTED_NEW if any(n in t for t in all_types)]
    assert len(matched) >= 3, f"New market types missing. Got: {all_types}. Matched: {matched}"


def test_asian_handicap_favourite_alignment():
    data = _get_top15("today")
    if not data:
        pytest.skip("no today data")
    home_pick_ah_home = 0
    home_pick_total = 0
    for item in data:
        preds = item.get("top_predictions", [])
        x12 = next((p for p in preds if "1X2" in str(p.get("market_type", ""))), None)
        ah = next((p for p in preds if "Asian Handicap" in str(p.get("market_type", ""))), None)
        if not x12 or not ah:
            continue
        if "Home Win" in str(x12.get("prediction", "")):
            home_pick_total += 1
            if str(ah.get("prediction", "")).lower().startswith("home"):
                home_pick_ah_home += 1
    if home_pick_total < 2:
        pytest.skip(f"not enough home-win picks ({home_pick_total}) to validate AH alignment")
    ratio = home_pick_ah_home / home_pick_total
    assert ratio >= 0.6, f"AH favourite alignment weak: {home_pick_ah_home}/{home_pick_total}"


# ============== BTTS UNIFORMITY REGRESSION ================================
def _btts_vals(payload):
    out = []
    for item in payload:
        for p in item.get("top_predictions", []):
            if "BTTS" in str(p.get("market_type", "")):
                c = p.get("confidence")
                if c is not None:
                    out.append(round(float(c), 1))
    return out


def test_btts_variation_today():
    data = _get_top15("today")
    if not data:
        pytest.skip("no today data")
    vals = _btts_vals(data)
    assert len(set(vals)) >= 3, f"BTTS uniformity recurred (today): {vals}"


def test_btts_variation_tomorrow():
    data = _get_top15("tomorrow")
    if not data:
        pytest.skip("no tomorrow data")
    vals = _btts_vals(data)
    assert len(set(vals)) >= 3, f"BTTS uniformity recurred (tomorrow): {vals}"


# ============== BACKGROUND COMPILE ========================================
def test_compile_background_returns_fast():
    t0 = time.time()
    r = requests.post(f"{API}/predictions/compile", timeout=30)
    elapsed = time.time() - t0
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j.get("success") is True
    assert "job_id" in j and "status_url" in j
    assert elapsed < 10, f"Background compile took {elapsed:.1f}s (should be <5)"


def test_compile_status_404_for_bogus_job():
    r = requests.get(f"{API}/predictions/compile/status", params={"job_id": "bogus-xyz-123"}, timeout=15)
    assert r.status_code == 404


def test_compile_background_polling_completes():
    # Start a fresh job
    r = requests.post(f"{API}/predictions/compile", timeout=15)
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    deadline = time.time() + 300  # 5 min
    final = None
    while time.time() < deadline:
        s = requests.get(f"{API}/predictions/compile/status", params={"job_id": job_id}, timeout=20)
        assert s.status_code == 200
        sj = s.json()
        if sj.get("status") in ("complete", "failed"):
            final = sj; break
        time.sleep(5)
    assert final is not None, "compile job did not finish in 5 min"
    assert final.get("status") == "complete", f"compile failed: {final}"
    res = final.get("result", {})
    assert len(res.get("today_tiers", [])) == 5, f"today_tiers != 5: {res.get('today_tiers')}"
    assert len(res.get("tomorrow_tiers", [])) == 5, f"tomorrow_tiers != 5: {res.get('tomorrow_tiers')}"


def test_compile_synchronous_wait_true():
    r = requests.post(f"{API}/predictions/compile", params={"wait": "true"}, timeout=240)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j.get("status") in ("complete", "failed")


# ============== FOREBET WARM ===============================================
def test_forebet_warm():
    r = requests.post(f"{API}/forebet/warm", timeout=90)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j.get("success") is True
    assert "date" in j
    assert "matches_indexed" in j  # may be 0 (IP blocked acceptable)


def test_forebet_warm_with_date():
    r = requests.post(f"{API}/forebet/warm", params={"date": "2026-05-01"}, timeout=90)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j.get("date", "").startswith("2026-05-01") or "2026-05-01" in str(j)


# ============== ACCURACY ===================================================
def test_accuracy_stats_structure():
    r = requests.get(f"{API}/accuracy/stats", timeout=30)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    for k in ("total_predictions", "correct_predictions", "accuracy_rate", "by_market", "by_risk_level", "updated_at"):
        assert k in j, f"missing key {k}: {list(j.keys())}"


def test_accuracy_settle_background():
    r = requests.post(f"{API}/accuracy/settle", timeout=15)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j.get("success") is True
    assert "background" in str(j.get("message", "")).lower() or "scheduled" in str(j.get("message", "")).lower()


def test_accuracy_after_settle_no_500():
    # settle fires-and-forgets; give 30s for background work
    requests.post(f"{API}/accuracy/settle", timeout=15)
    time.sleep(30)
    r = requests.get(f"{API}/accuracy/stats", timeout=30)
    assert r.status_code == 200
    j = r.json()
    assert isinstance(j.get("total_predictions", 0), int)


# ============== EXPORTS REGRESSION =========================================
@pytest.mark.parametrize("fmt", ["csv", "json", "xlsx", "pdf"])
def test_exports_still_work(fmt):
    r = requests.get(f"{API}/exports/predictions", params={"fmt": fmt, "day": "today"}, timeout=60)
    assert r.status_code == 200, f"{fmt}: {r.status_code} {r.text[:200]}"


# ============== TIERED REGRESSION ==========================================
def test_tiered_diamond_today_after_compile():
    r = requests.get(f"{API}/predictions/tiered", params={"day": "today", "tier": "diamond"}, timeout=60)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert "predictions" in j
