"""
NDAKUBET backend tests - covers fixtures sync, top15, BTTS uniformity fix,
tiered compile, exports (CSV/JSON/XLSX/PDF), big-leagues, cache, and ObjectId leak.
"""
import os
import json
import re
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

# ---- session-scoped state ---------------------------------------------------
state = {"today_top15": None, "tomorrow_top15": None, "match_id": None}


# ---- health -----------------------------------------------------------------
def test_health_root():
    r = requests.get(f"{API}/", timeout=15)
    assert r.status_code == 200
    j = r.json()
    assert "message" in j


# ---- fixtures sync & status -------------------------------------------------
def test_fixtures_status_has_data():
    r = requests.get(f"{API}/fixtures/status", timeout=20)
    assert r.status_code == 200
    j = r.json()
    assert {"today", "tomorrow", "total"}.issubset(j.keys())
    assert j["total"] > 0, f"No fixtures synced yet: {j}"


def test_fixtures_sync_endpoint():
    r = requests.post(f"{API}/fixtures/sync", timeout=120)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    # Be tolerant of key naming
    assert any(k in j for k in ("today_fetched", "today", "inserted", "success"))


# ---- top15 today/tomorrow ---------------------------------------------------
def _fetch_top15(day, timeout):
    r = requests.get(f"{API}/predictions/top15", params={"day": day}, timeout=timeout)
    assert r.status_code == 200, f"{day}: {r.status_code} {r.text[:300]}"
    data = r.json()
    # accept either list or dict-with-list
    if isinstance(data, dict):
        for k in ("predictions", "top15", "results", "data"):
            if k in data and isinstance(data[k], list):
                data = data[k]
                break
    assert isinstance(data, list), f"{day}: unexpected shape: {type(data)}"
    assert len(data) > 0, f"{day}: empty list"
    sample = data[0]
    assert "match" in sample and "top_predictions" in sample, f"missing keys: {list(sample.keys())}"
    markets = " | ".join(str(p.get("market_type", p.get("market", ""))) for p in sample["top_predictions"])
    # Must include the 4 expected markets (substring match - field is `market_type` like "1X2 Match Result")
    for needle in ("1X2", "DNB", "Double Chance", "BTTS"):
        assert needle in markets, f"{day}: missing market {needle}; got {markets}"
    return data


def test_top15_today():
    data = _fetch_top15("today", timeout=120)
    state["today_top15"] = data
    # capture a match_id for downstream tests
    mid = data[0]["match"].get("match_id") or data[0]["match"].get("id")
    state["match_id"] = mid


def test_top15_tomorrow():
    # Cold start can be slow; allow up to 240s and one retry
    last_err = None
    for attempt in range(2):
        try:
            data = _fetch_top15("tomorrow", timeout=240)
            state["tomorrow_top15"] = data
            return
        except Exception as e:
            last_err = e
    raise last_err


# ---- BTTS UNIFORMITY FIX (highest priority) ---------------------------------
def _btts_confidences(payload):
    vals = []
    for item in payload:
        for p in item.get("top_predictions", []):
            mt = str(p.get("market_type", p.get("market", "")))
            if "BTTS" in mt:
                c = p.get("confidence")
                if c is not None:
                    vals.append(round(float(c), 1))
    return vals


def test_btts_uniformity_fix_today():
    data = state["today_top15"] or _fetch_top15("today", 120)
    vals = _btts_confidences(data)
    assert len(vals) >= 2, f"not enough BTTS rows: {vals}"
    distinct = set(vals)
    assert len(distinct) >= 2, f"BTTS uniformity bug recurred (today): all={vals}"


def test_btts_uniformity_fix_tomorrow():
    data = state["tomorrow_top15"] or _fetch_top15("tomorrow", 180)
    vals = _btts_confidences(data)
    assert len(vals) >= 2, f"not enough BTTS rows: {vals}"
    distinct = set(vals)
    assert len(distinct) >= 2, f"BTTS uniformity bug recurred (tomorrow): all={vals}"


# ---- compile + tiered -------------------------------------------------------
def test_predictions_compile():
    r = requests.post(f"{API}/predictions/compile", timeout=240)
    assert r.status_code == 200, r.text[:400]
    j = r.json()
    assert j.get("success") is True, j
    results = j.get("results") or j
    # Just ensure today_tiers/tomorrow_tiers exist somewhere
    flat = json.dumps(results).lower()
    assert "diamond" in flat and "bronze" in flat


