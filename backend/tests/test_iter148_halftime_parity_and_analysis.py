"""
Iter-148 — Halftime betslip ↔ Platform predictions PARITY + click-to-analyze
verification.

Coverage:
1. Algorithm parity: every halftime pick has adjusted==base, factors==1.0,
   rationale uses platform engine markers (P(, ctx-nudge, etc.).
2. Data parity: top pick's rationale string == predictions.markets HT market
   rationale string for the same fixture (no separate halftime pipeline).
3. Click-to-analyze: GET /api/predictions/{fid}/analysis returns 200 with
   all expected sections + data_provenance.sources mentions 'api-sports/'.
4. Resilient analysis fallback: static grep for the
   halftime_betslip_daily.find_one fallback inside get_match_analysis.
5. Iter-35 regression: shock-games tight-crop / flip-cutout RBAC,
   whatsapp endpoints, admin fixtures refresh, halftime week, history/day.
"""

import os
import re
import asyncio
import pytest
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

BASE_URL = os.environ["REACT_APP_BACKEND_URL"].rstrip("/") if os.environ.get(
    "REACT_APP_BACKEND_URL"
) else "https://match-analyzer-pro-30.preview.emergentagent.com"

# pytest will also pick this up from frontend .env if not exported
if "REACT_APP_BACKEND_URL" not in os.environ:
    # parse frontend/.env
    for line in open("/app/frontend/.env"):
        if line.startswith("REACT_APP_BACKEND_URL="):
            BASE_URL = line.split("=", 1)[1].strip().rstrip("/")
            break

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

REG_EMAIL = "testuser1@ndakubet.com"
REG_PASS = "strongpass123"
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"


# ----------------------- Fixtures -----------------------------------------

@pytest.fixture(scope="module")
def api():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def reg_token(api):
    r = api.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": REG_EMAIL, "password": REG_PASS},
    )
    assert r.status_code == 200, r.text
    j = r.json()
    return j.get("access_token") or j.get("token")


@pytest.fixture(scope="module")
def admin_token(api):
    r = api.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASS},
    )
    assert r.status_code == 200, r.text
    j = r.json()
    return j.get("access_token") or j.get("token")


@pytest.fixture(scope="module")
def slate(api):
    r = api.get(f"{BASE_URL}/api/halftime-betslip/today")
    assert r.status_code == 200, r.text
    return r.json()


# ----------------------- 1. Algorithm parity -------------------------------

PLATFORM_MARKERS = ("P(", "λ", "ctx-nudge", "Auto-shrunk", "calibration")


def test_halftime_today_returns_picks(slate):
    picks = slate.get("picks", [])
    assert len(picks) > 0, "Halftime today returned zero picks"


def test_halftime_algorithm_parity_every_pick(slate):
    picks = slate["picks"]
    bad = []
    for it in picks:
        p = it["pick"]
        fid = it["fixture_id"]
        if p["adjusted_confidence"] != p["base_confidence"]:
            bad.append((fid, "adj!=base", p["adjusted_confidence"], p["base_confidence"]))
        if abs(p["league_factor"] - 1.0) > 1e-9:
            bad.append((fid, "lf!=1.0", p["league_factor"]))
        if abs(p["team_factor"] - 1.0) > 1e-9:
            bad.append((fid, "tf!=1.0", p["team_factor"]))
        rat = p.get("rationale") or ""
        if not isinstance(rat, str) or not rat.strip():
            bad.append((fid, "empty rationale"))
            continue
        if not any(m in rat for m in PLATFORM_MARKERS):
            bad.append((fid, "no platform marker", rat[:80]))
    assert not bad, f"Parity violations: {bad[:10]}"


def test_halftime_sorted_by_score_desc(slate):
    scores = [it["pick"]["score"] for it in slate["picks"]]
    assert scores == sorted(scores, reverse=True), "Picks not sorted by score desc"


# ----------------------- 2. Data parity (mongo) ----------------------------

def test_top_pick_rationale_matches_predictions_store(slate):
    top = slate["picks"][0]
    fid = top["fixture_id"]
    top_market = top["pick"]["market"]
    top_pred = top["pick"]["prediction"]
    top_rationale = top["pick"]["rationale"]

    cli = MongoClient(MONGO_URL)
    db = cli[DB_NAME]
    try:
        pred = db.predictions.find_one(
            {"fixture_id": int(fid)}, {"_id": 0, "markets": 1}
        )
        assert pred is not None, f"No predictions row for fixture {fid}"
        ht_markets = [
            m for m in pred.get("markets", [])
            if str(m.get("market_type", "")).upper().startswith("HT")
        ]
        assert ht_markets, f"No HT markets in predictions for {fid}"

        match = None
        for m in ht_markets:
            mt = m.get("market_type", "")
            pred_s = m.get("prediction", "")
            mt_norm = mt.replace("_", " ").upper().strip()
            top_norm = top_market.replace("_", " ").upper().strip()
            if mt_norm == top_norm and str(pred_s).strip().lower() == str(top_pred).strip().lower():
                match = m
                break
            tokens = top_norm.split()
            if len(tokens) > 1 and tokens[1] in mt_norm and str(pred_s).strip().lower() == str(top_pred).strip().lower():
                match = m
                break
        assert match is not None, (
            f"No matching HT market in store for {top_market}/{top_pred}; "
            f"available: {[(m.get('market_type'), m.get('prediction')) for m in ht_markets]}"
        )
        store_rationale = match.get("rationale") or ""
        assert store_rationale.strip() == top_rationale.strip(), (
            f"RATIONALE MISMATCH\nslate: {top_rationale!r}\nstore: {store_rationale!r}"
        )
    finally:
        cli.close()


