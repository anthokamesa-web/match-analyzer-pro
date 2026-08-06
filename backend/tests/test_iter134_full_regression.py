"""
Iter 134 → 134e full regression suite
Covers:
- 134:  context nudges in /api/predictions/top15
- 134b: Aiscore/API-Sports league pressure
- 134c: halftime ObjectId fix, log hygiene
- 134d: /api/admin/nudge-ab/stats
- 134e: multi-sponsor CRUD, beacons, UTM redirect, public sponsors[] + legacy sponsor
- Regression: previously passing endpoints
"""
import os
import re
import asyncio
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"


@pytest.fixture(scope="session")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ADMIN_EMAIL, "password": ADMIN_PASS}, timeout=15)
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


@pytest.fixture(scope="session")
def user_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": USER_EMAIL, "password": USER_PASS}, timeout=15)
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


@pytest.fixture(scope="session")
def admin_hdr(admin_token):
    return {"Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"}


@pytest.fixture(scope="session")
def user_hdr(user_token):
    return {"Authorization": f"Bearer {user_token}", "Content-Type": "application/json"}


# =========================================================
# Iter 134 — context nudges in top15
# =========================================================
class TestContextNudges:
    def test_top15_tomorrow_has_nudge_tags(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15?day=tomorrow", timeout=60)
        assert r.status_code == 200
        data = r.json()
        preds = data if isinstance(data, list) else data.get("predictions", [])
        if not preds:
            # try today
            r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=60)
            preds = r.json() if isinstance(r.json(), list) else r.json().get("predictions", [])
        if not preds:
            pytest.skip("No predictions available")
        # count markets with ctx-nudge tag
        total = 0
        nudged = 0
        nudge_pp_values = []
        non_nudgeable_violations = []
        for p in preds:
            for m in p.get("top_predictions", []) or p.get("markets", []):
                total += 1
                rationale = (m.get("rationale") or "")
                match = re.search(r"\[([↑↓])(\d+(?:\.\d+)?)pp ctx-nudge", rationale)
                if match:
                    nudged += 1
                    pp = float(match.group(2))
                    nudge_pp_values.append(pp)
                    if "correct score" in (m.get("market") or "").lower() or "card" in (m.get("market") or "").lower():
                        non_nudgeable_violations.append(m.get("market"))
        assert total > 0
        pct = nudged / total * 100
        print(f"\nNudge coverage: {nudged}/{total} = {pct:.1f}%")
        assert pct >= 50, f"Only {pct:.1f}% nudged (<50%)"
        if nudge_pp_values:
            assert max(nudge_pp_values) <= 6.0, f"Nudge exceeds ±6pp cap: {max(nudge_pp_values)}"
        assert not non_nudgeable_violations, f"Correct Score / Cards got nudged: {non_nudgeable_violations}"


# =========================================================
# Iter 134b — Aiscore/API-Sports league pressure
# =========================================================
class TestLeaguePressure:
    def test_real_madrid_vs_real_oviedo(self):
        import sys
        sys.path.insert(0, "/app/backend")
        from dotenv import load_dotenv
        load_dotenv("/app/backend/.env", override=False)
        from aiscore_data_provider import AiscoreDataProvider
        from motor.motor_asyncio import AsyncIOMotorClient

        async def run():
            mongo_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
            db_name = os.environ.get("DB_NAME", "ndakubet_db")
            client = AsyncIOMotorClient(mongo_url)
            db = client[db_name]
            await db.aiscore_cache.delete_one({"key": "la liga"})
            provider = AiscoreDataProvider(db)
            rm = await provider.get_league_pressure("Real Madrid", "La Liga")
            ov = await provider.get_league_pressure("Real Oviedo", "La Liga")
            client.close()
            return rm, ov

        rm, ov = asyncio.run(run())
        print(f"\nReal Madrid: {rm}")
        print(f"Real Oviedo: {ov}")
        # schema
        required = {"score", "position", "points", "played", "games_remaining",
                    "form_string", "near_relegation", "in_european_chase"}
        assert required.issubset(rm.keys()), f"Missing keys RM: {required - set(rm.keys())}"
        assert required.issubset(ov.keys()), f"Missing keys OV: {required - set(ov.keys())}"
        # business
        assert ov["near_relegation"] is True, f"Oviedo near_relegation should be True, got {ov}"
        assert ov["score"] >= rm["score"], f"Oviedo score {ov['score']} should be >= RM {rm['score']}"