@pytest.mark.parametrize("day", ["today", "tomorrow"])
@pytest.mark.parametrize("tier", ["diamond", "platinum", "gold", "silver", "bronze"])
def test_tiered_endpoint(day, tier):
    r = requests.get(f"{API}/predictions/tiered", params={"day": day, "tier": tier}, timeout=60)
    assert r.status_code == 200, f"{day}/{tier}: {r.status_code} {r.text[:200]}"
    j = r.json()
    assert j.get("tier", "").lower() == tier
    assert j.get("day", "").lower() == day
    assert "predictions" in j and isinstance(j["predictions"], list)
    assert "stats" in j


# ---- exports ----------------------------------------------------------------
def test_export_csv():
    r = requests.get(f"{API}/exports/predictions", params={"fmt": "csv", "day": "today"}, timeout=60)
    assert r.status_code == 200, r.text[:200]
    assert "attachment" in r.headers.get("Content-Disposition", "").lower()
    text = r.text
    expected_header = "date,league,country,home_team,away_team,market,prediction,confidence,risk,odds,edge_pct,rationale"
    assert text.splitlines()[0].strip() == expected_header, f"header mismatch: {text.splitlines()[0]}"


def test_export_json():
    r = requests.get(f"{API}/exports/predictions", params={"fmt": "json", "day": "today"}, timeout=60)
    assert r.status_code == 200
    j = r.json()
    assert "generated_at" in j and "count" in j and "predictions" in j


def test_export_xlsx():
    r = requests.get(f"{API}/exports/predictions", params={"fmt": "xlsx", "day": "today"}, timeout=60)
    assert r.status_code == 200
    assert r.content[:4] == b"PK\x03\x04", f"not xlsx zip: {r.content[:8]}"
    assert len(r.content) > 1024


def test_export_pdf():
    r = requests.get(f"{API}/exports/predictions", params={"fmt": "pdf", "day": "today"}, timeout=60)
    assert r.status_code == 200
    assert r.content.startswith(b"%PDF-1"), f"not pdf: {r.content[:8]}"
    assert len(r.content) > 1024


def test_export_csv_diamond_tier():
    r = requests.get(f"{API}/exports/predictions",
                     params={"fmt": "csv", "day": "today", "tier": "diamond"}, timeout=60)
    assert r.status_code == 200
    assert r.text.splitlines()[0].startswith("date,league,country")


def test_export_invalid_fmt():
    r = requests.get(f"{API}/exports/predictions", params={"fmt": "xxx", "day": "today"}, timeout=30)
    assert r.status_code == 400


# ---- big leagues ------------------------------------------------------------
def test_big_leagues_predictions():
    r = requests.get(f"{API}/big-leagues/predictions", params={"day": "today"}, timeout=60)
    assert r.status_code == 200
    j = r.json()
    assert "day" in j and "predictions" in j and "european_status" in j


def test_big_leagues_status():
    r = requests.get(f"{API}/big-leagues/status", timeout=20)
    assert r.status_code == 200
    j = r.json()
    assert "status" in j and "matches_available" in j


# ---- cache ------------------------------------------------------------------
def test_cache_status():
    r = requests.get(f"{API}/cache/status", timeout=20)
    assert r.status_code == 200


def test_cache_sync_24h():
    r = requests.post(f"{API}/cache/sync_24h", timeout=180)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    assert j.get("success") is True or "total_records" in j


# ---- match-level endpoints --------------------------------------------------
def test_predictions_for_match():
    mid = state.get("match_id")
    if not mid:
        pytest.skip("no match_id captured")
    r = requests.get(f"{API}/predictions/{mid}", timeout=60)
    assert r.status_code == 200, r.text[:200]
    j = r.json()
    assert "match" in j and "predictions" in j


def test_match_analysis():
    mid = state.get("match_id")
    if not mid:
        pytest.skip("no match_id captured")
    r = requests.get(f"{API}/predictions/{mid}/analysis", timeout=60)
    assert r.status_code == 200, r.text[:200]
    # No ObjectId leak
    assert '"_id"' not in r.text


# ---- ObjectId leak check ----------------------------------------------------
def test_no_objectid_leak():
    # walk through a few key endpoints
    endpoints = [
        f"{API}/predictions/top15?day=today",
        f"{API}/predictions/tiered?day=today&tier=diamond",
        f"{API}/big-leagues/predictions?day=today",
        f"{API}/exports/predictions?fmt=json&day=today",
    ]
    leaks = []
    for url in endpoints:
        r = requests.get(url, timeout=120)
        if r.status_code == 200 and '"_id"' in r.text:
            leaks.append(url)
    assert not leaks, f"ObjectId leaks at: {leaks}"
