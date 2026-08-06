"""Iter 76 — Trust Score badge backend regression tests.

Acceptance:
1. /api/predictions/top15?day=tomorrow -> each market has trust_score (1-5 int)
   AND trust_components dict with required keys.
2. /api/accuracy/loss_insights -> contains axis_1_shrink_rules and
   axis_1_shrink_rules_league arrays (>=0 entries, never raises).
"""
import os
import requests
import pytest

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
TIMEOUT = 60


@pytest.fixture(scope="module")
def top15_tomorrow():
    r = requests.get(f"{BASE_URL}/api/predictions/top15", params={"day": "tomorrow"}, timeout=TIMEOUT)
    assert r.status_code == 200, f"top15 returned {r.status_code}: {r.text[:300]}"
    data = r.json()
    assert isinstance(data, list), "top15 should be a list"
    return data


class TestTrustScoreOnTop15:
    def test_response_non_empty(self, top15_tomorrow):
        # Tomorrow has fixtures per agent context. If empty the test is meaningless.
        assert len(top15_tomorrow) > 0, "Expected predictions for tomorrow"

    def test_every_market_has_trust_score(self, top15_tomorrow):
        scanned = 0
        for item in top15_tomorrow:
            markets = item.get("top_predictions") or []
            for m in markets:
                scanned += 1
                assert "trust_score" in m, f"Missing trust_score in market {m.get('market_type')}"
                ts = m["trust_score"]
                assert isinstance(ts, int), f"trust_score must be int, got {type(ts)}"
                assert 1 <= ts <= 5, f"trust_score out of range: {ts}"
        assert scanned > 0, "No markets scanned"
        print(f"[trust] Scanned {scanned} markets — all have valid 1-5 trust_score")

    def test_trust_components_shape(self, top15_tomorrow):
        required = {
            "league_hit_rate_pct", "league_n",
            "bucket_calibration_gap_pp", "bucket_n",
            "sample_size_score",
        }
        scanned = 0
        for item in top15_tomorrow:
            for m in item.get("top_predictions") or []:
                scanned += 1
                tc = m.get("trust_components")
                assert isinstance(tc, dict), f"trust_components should be dict, got {type(tc)}"
                missing = required - set(tc.keys())
                assert not missing, f"trust_components missing keys: {missing}"
        assert scanned > 0


class TestLossInsightsShrinkRules:
    def test_loss_insights_endpoint(self):
        r = requests.get(f"{BASE_URL}/api/accuracy/loss_insights", timeout=TIMEOUT)
        assert r.status_code == 200, f"loss_insights returned {r.status_code}: {r.text[:300]}"
        body = r.json()
        # payload may be wrapped under 'data' or returned at top-level
        doc = body.get("data") if isinstance(body, dict) and "data" in body else body
        assert isinstance(doc, dict), "loss_insights body should be dict"
        assert "axis_1_shrink_rules" in doc, f"axis_1_shrink_rules missing. keys={list(doc.keys())[:20]}"
        assert "axis_1_shrink_rules_league" in doc, "axis_1_shrink_rules_league missing"
        assert isinstance(doc["axis_1_shrink_rules"], list)
        assert isinstance(doc["axis_1_shrink_rules_league"], list)
        print(
            f"[loss_insights] axis_1_shrink_rules={len(doc['axis_1_shrink_rules'])} "
            f"axis_1_shrink_rules_league={len(doc['axis_1_shrink_rules_league'])}"
        )


class TestPredictionDetailTrustScore:
    """The MatchDetailsPage hits /api/predictions/{id} — verify trust attached there too."""

    def test_match_detail_has_trust(self, top15_tomorrow):
        if not top15_tomorrow:
            pytest.skip("no fixtures")
        first = top15_tomorrow[0]
        fid = first["match"].get("fixture_id") or first["match"].get("id")
        r = requests.get(f"{BASE_URL}/api/predictions/{fid}", timeout=TIMEOUT)
        assert r.status_code == 200, f"detail returned {r.status_code}"
        data = r.json()
        markets = (data.get("predictions") or {}).get("markets") or []
        assert len(markets) > 0, "No markets in match detail"
        for m in markets:
            assert "trust_score" in m, f"detail market missing trust_score: {m.get('market_type')}"
            assert 1 <= m["trust_score"] <= 5
            assert isinstance(m.get("trust_components"), dict)
        print(f"[detail] fid={fid} all {len(markets)} markets carry trust_score")
