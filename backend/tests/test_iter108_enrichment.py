"""
Iter 108 — Match enrichment + outcome tracker + derby boost + same-day
            archive auto-settle + better another-goal model.
"""
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

BASE = "http://localhost:8001"


# ---- Outcome tracker -----------------------------------------------------

def test_judge_market_winner():
    from prediction_outcomes import _judge
    assert _judge("1x2", "1", 2, 1) is True
    assert _judge("match_winner", "X", 1, 1) is True
    assert _judge("1x2", "HOME", 0, 2) is False


def test_judge_btts():
    from prediction_outcomes import _judge
    assert _judge("btts", "YES", 1, 1) is True
    assert _judge("btts", "NO", 2, 0) is True
    assert _judge("btts", "YES", 3, 0) is False


def test_judge_over_under():
    from prediction_outcomes import _judge
    assert _judge("over_under", "OVER 2.5", 2, 1) is True
    assert _judge("over_under", "UNDER 2.5", 1, 1) is True
    assert _judge("over_under", "OVER 3.5", 1, 1) is False


def test_annotate_outcomes_finished_match():
    from prediction_outcomes import annotate_outcomes
    pred = {
        "top_predictions": [
            {"market_type": "1x2", "prediction": "1"},
            {"market_type": "btts", "prediction": "YES"},
            {"market_type": "over_under", "prediction": "OVER 2.5"},
        ]
    }
    match = {"status": "FT", "score": {"home": 3, "away": 1}}
    out = annotate_outcomes(pred, match)
    chips = out["top_predictions"]
    assert chips[0]["tracker"] == "hit"   # 3-1, home wins
    assert chips[1]["tracker"] == "hit"   # both teams scored
    assert chips[2]["tracker"] == "hit"   # 4 goals > 2.5
    assert out["tracker_summary"]["hit"] == 3
    assert out["tracker_status"] == "finished"


def test_annotate_outcomes_live_match_marks_chips_live():
    from prediction_outcomes import annotate_outcomes
    pred = {"top_predictions": [{"market_type": "1x2", "prediction": "1"}]}
    out = annotate_outcomes(pred, {"status": "1H", "score": {"home": 0, "away": 0}})
    assert out["top_predictions"][0]["tracker"] == "live"
    assert out["tracker_status"] == "live"


# ---- Derby detection -----------------------------------------------------

def test_detect_el_clasico_either_order():
    from derby_boost import detect_derby
    a = detect_derby("Real Madrid", "Barcelona")
    b = detect_derby("Barcelona", "Real Madrid")
    assert a and a["name"] == "El Clásico"
    assert b and b["name"] == "El Clásico"


def test_detect_manchester_derby():
    from derby_boost import detect_derby
    d = detect_derby("Manchester City", "Manchester United")
    assert d and "Manchester" in d["name"]


def test_no_derby_for_random_fixture():
    from derby_boost import detect_derby
    assert detect_derby("Bournemouth", "Brentford") is None


def test_apply_derby_boost_marks_pred():
    from derby_boost import apply_derby_boost
    pred = {"top_predictions": [{"market_type": "1x2", "prediction": "X", "confidence": 30}]}
    apply_derby_boost(pred, "Real Madrid", "Barcelona")
    assert pred["derby"]["name"] == "El Clásico"
    assert pred["top_predictions"][0]["confidence"] == 34  # +4


def test_no_derby_payload_for_non_derby():
    from derby_boost import apply_derby_boost
    pred = {"top_predictions": [{"market_type": "1x2", "prediction": "1", "confidence": 60}]}
    apply_derby_boost(pred, "Aston Villa", "Brighton")
    assert pred["derby"] is None


# ---- Same-day archive auto-settle endpoint --------------------------------

def test_history_day_endpoint_responds_for_today():
    from datetime import datetime, timezone
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    r = requests.get(f"{BASE}/api/history/day?date={today}", timeout=120)
    assert r.status_code == 200
    body = r.json()
    # When there's nothing archived yet the endpoint still returns a
    # well-formed envelope rather than 404.
    assert "predictions" in body or "count" in body
