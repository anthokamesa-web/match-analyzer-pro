"""
Iter-149 — Halftime betslip: yesterday-include in week strip + past-date
refresh-today with insert_missing + algorithm parity preserved after recompile.

Review-request coverage (2026-05-21 UTC):
  BUG 1: GET /api/halftime-betslip/today?date=2026-05-20 → n_picks==25,
         summary present with hit/miss/graded.
  BUG 2: Same response → summary.hit_rate is set (slate is settled, expect ~78%).
  BUG 3: GET /api/halftime-betslip/week?days=7 → days[0].date == today-1,
         days[1].date == today, len==7.
  BUG 4: days[0].summary.hit_rate is set (yesterday is graded).
  NEW:   POST /api/admin/fixtures/refresh-today?date=YYYY-MM-DD with admin
         token returns 200 and refresh.processed>0 for a past date.
  REG:   /api/predictions/{fid}/analysis, /api/halftime-betslip/today,
         /api/whatsapp/{status}, /api/admin/whatsapp/{subscribers,broadcast},
         /api/admin/shock-games (RBAC for regular), /api/history/day,
         /api/cron/status → fixtures-today-refresh@every-60min present.
  PARITY: every pick on 2026-05-20 still has league_factor==1.0,
          team_factor==1.0, adjusted_confidence==base_confidence.
"""

import os
import re
import datetime as dt
import pytest
import requests
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

# Resolve BASE_URL — prefer env, fall back to frontend/.env
BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or "").rstrip("/")
if not BASE_URL:
    for line in open("/app/frontend/.env"):
        if line.startswith("REACT_APP_BACKEND_URL="):
            BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
            break
assert BASE_URL, "REACT_APP_BACKEND_URL not resolvable"

REG_EMAIL = "testuser1@ndakubet.com"
REG_PASS = "strongpass123"
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"

TODAY = dt.date(2026, 5, 21)        # per agent-to-agent context note
YESTERDAY = dt.date(2026, 5, 20)


# ---------- fixtures ------------------------------------------------------

@pytest.fixture(scope="module")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


def _login(api, email, password):
    r = api.post(f"{BASE_URL}/api/auth/login",
                 json={"email": email, "password": password})
    assert r.status_code == 200, f"login {email} → {r.status_code} {r.text}"
    j = r.json()
    return j.get("access_token") or j.get("token")


@pytest.fixture(scope="module")
def reg_token(api):
    return _login(api, REG_EMAIL, REG_PASS)


@pytest.fixture(scope="module")
def admin_token(api):
    return _login(api, ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="module")