# ----------------------- 3. Click-to-analyze -------------------------------

REQUIRED_SECTIONS = (
    "match_info",
    "head_to_head",
    "home_team_analysis",
    "away_team_analysis",
    "league_standings",
    "attack_defense_matchup",
    "data_provenance",
)


def test_click_to_analyze_top_pick(api, slate):
    fid = slate["picks"][0]["fixture_id"]
    r = api.get(f"{BASE_URL}/api/predictions/{fid}/analysis")
    assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
    d = r.json()
    missing = [k for k in REQUIRED_SECTIONS if k not in d]
    assert not missing, f"Missing sections: {missing}; got: {list(d.keys())}"
    sources = (d.get("data_provenance") or {}).get("sources") or []
    assert any("api-sports/" in str(s) for s in sources), (
        f"data_provenance.sources missing 'api-sports/' marker: {sources}"
    )


# ----------------------- 4. Resilient analysis fallback --------------------

def test_resilient_analysis_fallback_code_exists():
    src = open("/app/backend/server.py").read()
    # Locate get_match_analysis function and verify the fallback exists
    # inside it.
    m = re.search(
        r"async def get_match_analysis\(.*?\n(.*?)\n@api_router\.",
        src,
        re.DOTALL,
    )
    assert m, "get_match_analysis function not found"
    body = m.group(1)
    assert "halftime_betslip_daily.find_one" in body, (
        "Fallback to halftime_betslip_daily.find_one missing"
    )
    assert "picks.fixture_id" in body or "$elemMatch" in body, (
        "Fallback elemMatch lookup pattern missing"
    )


def test_resilient_analysis_returns_200_when_matches_doc_missing(api, slate):
    """
    Destructive-but-restored test: delete db.matches doc for the top pick,
    confirm /api/predictions/{fid}/analysis still returns 200 from the
    halftime_betslip_daily fallback, then restore the doc.
    """
    fid = slate["picks"][0]["fixture_id"]
    cli = MongoClient(MONGO_URL)
    db = cli[DB_NAME]
    try:
        # Find existing match doc (by stable fixture_id int OR string id).
        doc = db.matches.find_one({"fixture_id": int(fid)})
        if not doc:
            doc = db.matches.find_one({"id": str(fid)})
        if not doc:
            pytest.skip(f"No db.matches doc for {fid} — nothing to delete; "
                        f"fallback path already exercised in production.")

        # delete
        del_q = {"_id": doc["_id"]}
        db.matches.delete_one(del_q)
        try:
            r = api.get(f"{BASE_URL}/api/predictions/{fid}/analysis")
            assert r.status_code == 200, (
                f"Fallback failed: {r.status_code} {r.text[:300]}"
            )
            d = r.json()
            assert "match_info" in d
        finally:
            # restore
            doc.pop("_id", None)
            db.matches.insert_one(doc)
    finally:
        cli.close()


# ----------------------- 5. Iter-35 regression smoke -----------------------

def test_halftime_week(api):
    r = api.get(f"{BASE_URL}/api/halftime-betslip/week")
    assert r.status_code == 200, r.text
    assert "days" in r.json() or "slates" in r.json() or isinstance(r.json(), (list, dict))


def test_history_day(api):
    r = api.get(f"{BASE_URL}/api/history/day", params={"date": "2026-05-21"})
    assert r.status_code == 200, r.text


def test_whatsapp_status_anonymous(api):
    r = api.post(f"{BASE_URL}/api/whatsapp/status", json={"phone": "+254700000000"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert "subscribed" in j


def test_whatsapp_subscribe_unsubscribe(api):
    sub = api.post(
        f"{BASE_URL}/api/whatsapp/subscribe",
        json={"phone": "+254700000001", "consent": True},
    )
    assert sub.status_code in (200, 201), sub.text
    unsub = api.post(
        f"{BASE_URL}/api/whatsapp/unsubscribe",
        json={"phone": "+254700000001"},
    )
    assert unsub.status_code == 200, unsub.text


def test_admin_whatsapp_subscribers_rbac(api, reg_token, admin_token):
    # regular user → 403
    r_reg = api.get(
        f"{BASE_URL}/api/admin/whatsapp/subscribers",
        headers={"Authorization": f"Bearer {reg_token}"},
    )
    assert r_reg.status_code in (401, 403), r_reg.text
    # admin → 200
    r_adm = api.get(
        f"{BASE_URL}/api/admin/whatsapp/subscribers",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r_adm.status_code == 200, r_adm.text


def test_admin_fixtures_refresh_today_rbac(api, reg_token, admin_token):
    r_reg = api.post(
        f"{BASE_URL}/api/admin/fixtures/refresh-today",
        headers={"Authorization": f"Bearer {reg_token}"},
    )
    assert r_reg.status_code in (401, 403), r_reg.text
    # admin call is expensive — just assert it accepts the auth (200/202).
    r_adm = api.post(
        f"{BASE_URL}/api/admin/fixtures/refresh-today",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert r_adm.status_code in (200, 202), r_adm.text


def test_admin_shock_games_endpoints_rbac(api, reg_token):
    # We don't have a guaranteed cutout id at runtime; verify RBAC only:
    # regular user must get 401/403 (not 404) when calling tight-crop +
    # flip-cutout under a random id.
    r1 = api.post(
        f"{BASE_URL}/api/admin/shock-games/tight-crop-cutout/539",
        headers={"Authorization": f"Bearer {reg_token}"},
    )
    assert r1.status_code in (401, 403), r1.text
    r2 = api.post(
        f"{BASE_URL}/api/admin/shock-games/flip-cutout/539",
        headers={"Authorization": f"Bearer {reg_token}"},
    )
    assert r2.status_code in (401, 403), r2.text
