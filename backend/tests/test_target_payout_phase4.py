"""Phase 4 — optimizer unit tests (pure function, no DB)."""
from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _cand(match_id, fixture_id, odds, conf, *, league="L", country="C",
          market="1X2 Match Result", pick="Home Win", tier="gold"):
    return {
        "match_id": str(match_id),
        "fixture_id": fixture_id,
        "home_team": f"H{match_id}",
        "away_team": f"A{match_id}",
        "league": league,
        "country": country,
        "kickoff_at": "2026-11-20T18:00:00+00:00",
        "status": "NS",
        "market_type": market,
        "prediction": pick,
        "odds": odds,
        "confidence": conf,
        "risk_level": "Low",
        "tier": tier,
    }


def test_required_combined_odds_matches_frontend():
    from target_payout_builder import required_combined_odds
    assert required_combined_odds(20, 500, "total_payout") == 25
    assert required_combined_odds(20, 500, "net_profit") == 26
    assert required_combined_odds(0, 500, "total_payout") is None
    assert required_combined_odds(100, 50, "total_payout") is None
    assert required_combined_odds(10, 100, "weird") is None


def test_generate_strategies_builds_three_strategies_when_target_reachable():
    from target_payout_builder import generate_strategies
    # 12 strong, uncorrelated candidates with enough per-leg odds
    # that even the Aggressive strategy (60% of max_legs) can hit
    # a 15× target.
    pool = [
        _cand(i, 1000 + i, odds=2.10, conf=80.0, league=f"L{i}")
        for i in range(12)
    ]
    out = generate_strategies(
        config={"stake": 10, "target": 150, "target_type": "total_payout",
                "max_legs": 8, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    assert out["ok"] is True
    strategies = {a["strategy"] for a in out["alternatives"]}
    # Target odds = 15; 2.1^5 ≈ 40 — every strategy clears it.
    assert strategies == {"conservative", "balanced", "aggressive"}


def test_each_alt_hits_required_odds_and_respects_max_legs():
    from target_payout_builder import generate_strategies
    pool = [
        _cand(i, 1000 + i, odds=1.70, conf=75.0, league=f"L{i}")
        for i in range(8)
    ]
    out = generate_strategies(
        config={"stake": 20, "target": 120, "target_type": "total_payout",
                "max_legs": 6, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    req = out["requested"]["required_combined_odds"]
    for a in out["alternatives"]:
        assert a["combined_odds"] >= req, (
            f"{a['strategy']} odds {a['combined_odds']} < required {req}"
        )
        assert a["leg_count"] <= 6
        assert a["leg_count"] >= 2
        assert a["potential_total_payout"] > 0
        assert 0 < a["approx_joint_probability"] < 1


def test_target_unreachable_reports_reason_without_forcing():
    from target_payout_builder import generate_strategies
    # 4 very-safe candidates, odds too low to multiply to 25×.
    pool = [
        _cand(i, 1000 + i, odds=1.08, conf=92.0, league=f"L{i}")
        for i in range(4)
    ]
    out = generate_strategies(
        config={"stake": 20, "target": 500, "target_type": "total_payout",
                "max_legs": 4, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    assert out["ok"] is True
    assert out["alternatives"] == []
    reasons = [s["reason"] for s in out["skipped_strategies"]]
    assert len(reasons) == 3
    for r in reasons:
        assert "combination" in r.lower() or "confidence floor" in r.lower()


def test_engine_never_puts_two_legs_on_same_fixture():
    from target_payout_builder import generate_strategies
    # Two picks on SAME fixture (fixture_id=1) that both look great.
    pool = [
        _cand(1, 1, odds=1.80, conf=85.0, market="1X2 Match Result", pick="Home Win"),
        _cand(1, 1, odds=1.90, conf=85.0, market="BTTS", pick="Yes"),
        _cand(2, 2, odds=1.70, conf=80.0, league="L2"),
        _cand(3, 3, odds=1.70, conf=80.0, league="L3"),
    ]
    out = generate_strategies(
        config={"stake": 10, "target": 50, "target_type": "total_payout",
                "max_legs": 5, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    for a in out["alternatives"]:
        fids = [lg["fixture_id"] for lg in a["legs"]]
        assert len(fids) == len(set(fids)), f"duplicate fixture in {a}"


def test_candidates_below_conf_floor_dropped_per_strategy():
    """Conservative floor (70%) must reject a 55% candidate; the
    same candidate is fine for Aggressive (55% floor)."""
    from target_payout_builder import generate_strategies
    pool = [
        _cand(1, 1, odds=2.0, conf=56.0, league="L1"),
        _cand(2, 2, odds=2.0, conf=56.0, league="L2"),
        _cand(3, 3, odds=2.0, conf=56.0, league="L3"),
    ]
    out = generate_strategies(
        config={"stake": 10, "target": 70, "target_type": "total_payout",
                "max_legs": 5, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    picked = {a["strategy"] for a in out["alternatives"]}
    # Conservative's 70% floor rejects every candidate.
    assert "conservative" not in picked
    skipped = {s["strategy"] for s in out["skipped_strategies"]}
    assert "conservative" in skipped


def test_output_carries_every_required_display_field():
    """Spec: for each alternative the UI must render match, league,
    kickoff, market, selection, odds, probability, confidence,
    combined odds, legs, stake, payout, net, joint prob, risk."""
    from target_payout_builder import generate_strategies
    pool = [
        _cand(i, 1000 + i, odds=1.6, conf=80.0, league=f"L{i}")
        for i in range(6)
    ]
    out = generate_strategies(
        config={"stake": 10, "target": 60, "target_type": "total_payout",
                "max_legs": 5, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    alt = out["alternatives"][0]
    for k in ("strategy", "legs", "leg_count", "combined_odds",
              "stake", "target", "target_type", "required_combined_odds",
              "potential_total_payout", "potential_net_profit",
              "approx_joint_probability", "joint_probability_method",
              "risk_classification"):
        assert k in alt, f"missing {k}"
    for leg in alt["legs"]:
        for k in ("match_id", "home_team", "away_team", "league",
                  "country", "kickoff_at", "market_type", "prediction",
                  "odds", "confidence", "individual_probability"):
            assert k in leg, f"leg missing {k}"


def test_correlation_penalty_reduces_joint_probability():
    """Two same-league candidates must give a lower joint prob than
    two different-league candidates with identical odds + conf."""
    from target_payout_builder import generate_strategies
    same_league = [
        _cand(1, 1, odds=1.5, conf=70.0, league="EPL"),
        _cand(2, 2, odds=1.5, conf=70.0, league="EPL"),
    ]
    diff_league = [
        _cand(1, 1, odds=1.5, conf=70.0, league="EPL"),
        _cand(2, 2, odds=1.5, conf=70.0, league="Serie A"),
    ]
    cfg = {"stake": 10, "target": 20, "target_type": "total_payout",
           "max_legs": 2, "risk_profile": "aggressive"}
    a = generate_strategies(config=cfg, candidate_pool=same_league)["alternatives"]
    b = generate_strategies(config=cfg, candidate_pool=diff_league)["alternatives"]
    assert a and b
    assert a[0]["approx_joint_probability"] < b[0]["approx_joint_probability"]