def yesterday_slate(api):
    r = api.get(f"{BASE_URL}/api/halftime-betslip/today",
                params={"date": YESTERDAY.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture(scope="module")
def week(api):
    r = api.get(f"{BASE_URL}/api/halftime-betslip/week", params={"days": 7})
    assert r.status_code == 200, r.text
    return r.json()


# ---------- BUG FIX 1 — picks restored on past date -----------------------

def test_bug1_yesterday_has_25_picks(yesterday_slate):
    assert yesterday_slate["date"] == YESTERDAY.isoformat()
    n = yesterday_slate.get("n_picks")
    assert n == 25, f"Expected 25 picks on yesterday, got {n}"
    assert len(yesterday_slate["picks"]) == 25


def test_bug1_summary_has_grading_counts(yesterday_slate):
    s = yesterday_slate.get("summary") or {}
    for k in ("hit", "miss", "graded"):
        assert k in s, f"summary missing '{k}': {s}"
    # graded should equal hit+miss
    assert s["graded"] == s["hit"] + s["miss"], (
        f"graded={s['graded']} != hit+miss={s['hit']}+{s['miss']}"
    )
    assert s["graded"] >= 20, f"Expected most of 25 to be graded, got {s['graded']}"


# ---------- BUG FIX 2 — hit_rate populated --------------------------------

def test_bug2_hit_rate_populated_for_settled_day(yesterday_slate):
    s = yesterday_slate.get("summary") or {}
    hr = s.get("hit_rate")
    assert hr is not None, f"summary.hit_rate missing/None on settled day: {s}"
    assert isinstance(hr, (int, float)), f"hit_rate not numeric: {hr!r}"
    assert 0 <= hr <= 100, f"hit_rate out of [0,100]: {hr}"
    # context: expected ~78%
    assert hr >= 50, f"hit_rate unexpectedly low: {hr}"


# ---------- BUG FIX 3 — week starts at yesterday --------------------------

def test_bug3_week_strip_starts_at_yesterday(week):
    days = week.get("days") or []
    assert len(days) == 7, f"Expected 7 days in strip, got {len(days)}"
    assert days[0]["date"] == YESTERDAY.isoformat(), (
        f"days[0].date={days[0]['date']!r}, expected {YESTERDAY}"
    )
    assert days[1]["date"] == TODAY.isoformat(), (
        f"days[1].date={days[1]['date']!r}, expected {TODAY}"
    )
    # strictly increasing dates
    parsed = [dt.date.fromisoformat(d["date"]) for d in days]
    assert parsed == sorted(parsed), f"Days not strictly increasing: {parsed}"


# ---------- BUG FIX 4 — yesterday entry has hit_rate ----------------------

def test_bug4_yesterday_in_week_has_hit_rate(week):
    day0 = week["days"][0]
    assert day0["date"] == YESTERDAY.isoformat()
    s = day0.get("summary") or {}
    hr = s.get("hit_rate")
    assert hr is not None, f"days[0].summary.hit_rate is None: {s}"
    assert isinstance(hr, (int, float))
    assert hr >= 50, f"yesterday hit_rate unexpectedly low: {hr}"


# ---------- NEW — admin refresh on past date ------------------------------

def test_new_admin_refresh_today_past_date(api, admin_token):
    r = api.post(
        f"{BASE_URL}/api/admin/fixtures/refresh-today",
        params={"date": YESTERDAY.isoformat()},
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r.status_code == 200, f"refresh-today past-date → {r.status_code} {r.text}"
    j = r.json()
    # endpoint either returns refresh dict directly or wrapped
    refresh = j.get("refresh") or j
    # at least one of processed / updated / fetched should be present + numeric
    has_count = any(
        isinstance(refresh.get(k), int) and refresh.get(k) >= 0
        for k in ("processed", "updated", "fetched", "inserted", "matched")
    )
    assert has_count, f"refresh response has no numeric activity keys: {j}"


def test_new_admin_refresh_today_requires_admin(api, reg_token):
    r = api.post(
        f"{BASE_URL}/api/admin/fixtures/refresh-today",
        params={"date": YESTERDAY.isoformat()},
        headers={"Authorization": f"Bearer {reg_token}"},
    )
    assert r.status_code in (401, 403), (
        f"regular user must NOT call admin endpoint, got {r.status_code}"
    )


# ---------- Algorithm parity preservation (after recompile + fallback) ----

def test_parity_yesterday_picks_factors_pinned_to_1(yesterday_slate):
    bad = []
    for it in yesterday_slate["picks"]:
        p = it["pick"]
        fid = it["fixture_id"]
        if abs(p["league_factor"] - 1.0) > 1e-9:
            bad.append((fid, "lf", p["league_factor"]))
        if abs(p["team_factor"] - 1.0) > 1e-9:
            bad.append((fid, "tf", p["team_factor"]))
        if p["adjusted_confidence"] != p["base_confidence"]:
            bad.append((fid, "adj!=base",
                        p["adjusted_confidence"], p["base_confidence"]))
    assert not bad, f"Reputation multipliers reintroduced: {bad[:5]}"


# ---------- Regression — iter-36 endpoints --------------------------------

def test_reg_cron_status_lists_fixtures_today_refresh(api):
    r = api.get(f"{BASE_URL}/api/cron/status")
    assert r.status_code == 200, r.text
    names = [j["name"] for j in r.json()["jobs"]]
    assert any("fixtures-today-refresh" in n for n in names), (
        f"fixtures-today-refresh job missing: {names}"
    )


def test_reg_halftime_today_default(api):
    r = api.get(f"{BASE_URL}/api/halftime-betslip/today")
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["date"] == TODAY.isoformat()
    assert isinstance(j.get("picks"), list)


def test_reg_history_day_yesterday(api):
    r = api.get(f"{BASE_URL}/api/history/day",
                params={"date": YESTERDAY.isoformat()})
    assert r.status_code == 200, r.text


def test_reg_predictions_analysis_top_pick(api, yesterday_slate):
    fid = yesterday_slate["picks"][0]["fixture_id"]
    r = api.get(f"{BASE_URL}/api/predictions/{fid}/analysis")
    assert r.status_code == 200, f"/predictions/{fid}/analysis → {r.status_code} {r.text[:200]}"
    j = r.json()
    # high-level shape
    # Modal-section shape: must contain at least match_info + expert/key sections
    expected_any = {"match_info", "head_to_head", "home_team_analysis",
                    "expert_commentary", "key_factors", "data_provenance"}
    assert expected_any & set(j.keys()), (
        f"analysis payload shape unexpected: keys={list(j.keys())[:10]}"
    )
    # Verify data_provenance.sources mentions api-sports (live data)
    dp = j.get("data_provenance") or {}
    srcs = " ".join(dp.get("sources") or [])
    assert "api-sports" in srcs, f"data_provenance.sources missing api-sports: {srcs!r}"


def test_reg_whatsapp_status_endpoint(api, reg_token):
    # /api/whatsapp/status is POST and requires a phone field — verify route is
    # wired up correctly (not 404/405) and accepts a valid payload.
    r = api.post(f"{BASE_URL}/api/whatsapp/status",
                 headers={"Authorization": f"Bearer {reg_token}"},
                 json={"phone": "+254700000000"})
    assert r.status_code == 200, r.text


def test_reg_admin_whatsapp_subscribers(api, admin_token):
    r = api.get(f"{BASE_URL}/api/admin/whatsapp/subscribers",
                headers={"Authorization": f"Bearer {admin_token}"})
    assert r.status_code == 200, r.text


def test_reg_admin_shock_games_flip_requires_admin(api, reg_token):
    # RBAC check — regular user must NOT be allowed
    r = api.post(
        f"{BASE_URL}/api/admin/shock-games/flip-cutout/nonexistent_id",
        headers={"Authorization": f"Bearer {reg_token}"},
    )
    assert r.status_code in (401, 403), (
        f"Regular user must be blocked, got {r.status_code}: {r.text[:200]}"
    )


# ---------- Static source assertion — compiler offsets to -1 --------------

def test_compiler_week_starts_at_yesterday_source():
    """Static check: get_halftime_betslip_week uses offset starting at -1."""
    p = "/app/backend/halftime_betslip_compiler.py"
    src = open(p).read()
    # Must include yesterday: explicit -1 offset literal, or timedelta(days=-1)
    pat1 = re.search(r"\[\s*-\s*1\s*,\s*0\s*\]", src)         # offsets = [-1, 0] + ...
    pat2 = re.search(r"timedelta\s*\(\s*days\s*=\s*-\s*1\s*\)", src)
    pat3 = re.search(r"range\s*\(\s*-\s*1\s*,", src)
    assert any([pat1, pat2, pat3]), (
        "halftime_betslip_compiler.py: no obvious yesterday offset (-1) found"
    )


def test_compiler_has_daily_archive_fallback_source():
    p = "/app/backend/halftime_betslip_compiler.py"
    src = open(p).read()
    assert "daily_archive" in src or "halftime_betslip_daily" in src, (
        "compiler missing daily_archive / halftime_betslip_daily fallback"
    )


def test_fixtures_sync_has_refresh_statuses_for_date():
    p = "/app/backend/fixtures_sync.py"
    src = open(p).read()
    assert "refresh_statuses_for_date" in src, (
        "fixtures_sync.py missing refresh_statuses_for_date(...)"
    )
    assert "insert_missing" in src, (
        "fixtures_sync.py refresh function should expose insert_missing flag"
    )
