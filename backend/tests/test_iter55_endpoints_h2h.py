"""Iter 55 — End-to-end H2H integration endpoint tests.

Verifies that the H2H engine is wired into all three prediction pipelines
(classic /predictions/top15 & /schedule/day, quantum /quantum/*, and /gold/*)
without introducing 500s, and that the H2H payload actually flows through to
the produced predictions (meta.h2h and h2h_intelligence keys).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")

TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")
YESTERDAY = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
TOMORROW = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")


@pytest.fixture(scope="session")
def s():
    sess = requests.Session()
    sess.headers.update({"Accept": "application/json"})
    return sess


# ---------------------------- Classic predictions -----------------------------
class TestClassicPredictions:
    def test_top15(self, s):
        r = s.get(f"{BASE_URL}/api/predictions/top15", timeout=120)
        assert r.status_code == 200, f"Expected 200, got {r.status_code}: {r.text[:400]}"
        data = r.json()
        # Response should be a list or dict containing predictions
        assert data is not None

    @pytest.mark.parametrize("date_str", [TODAY, YESTERDAY, TOMORROW])
    def test_schedule_day(self, s, date_str):
        r = s.get(f"{BASE_URL}/api/schedule/day", params={"date": date_str}, timeout=120)
        assert r.status_code == 200, f"schedule/day {date_str} → {r.status_code}: {r.text[:400]}"

    @pytest.mark.parametrize("ptype", ["top20", "easywin", "x5"])
    def test_picks_performance(self, s, ptype):
        r = s.get(f"{BASE_URL}/api/picks/performance", params={"type": ptype}, timeout=60)
        assert r.status_code == 200, f"picks/performance {ptype} → {r.status_code}: {r.text[:400]}"


# ---------------------------- Quantum endpoints -------------------------------
class TestQuantumEndpoints:
    def test_history_days(self, s):
        r = s.get(f"{BASE_URL}/api/quantum/history/days", timeout=60)
        assert r.status_code == 200, f"{r.status_code}: {r.text[:400]}"

    def test_accuracy_stats(self, s):
        r = s.get(f"{BASE_URL}/api/quantum/accuracy/stats", timeout=60)
        assert r.status_code == 200, f"{r.status_code}: {r.text[:400]}"

    def test_accuracy_track_record(self, s):
        r = s.get(f"{BASE_URL}/api/quantum/accuracy/track_record", timeout=60)
        assert r.status_code == 200, f"{r.status_code}: {r.text[:400]}"

    def test_history_day_meta_h2h(self, s):
        r = s.get(f"{BASE_URL}/api/quantum/history/day", params={"date": TODAY}, timeout=60)
        assert r.status_code == 200, f"{r.status_code}: {r.text[:400]}"
        body = r.json()
        # Payload may be empty if no quantum runs today - that's OK per spec.
        # If any predictions present, look for meta.h2h key.
        preds = []
        if isinstance(body, dict):
            for k in ("predictions", "items", "matches", "results", "data"):
                v = body.get(k)
                if isinstance(v, list):
                    preds = v
                    break
        elif isinstance(body, list):
            preds = body
        if preds:
            found_h2h = False
            for p in preds[:10]:
                meta = (p or {}).get("meta") if isinstance(p, dict) else None
                if isinstance(meta, dict) and "h2h" in meta:
                    h2h = meta["h2h"]
                    assert isinstance(h2h, dict)
                    for key in ("meetings_used", "features", "adjustments"):
                        assert key in h2h, f"meta.h2h missing key: {key}. Present: {list(h2h.keys())}"
                    found_h2h = True
                    break
            # Log but do not hard-fail if not found — quantum may have older cached rows
            if not found_h2h:
                print(f"[warn] {len(preds)} quantum predictions found today but none carried meta.h2h yet (may be pre-iter55 cached).")


# ---------------------------- Gold endpoints ----------------------------------
class TestGoldEndpoints:
    def test_gold_status(self, s):
        r = s.get(f"{BASE_URL}/api/gold/status", timeout=30)
        # Membership gate → 401/403 acceptable. 200 also fine. 500 is NOT.
        assert r.status_code in (200, 401, 403), f"gold/status returned {r.status_code}: {r.text[:400]}"

    def test_gold_daily_picks(self, s):
        r = s.get(f"{BASE_URL}/api/gold/daily-picks", timeout=60)
        # If publicly accessible → 200; if gated → 401/403. NOT 500.
        assert r.status_code in (200, 401, 403), f"gold/daily-picks returned {r.status_code}: {r.text[:400]}"
        if r.status_code == 200:
            body = r.json()
            picks = []
            if isinstance(body, dict):
                for k in ("picks", "items", "data", "daily_picks"):
                    v = body.get(k)
                    if isinstance(v, list):
                        picks = v
                        break
            elif isinstance(body, list):
                picks = body
            if picks:
                found = False
                for p in picks[:10]:
                    if not isinstance(p, dict):
                        continue
                    # h2h_intelligence may be at pick level or on nested prediction
                    for probe in (p, p.get("prediction") or {}, p.get("underlying_prediction") or {}):
                        if isinstance(probe, dict) and "h2h_intelligence" in probe:
                            found = True
                            break
                    if found:
                        break
                if not found:
                    print(f"[warn] {len(picks)} gold picks returned but no h2h_intelligence key surfaced (may be cached).")


# ---------------------------- Direct engine invocation ------------------------
class TestH2HEngineDirect:
    """Invoke the H2H engine directly (in-process) against the real Mongo DB
    for the known pair IFK Östersund (6681) vs Kubikenborg (24030)."""

    HOME_ID = 6681
    AWAY_ID = 24030

    @pytest.fixture(scope="class", autouse=True)
    def _sys_path(self):
        if "/app/backend" not in sys.path:
            sys.path.insert(0, "/app/backend")
        try:
            from dotenv import load_dotenv
            load_dotenv("/app/backend/.env")
        except Exception:
            pass

    @pytest.fixture(scope="class")
    def payload(self):
        import asyncio, os as _os
        from motor.motor_asyncio import AsyncIOMotorClient
        import h2h_engine
        upcoming = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")

        async def _run():
            db = AsyncIOMotorClient(_os.environ["MONGO_URL"])[_os.environ["DB_NAME"]]
            return await h2h_engine.build_h2h_payload(
                db,
                home_id=self.HOME_ID, away_id=self.AWAY_ID,
                upcoming_ctx="LEAGUE",
                upcoming_kickoff_iso=upcoming,
                p_1x2=(0.4, 0.3, 0.3), home_xg=1.3, away_xg=1.1,
            )
        return asyncio.run(_run())

    def test_fetch_h2h_meetings_returns_data(self):
        import asyncio, os as _os, h2h_engine
        from motor.motor_asyncio import AsyncIOMotorClient
        async def _run():
            db = AsyncIOMotorClient(_os.environ["MONGO_URL"])[_os.environ["DB_NAME"]]
            return await h2h_engine.fetch_h2h_meetings(db, self.HOME_ID, self.AWAY_ID)
        meetings = asyncio.run(_run())
        assert isinstance(meetings, list)
        assert len(meetings) > 0, "Expected >0 H2H meetings for IFK Östersund vs Kubikenborg"

    def test_compute_h2h_features_nonempty(self, payload):
        f = payload["features"]
        assert f["h2h_total_matches"] > 0
        assert f["h2h_effective_matches"] > 0
        assert f["h2h_confidence"] > 0
        assert payload["meetings_used"] > 0

    def test_compute_h2h_adjustments_nonzero(self, payload):
        adj = payload["adjustments"]
        assert "audit" in adj and isinstance(adj["audit"], list)
        assert len(adj["audit"]) > 0
        assert (abs(adj["p_home_delta"]) + abs(adj["p_away_delta"])) > 0.0

    def test_full_market_predictor_carries_h2h_intelligence(self, payload):
        try:
            from full_market_predictor import predict_all_markets
        except Exception as e:
            pytest.skip(f"full_market_predictor import failed: {e}")
        expected_total = payload["features"]["h2h_total_matches"]

        import asyncio, os as _os
        from motor.motor_asyncio import AsyncIOMotorClient
        upcoming = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")

        async def _run():
            db = AsyncIOMotorClient(_os.environ["MONGO_URL"])[_os.environ["DB_NAME"]]
            return await predict_all_markets(
                db,
                fixture_id=999999,
                league_id=594,
                home_team_id=self.HOME_ID,
                away_team_id=self.AWAY_ID,
                kickoff_iso=upcoming,
            )
        try:
            result = asyncio.run(_run())
        except Exception as e:
            pytest.fail(f"predict_all_markets raised: {e}")

        assert isinstance(result, dict), f"predict_all_markets returned {type(result)}"
        assert "h2h_intelligence" in result, f"h2h_intelligence missing. Keys: {list(result.keys())[:30]}"
        h2h_intel = result["h2h_intelligence"]
        assert "features" in h2h_intel, f"h2h_intelligence.features missing. Keys: {list(h2h_intel.keys())}"
        assert h2h_intel["features"].get("h2h_total_matches") == expected_total

    def test_quantum_engine_meta_h2h(self):
        try:
            from quantum_engine.predictor import predict_match
        except Exception as e:
            pytest.skip(f"quantum_engine.predictor import failed: {e}")

        import asyncio, os as _os
        from motor.motor_asyncio import AsyncIOMotorClient
        upcoming = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat().replace("+00:00", "Z")

        async def _run():
            db = AsyncIOMotorClient(_os.environ["MONGO_URL"])[_os.environ["DB_NAME"]]
            return await predict_match(
                db,
                home_team_id=self.HOME_ID,
                away_team_id=self.AWAY_ID,
                home_team_name="IFK Östersund",
                away_team_name="Kubikenborg",
                league_id=594,
                league_name="Division 2 - Norrland",
                upcoming_kickoff_iso=upcoming,
            )
        try:
            result = asyncio.run(_run())
        except Exception as e:
            pytest.fail(f"quantum predict_match raised: {e}")

        assert isinstance(result, dict)
        meta = result.get("meta") or {}
        assert "h2h" in meta, f"meta.h2h missing. meta keys: {list(meta.keys())[:20]}"
        h2h = meta["h2h"]
        assert h2h.get("meetings_used", 0) > 0, f"meta.h2h.meetings_used should be >0. Got: {h2h}"
        for key in ("meetings_used", "features", "adjustments"):
            assert key in h2h, f"meta.h2h missing key: {key}. Present: {list(h2h.keys())}"
