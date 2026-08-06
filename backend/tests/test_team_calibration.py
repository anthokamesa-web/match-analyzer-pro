"""Regression tests for the per-team calibration layer (Iter 42).

These exercise calibrate_confidence with synthetic team_table values and
assert the team-bias nudge is applied with the documented direction +
weight bounds.  No DB / no network — pure functional checks.
"""
from calibration import (
    calibrate_confidence,
    ANY_MARKET_KEY,
    TEAM_MAX_WEIGHT_EACH,
)


def _league_table_at(bucket_low: int, hit_rate: float, samples: int = 50):
    """Produce a market_table that returns `hit_rate` for the given bucket."""
    return {
        "_GLOBAL_": {
            bucket_low: {
                "actual_hit_rate": hit_rate,
                "samples": samples,
                "raw_avg_conf": float(bucket_low + 2),
            },
        }
    }


def test_no_team_table_keeps_existing_behaviour():
    table = _league_table_at(70, 60.0)
    base = calibrate_confidence(70.0, table, market_type="BTTS")
    same = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table={}, home_team="Anyone", away_team="Anybody",
    )
    assert base == same


def test_hot_team_pushes_confidence_up():
    """A team that historically over-performs (+ delta) should pull the
    blended confidence higher than the league-only blend."""
    # Use a high league hit rate so the hard cap doesn't clamp both branches.
    table = _league_table_at(70, 85.0)
    no_team = calibrate_confidence(70.0, table, market_type="BTTS")
    team_table = {
        "burnley": {
            ANY_MARKET_KEY: {"samples": 8, "hit_rate": 95.0, "raw_avg": 60.0},
        },
    }
    with_team = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=team_table, home_team="Burnley", away_team="Other",
    )
    assert with_team > no_team, (
        f"hot team should bump confidence up, got {with_team} vs {no_team}"
    )


def test_cold_team_drags_confidence_down():
    table = _league_table_at(70, 60.0)
    no_team = calibrate_confidence(70.0, table, market_type="BTTS")
    team_table = {
        "lecce": {
            ANY_MARKET_KEY: {"samples": 8, "hit_rate": 25.0, "raw_avg": 68.0},
        },
    }
    with_team = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=team_table, home_team="Other", away_team="Lecce",
    )
    assert with_team < no_team


def test_per_market_signal_takes_priority_over_cross_market():
    """When the team has a per-market row, per-market should win."""
    table = _league_table_at(70, 60.0)
    team_table = {
        "burnley": {
            ANY_MARKET_KEY: {"samples": 30, "hit_rate": 50.0, "raw_avg": 60.0},
            "BTTS": {"samples": 5, "hit_rate": 95.0, "raw_avg": 60.0},
        },
    }
    cross_only = calibrate_confidence(
        70.0, table, market_type="OtherMarket",
        team_table=team_table, home_team="Burnley", away_team=None,
    )
    per_market = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=team_table, home_team="Burnley", away_team=None,
    )
    # Per-market (95% hit) should pull confidence higher than cross-market (50%).
    assert per_market > cross_only


def test_below_threshold_team_data_is_ignored():
    """A team with sample count below TEAM_MIN_SAMPLES_CROSS_MARKET should
    NOT influence the blended confidence."""
    table = _league_table_at(70, 60.0)
    no_team = calibrate_confidence(70.0, table, market_type="BTTS")
    team_table = {
        "newteam": {
            ANY_MARKET_KEY: {"samples": 2, "hit_rate": 95.0, "raw_avg": 60.0},
        },
    }
    with_team = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=team_table, home_team="NewTeam", away_team=None,
    )
    assert with_team == no_team


def test_two_teams_both_contribute():
    """Both home and away teams should pull the confidence — not just one."""
    # High league hit rate so cap doesn't bite.
    table = _league_table_at(70, 85.0)
    one_hot = {
        "burnley": {ANY_MARKET_KEY: {"samples": 8, "hit_rate": 95.0, "raw_avg": 60.0}},
    }
    both_hot = {
        "burnley": {ANY_MARKET_KEY: {"samples": 8, "hit_rate": 95.0, "raw_avg": 60.0}},
        "leeds":   {ANY_MARKET_KEY: {"samples": 8, "hit_rate": 95.0, "raw_avg": 60.0}},
    }
    one = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=one_hot, home_team="Burnley", away_team="Other",
    )
    two = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=both_hot, home_team="Burnley", away_team="Leeds",
    )
    assert two > one


def test_max_weight_per_team_is_capped():
    """Even with massive samples, no single team can exceed
    TEAM_MAX_WEIGHT_EACH worth of pull."""
    table = _league_table_at(70, 60.0)
    team_table = {
        "burnley": {
            ANY_MARKET_KEY: {
                "samples": 100000,  # absurd sample count
                "hit_rate": 90.0,
                "raw_avg": 60.0,
            },
        },
    }
    with_team = calibrate_confidence(
        70.0, table, market_type="BTTS",
        team_table=team_table, home_team="Burnley", away_team=None,
    )
    no_team = calibrate_confidence(70.0, table, market_type="BTTS")
    # Cap means the team can't drag the value past `cap = no_team + (TEAM_MAX_WEIGHT_EACH * (90 - no_team))`.
    expected_max = no_team + (TEAM_MAX_WEIGHT_EACH * (90.0 - no_team)) + 0.5
    assert with_team <= expected_max


def test_hard_cap_still_enforced_with_team():
    """Iter 41 hard-cap (`hist + 5pp`) survives the team adjustment."""
    # Bucket says 50% hit-rate.  Even with a +90% hot team, capped value
    # must NOT exceed 55% (50 + 5).
    table = _league_table_at(80, 50.0)
    team_table = {
        "burnley": {
            ANY_MARKET_KEY: {"samples": 50, "hit_rate": 95.0, "raw_avg": 80.0},
        },
    }
    val = calibrate_confidence(
        80.0, table, market_type="BTTS",
        team_table=team_table, home_team="Burnley", away_team=None,
    )
    assert val <= 55.0 + 0.05
