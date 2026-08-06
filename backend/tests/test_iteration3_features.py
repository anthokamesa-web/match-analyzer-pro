"""
Iteration 3 backend tests for NDAKUBET:
- Verified Track Record endpoint (/api/accuracy/track_record)
- Modular routing preserved (/api/accuracy/stats, /api/accuracy/settle)
- Enhanced engine picks surfaced inline in /api/predictions/top15 (11 markets, last 3 'Enhanced •')
- Corners/Cards variance with real league baselines
- Baselines warm + status
- Compile jobs persisted in MongoDB (/api/predictions/compile/jobs)
- Halftime LMI endpoints (/api/halftime/{id}, /api/halftime-live/{id})
- Regressions: BTTS variance, exports (csv/xlsx/json/pdf), tiered, future kickoffs
"""
import os
import time
from pathlib import Path
import pytest
import requests

# Resolve BASE_URL from /app/frontend/.env (canonical for this repo)
def _load_base_url():
    env = Path("/app/frontend/.env")
    if env.exists():
        for line in env.read_text().splitlines():
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip().rstrip("/")
    return os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")

BASE_URL = _load_base_url()
assert BASE_URL, "REACT_APP_BACKEND_URL must be set"

LONG = 130  # cold top15 ~60-70s


# ---------- TRACK RECORD ----------
class TestTrackRecord:
    def test_track_record_default_30d(self):
        r = requests.get(f"{BASE_URL}/api/accuracy/track_record", params={"days": 30}, timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        for k in ["window_days", "total_settled", "won", "lost", "void", "win_rate", "by_market", "timeline", "updated_at"]:
            assert k in d, f"missing key: {k}"
        assert d["window_days"] == 30
        assert isinstance(d["total_settled"], int)
        assert isinstance(d["timeline"], list)
        assert isinstance(d["by_market"], dict)

    def test_track_record_out_of_range(self):
        r = requests.get(f"{BASE_URL}/api/accuracy/track_record", params={"days": 400}, timeout=30)
        assert r.status_code == 400
        r0 = requests.get(f"{BASE_URL}/api/accuracy/track_record", params={"days": 0}, timeout=30)
        assert r0.status_code == 400

    def test_track_record_7d(self):
        r = requests.get(f"{BASE_URL}/api/accuracy/track_record", params={"days": 7}, timeout=30)
        assert r.status_code == 200
        assert r.json()["window_days"] == 7


# ---------- MODULAR ROUTING ----------
class TestAccuracyRoutes:
    def test_accuracy_stats(self):
        r = requests.get(f"{BASE_URL}/api/accuracy/stats", timeout=30)
        assert r.status_code == 200
        # endpoint exists; payload may be empty initially
        assert isinstance(r.json(), dict)

    def test_accuracy_settle(self):
        r = requests.post(f"{BASE_URL}/api/accuracy/settle", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert d.get("success") is True
        assert "background" in (d.get("message") or "").lower()


# ---------- TOP15 ENHANCED PICKS + VARIANCE ----------
@pytest.fixture(scope="module")
def top15_today():
    r = requests.get(f"{BASE_URL}/api/predictions/top15", params={"day": "today"}, timeout=LONG)
    assert r.status_code == 200, r.text
    payload = r.json()
    # top15 returns a bare list of predictions
    if isinstance(payload, list):
        return {"predictions": payload}
    return payload


class TestTop15Enhanced:
    def test_predictions_present(self, top15_today):
        assert len(top15_today["predictions"]) >= 1

    def test_eleven_markets_per_match(self, top15_today):
        # At least one match should have 11 markets; fast-fail if 8 still
        max_markets = max(len(p.get("top_predictions", [])) for p in top15_today["predictions"])
        assert max_markets >= 11, f"max markets across matches = {max_markets}, expected ≥ 11"

    def test_last_three_enhanced_picks(self, top15_today):
        # On the richest match, the last 3 picks should start with 'Enhanced •'
        richest = max(top15_today["predictions"], key=lambda p: len(p.get("top_predictions", [])))
        tps = richest["top_predictions"]
        assert len(tps) >= 11
        last3 = [tp.get("market_type", "") for tp in tps[-3:]]
        for mt in last3:
            assert mt.startswith("Enhanced •"), f"expected 'Enhanced •' prefix, got '{mt}'"

    def test_btts_variance(self, top15_today):
        btts = []
        for p in top15_today["predictions"]:
            for tp in p.get("top_predictions", []):
                mt = tp.get("market_type") or ""
                if "btts" in mt.lower() or "both teams" in mt.lower():
                    btts.append(tp.get("confidence"))
        assert len(set(btts)) >= 3, f"BTTS values bunched: {set(btts)}"

    def test_cards_variance(self, top15_today):
        cards = []
        for p in top15_today["predictions"]:
            for tp in p.get("top_predictions", []):
                if (tp.get("market_type") or "").lower().startswith("cards"):
                    cards.append(tp.get("confidence"))
        # iteration-4: at least 10 distinct values across 25 matches
        if cards:
            assert len(set(cards)) >= 10, f"Cards bunched ({len(set(cards))} distinct): {sorted(set(cards))}"
            # Range sanity: 30-99 (no clipping at 0/100)
            assert min(cards) >= 30, f"Cards min too low: {min(cards)}"
            assert max(cards) <= 99, f"Cards max too high (clipping?): {max(cards)}"

    def test_corners_variance(self, top15_today):
        corners = []
        for p in top15_today["predictions"]:
            for tp in p.get("top_predictions", []):
                if (tp.get("market_type") or "").lower().startswith("corners"):
                    corners.append(tp.get("confidence"))
        if corners:
            assert len(set(corners)) >= 10, f"Corners bunched ({len(set(corners))} distinct): {sorted(set(corners))}"
            # Range sanity: 50-99 (no clipping at 0/100)
            assert min(corners) >= 50, f"Corners min too low: {min(corners)}"
            assert max(corners) <= 99, f"Corners max too high (clipping?): {max(corners)}"

    def test_future_kickoffs(self, top15_today):
        now_ts = int(time.time())
        past = [p for p in top15_today["predictions"] if p["match"].get("timestamp", 0) < now_ts]
        assert not past, f"{len(past)} matches with past kickoffs leaked"


# ---------- BASELINES ----------
class TestBaselines:
    def test_warm_baselines(self):
        r = requests.post(f"{BASE_URL}/api/baselines/warm", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert d.get("success") is True
        assert "background" in (d.get("message") or "").lower()

    def test_baseline_status(self):
        r = requests.get(f"{BASE_URL}/api/baselines/status", timeout=30)
        assert r.status_code == 200
        d = r.json()
        for k in ["total_cached", "valid", "expired"]:
            assert k in d


# ---------- COMPILE JOBS PERSISTED ----------
class TestCompileJobs:
    def test_compile_creates_persisted_job(self):
        r = requests.post(f"{BASE_URL}/api/predictions/compile", timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "job_id" in d
        job_id = d["job_id"]

        # Status endpoint
        rs = requests.get(
            f"{BASE_URL}/api/predictions/compile/status",
            params={"job_id": job_id}, timeout=30,
        )
        assert rs.status_code == 200
        assert rs.json().get("job_id") == job_id

        # Recent jobs list — newest first, includes our job
        rl = requests.get(f"{BASE_URL}/api/predictions/compile/jobs", timeout=30)
        assert rl.status_code == 200
        body = rl.json()
        jobs = body if isinstance(body, list) else body.get("jobs", [])
        ids = [j.get("job_id") for j in jobs]
        assert job_id in ids, f"new job {job_id} not found in /jobs"
        # newest first
        if len(jobs) >= 2:
            assert jobs[0].get("queued_at", "") >= jobs[1].get("queued_at", ""), "jobs not sorted desc"


# ---------- HALFTIME LMI ----------
@pytest.fixture(scope="module")
def some_match_id():
    r = requests.get(f"{BASE_URL}/api/matches/today", timeout=60)
    assert r.status_code == 200
    matches = r.json()
    if not matches:
        pytest.skip("No matches today")
    return matches[0]["id"]


class TestHalftime:
    def test_halftime_endpoint(self, some_match_id):
        r = requests.get(f"{BASE_URL}/api/halftime/{some_match_id}", timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        assert "match" in d
        assert d.get("mode") in ("live", "pre-match")
        assert "halftime_predictions" in d
        ht = d["halftime_predictions"]
        # Either pre-match model output or live LMI dict — both must have triggers list
        if d["mode"] == "live":
            assert "lmi" in ht
            assert isinstance(ht.get("triggers", []), list)

    def test_halftime_live_endpoint(self, some_match_id):
        r = requests.get(f"{BASE_URL}/api/halftime-live/{some_match_id}", timeout=30)
        assert r.status_code == 200, r.text
        d = r.json()
        for k in ["fixture_id", "status", "lmi", "triggers"]:
            assert k in d, f"missing key {k}"


# ---------- REGRESSIONS ----------
class TestExports:
    @pytest.mark.parametrize("fmt", ["csv", "xlsx", "json", "pdf"])
    def test_export_format(self, fmt):
        r = requests.get(
            f"{BASE_URL}/api/exports/predictions",
            params={"fmt": fmt, "day": "today"}, timeout=LONG,
        )
        assert r.status_code == 200, f"{fmt} failed: {r.text[:200]}"
        assert len(r.content) > 50


class TestTiered:
    def test_tiered_diamond(self):
        # Schedule a compile, then poll the tiered endpoint for up to ~3 min
        rc = requests.post(f"{BASE_URL}/api/predictions/compile", timeout=30)
        assert rc.status_code == 200
        deadline = time.time() + 200
        last = None
        while time.time() < deadline:
            r = requests.get(
                f"{BASE_URL}/api/predictions/tiered",
                params={"day": "today", "tier": "diamond"}, timeout=60,
            )
            last = r
            if r.status_code == 200:
                d = r.json()
                if d.get("predictions") or d.get("status") == "ready" or d.get("tier") == "diamond":
                    break
            time.sleep(8)
        assert last is not None and last.status_code == 200, last.text if last else "no resp"