# =========================================================
# Iter 134c — halftime endpoint
# =========================================================
class TestHalftime:
    def test_halftime_returns_200(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=30)
        preds = r.json() if isinstance(r.json(), list) else r.json().get("predictions", [])
        if not preds:
            r = requests.get(f"{BASE_URL}/api/predictions/top15?day=tomorrow", timeout=30)
            preds = r.json() if isinstance(r.json(), list) else r.json().get("predictions", [])
        if not preds:
            pytest.skip("No predictions")
        fid = preds[0].get("match", {}).get("fixture_id") or preds[0].get("fixture_id")
        assert fid, "no fixture_id"
        r = requests.get(f"{BASE_URL}/api/halftime/{fid}", timeout=30)
        assert r.status_code == 200, f"halftime/{fid} -> {r.status_code}: {r.text[:200]}"


# =========================================================
# Iter 134c — log hygiene
# =========================================================
class TestLogHygiene:
    def test_no_api_request_failed_200_warn(self):
        try:
            with open("/var/log/supervisor/backend.err.log") as f:
                tail = f.readlines()[-2000:]
        except Exception:
            pytest.skip("Cannot read backend logs")
        offenders = [ln for ln in tail if "API request failed: 200" in ln and ("WARN" in ln or "WARNING" in ln)]
        assert not offenders, f"Found {len(offenders)} WARN 'API request failed: 200' lines"


# =========================================================
# Iter 134d — Nudge A/B stats endpoint
# =========================================================
class TestNudgeABStats:
    def test_non_admin_403(self, user_hdr):
        r = requests.get(f"{BASE_URL}/api/admin/nudge-ab/stats?days=30", headers=user_hdr, timeout=15)
        assert r.status_code == 403, f"non-admin should get 403, got {r.status_code}"

    def test_admin_payload(self, admin_hdr):
        r = requests.get(f"{BASE_URL}/api/admin/nudge-ab/stats?days=30", headers=admin_hdr, timeout=15)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "by_bucket" in data
        assert "overall" in data
        buckets = data["by_bucket"]
        for b in ("up", "down", "unchanged", "missing"):
            assert b in buckets, f"missing bucket {b}"
            for k in ("total", "hits", "hit_rate", "high_conf_hit_rate", "avg_nudge_pp", "by_market"):
                assert k in buckets[b], f"bucket {b} missing key {k}"
        overall = data["overall"]
        for k in ("nudged", "baseline_hit_rate", "lift_pp", "status", "note"):
            assert k in overall, f"overall missing key {k}"
        assert overall["status"] in ("warming_up", "ready")


# =========================================================
# Iter 134e — Multi-sponsor admin CRUD
# =========================================================
class TestSponsorCRUD:
    created_id = None

    def test_list_non_admin_403(self, user_hdr):
        r = requests.get(f"{BASE_URL}/api/admin/shock-games/sponsors", headers=user_hdr, timeout=15)
        assert r.status_code == 403

    def test_list_admin(self, admin_hdr):
        r = requests.get(f"{BASE_URL}/api/admin/shock-games/sponsors", headers=admin_hdr, timeout=15)
        assert r.status_code == 200
        data = r.json()
        assert "sponsors" in data and "count" in data
        # each sponsor has computed ctr
        for s in data["sponsors"]:
            assert "ctr" in s, f"sponsor {s.get('id')} missing ctr"

    def test_create_sponsor(self, admin_hdr):
        payload = {
            "name": "TEST_Sponsor_Regression",
            "tagline": "regression",
            "logo_url": "https://example.com/logo.png",
            "click_url": "https://example.com/landing?existing=keep",
            "weight": 5,
            "utm_source": "ndakubet",
            "utm_campaign": "shock_games",
            "active": True,
        }
        r = requests.post(f"{BASE_URL}/api/admin/shock-games/sponsors",
                          headers=admin_hdr, json=payload, timeout=15)
        assert r.status_code in (200, 201), r.text
        body = r.json()
        sid = body.get("id") or body.get("sponsor", {}).get("id")
        assert sid, f"no id in {body}"
        TestSponsorCRUD.created_id = sid

    def test_update_sponsor(self, admin_hdr):
        sid = TestSponsorCRUD.created_id
        assert sid
        # PUT requires full payload (full-resource replace semantics)
        full = {
            "name": "TEST_Sponsor_Regression",
            "tagline": "updated",
            "logo_url": "https://example.com/logo.png",
            "click_url": "https://example.com/landing?existing=keep",
            "weight": 9,
            "utm_source": "ndakubet",
            "utm_campaign": "shock_games",
            "active": True,
        }
        r = requests.put(f"{BASE_URL}/api/admin/shock-games/sponsors/{sid}",
                         headers=admin_hdr, json=full, timeout=15)
        assert r.status_code == 200, r.text
        # GET to verify
        r2 = requests.get(f"{BASE_URL}/api/admin/shock-games/sponsors", headers=admin_hdr, timeout=15)
        match = next((s for s in r2.json()["sponsors"] if s["id"] == sid), None)
        assert match and match.get("weight") == 9 and match.get("tagline") == "updated"

    def test_impression_beacon(self):
        sid = TestSponsorCRUD.created_id
        r = requests.post(f"{BASE_URL}/api/shock-games/sponsor/{sid}/impression", timeout=15)
        assert r.status_code == 200, r.text

    def test_click_beacon_utm(self):
        sid = TestSponsorCRUD.created_id
        r = requests.post(f"{BASE_URL}/api/shock-games/sponsor/{sid}/click", timeout=15)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("ok") is True
        ru = body.get("redirect_url", "")
        assert "utm_source=ndakubet" in ru
        assert "utm_medium=shockgames_banner" in ru
        assert "utm_campaign=shock_games" in ru
        assert f"utm_content=sponsor_{sid[:8]}" in ru
        # pre-existing query param preserved
        assert "existing=keep" in ru, f"pre-existing query clobbered: {ru}"

    def test_counters_incremented(self, admin_hdr):
        sid = TestSponsorCRUD.created_id
        r = requests.get(f"{BASE_URL}/api/admin/shock-games/sponsors", headers=admin_hdr, timeout=15)
        s = next((x for x in r.json()["sponsors"] if x["id"] == sid), None)
        assert s
        assert s.get("impressions", 0) >= 1, f"impressions not incremented: {s}"
        assert s.get("clicks", 0) >= 1, f"clicks not incremented: {s}"

    def test_bogus_click_404(self):
        r = requests.post(f"{BASE_URL}/api/shock-games/sponsor/nonexistent-id-xxxx/click", timeout=10)
        assert r.status_code == 404

    def test_public_shock_games_today_has_sponsors_array(self):
        r = requests.get(f"{BASE_URL}/api/shock-games/today", timeout=15)
        assert r.status_code == 200
        data = r.json()
        assert "sponsors" in data and isinstance(data["sponsors"], list)
        assert "sponsor" in data, "legacy sponsor field missing"
        # weight-sorted (desc)
        weights = [s.get("weight", 0) for s in data["sponsors"]]
        assert weights == sorted(weights, reverse=True), f"sponsors not weight-sorted: {weights}"

    def test_delete_sponsor(self, admin_hdr):
        sid = TestSponsorCRUD.created_id
        r = requests.delete(f"{BASE_URL}/api/admin/shock-games/sponsors/{sid}",
                            headers=admin_hdr, timeout=15)
        assert r.status_code in (200, 204), r.text
        # verify gone
        r2 = requests.get(f"{BASE_URL}/api/admin/shock-games/sponsors", headers=admin_hdr, timeout=15)
        match = next((s for s in r2.json()["sponsors"] if s["id"] == sid), None)
        assert match is None, "sponsor still present after delete"


# =========================================================
# Regression: previously-passing endpoints
# =========================================================
class TestRegression:
    def test_top15(self):
        r = requests.get(f"{BASE_URL}/api/predictions/top15", timeout=30)
        assert r.status_code == 200

    def test_shock_games_today(self):
        r = requests.get(f"{BASE_URL}/api/shock-games/today", timeout=15)
        assert r.status_code == 200

    def test_daily_slip_today(self, user_hdr):
        # Slip may be compiling — retry a few times
        import time
        for _ in range(6):
            r = requests.get(f"{BASE_URL}/api/account/daily-slip/today", headers=user_hdr, timeout=30)
            if r.status_code == 200:
                return
            if r.status_code == 503:
                time.sleep(10)
                continue
            break
        assert r.status_code == 200, f"daily-slip status={r.status_code}: {r.text[:200]}"

    def test_accuracy_track_record(self):
        r = requests.get(f"{BASE_URL}/api/accuracy/track_record", timeout=15)
        assert r.status_code == 200

    def test_live_now_playing(self):
        r = requests.get(f"{BASE_URL}/api/live/now-playing", timeout=15)
        assert r.status_code == 200

    def test_elite_leagues(self):
        r = requests.get(f"{BASE_URL}/api/elite-leagues", timeout=15)
        assert r.status_code == 200
