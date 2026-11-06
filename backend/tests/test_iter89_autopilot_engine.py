"""Iter 89 — Autopilot engine unit tests (pure functions)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import pytest

from autopilot_engine import (
    AutopilotConfig,
    DEFAULT_ALLOWED_MARKETS,
    kelly_stake,
    estimate_odds,
    normalize_pick,
    rank_candidates,
    select_next,
    summarise_day,
    should_stop,
    PROVIDER_MARKET_MAP,
)


# ────────────────────────────────────────────────────────────
# kelly_stake
# ────────────────────────────────────────────────────────────
def test_kelly_positive_edge_returns_positive_stake():
    # p=0.80, odds=1.90 → b=0.9, f*=(0.72-0.20)/0.9 ≈ 0.578, with 0.1 fraction and $100 bankroll → $5.78
    s = kelly_stake(80.0, 1.90, bankroll=100.0, kelly_fraction=0.10, min_stake=1.0, max_stake=10.0)
    assert 5.0 <= s <= 7.0, f"expected ~$5.78 raw, got {s}"


def test_kelly_negative_edge_returns_zero():
    # p=0.40, odds=1.50 → b=0.5, f* negative → skip
    assert kelly_stake(40.0, 1.50, 100.0, 0.1, 1.0, 10.0) == 0.0


def test_kelly_zero_edge_returns_zero():
    # True break-even: p = 1/odds. p*odds-1 = 0 → f*=0 → skip
    assert kelly_stake(50.0, 2.00, 100.0, 0.1, 1.0, 10.0) == 0.0


def test_kelly_clamps_to_max_stake():
    # Enormous bankroll + positive edge → should cap at max_stake
    assert kelly_stake(95.0, 2.50, bankroll=1_000_000, kelly_fraction=0.5,
                       min_stake=1.0, max_stake=10.0) == 10.0


def test_kelly_phase_a7_never_bumps_raw_below_min_stake():
    # Phase A7 — bookmaker min_stake is an eligibility gate, never an
    # upward adjustment.  Previously this test asserted "snap up to
    # min_stake when raw ≥ 0.5*min"; that bumping behaviour risked
    # more capital than Kelly prescribed and is now removed.  Below
    # the floor we SKIP (return 0.0).
    s = kelly_stake(80.0, 1.90, bankroll=10.0, kelly_fraction=0.1,
                    min_stake=1.0, max_stake=10.0)
    # raw ≈ 0.578 → below 1.0 min → skip (NOT bumped)
    assert s == 0.0


def test_kelly_skips_when_raw_below_half_of_min_stake():
    s = kelly_stake(72.0, 1.90, bankroll=1.0, kelly_fraction=0.05,
                    min_stake=1.0, max_stake=10.0)
    # raw way below 0.5 → skip
    assert s == 0.0


def test_kelly_handles_nones():
    assert kelly_stake(None, 1.9, 100, 0.1, 1, 10) == 0.0
    assert kelly_stake(80, None, 100, 0.1, 1, 10) == 0.0


# ────────────────────────────────────────────────────────────
# estimate_odds + normalize_pick
# ────────────────────────────────────────────────────────────
def test_estimate_odds_known_sides():
    assert estimate_odds("FT_OU_GOALS", "over") == 1.90
    assert estimate_odds("FT_BTTS", "yes") == 1.75
    assert estimate_odds("FT_DOUBLE_CHANCE", "1x") == 1.28


def test_estimate_odds_unknown_falls_back_to_19():
    assert estimate_odds("FT_UNKNOWN", "x") == 1.90


def test_normalize_pick_double_chance_1x():
    assert normalize_pick("FT_DOUBLE_CHANCE", "Home Win or Draw") == ("1X", "1x")
    assert normalize_pick("FT_DOUBLE_CHANCE", "Home or Draw") == ("1X", "1x")


def test_normalize_pick_btts_yes():
    assert normalize_pick("FT_BTTS", "Yes - Both Teams Will Score") == ("Yes", "yes")


def test_normalize_pick_ou_over():
    assert normalize_pick("FT_OU_GOALS", "Over 2.5 Goals") == ("Over", "over")


def test_normalize_pick_dnb_home():
    assert normalize_pick("FT_DNB", "Home Win (Draw Refunded)") == ("Home", "home")


def test_normalize_pick_rejects_garbage():
    assert normalize_pick("FT_1X2", "") is None
    assert normalize_pick("FT_BTTS", "Maybe") is None


# ────────────────────────────────────────────────────────────
# rank_candidates
# ────────────────────────────────────────────────────────────
def _schedule_fixture(home, away, market_type, prediction, confidence, risk_level="Low",
                      league="UEFA Europa League", betway_eligible=True, kickoff_h_ahead=6,
                      match_id="m-1"):
    now = datetime.now(timezone.utc)
    ko = (now + timedelta(hours=kickoff_h_ahead)).isoformat()
    return {
        "leagues": [{
            "league_name": league,
            "betway_eligible": betway_eligible,
            "fixtures": [{
                "match_id": match_id,
                "status": "NS",
                "kickoff_iso": ko,
                "home_team": {"name": home},
                "away_team": {"name": away},
                "markets": [{
                    "market_type": market_type,
                    "prediction": prediction,
                    "confidence": confidence,
                    "risk_level": risk_level,
                    "odds": None,
                }],
            }],
        }],
    }


def test_rank_filters_below_confidence_floor():
    cfg = AutopilotConfig(min_confidence=80.0)
    sched = _schedule_fixture("Juventus", "Rennes", "Both Teams to Score (BTTS)",
                              "Yes - Both Teams Will Score", confidence=76.1)
    out = rank_candidates(sched, cfg)
    assert out == []


def test_rank_includes_above_confidence_floor():
    cfg = AutopilotConfig(min_confidence=70.0)
    sched = _schedule_fixture("Juventus", "Rennes", "Both Teams to Score (BTTS)",
                              "Yes - Both Teams Will Score", confidence=76.1)
    out = rank_candidates(sched, cfg)
    assert len(out) == 1
    c = out[0]
    assert c.home_team == "Juventus"
    assert c.canonical_market_key == "FT_BTTS"
    assert c.canonical_side == "yes"
    assert c.pick_label == "Yes"
    assert c.estimated_odds == 1.75
    assert c.stake > 0


def test_rank_excludes_non_betway_eligible_when_strict():
    cfg = AutopilotConfig(min_confidence=70.0, only_betway_eligible_leagues=True)
    sched = _schedule_fixture("A", "B", "Double Chance", "Home or Draw", 80.0,
                              betway_eligible=False)
    assert rank_candidates(sched, cfg) == []


def test_rank_excludes_high_risk():
    cfg = AutopilotConfig(min_confidence=70.0, exclude_high_risk=True)
    sched = _schedule_fixture("A", "B", "1X2", "Home Win", 85.0, risk_level="High")
    assert rank_candidates(sched, cfg) == []


def test_rank_excludes_past_kickoff():
    cfg = AutopilotConfig(min_confidence=70.0, kickoff_min_minutes_ahead=15)
    # Kickoff -1h ago
    sched = _schedule_fixture("A", "B", "BTTS", "Yes", 85.0, kickoff_h_ahead=-1)
    assert rank_candidates(sched, cfg) == []


def test_rank_sorts_highest_score_first():
    cfg = AutopilotConfig(min_confidence=70.0)
    sched_a = _schedule_fixture("A", "B", "BTTS", "Yes", 90.0, match_id="m-a")
    sched_b = _schedule_fixture("C", "D", "BTTS", "Yes", 75.0, match_id="m-b")
    merged = {"leagues": sched_a["leagues"] + sched_b["leagues"]}
    out = rank_candidates(merged, cfg)
    assert len(out) == 2
    assert out[0].confidence == 90.0  # higher first


# ────────────────────────────────────────────────────────────
# select_next
# ────────────────────────────────────────────────────────────
def test_select_next_skips_used():
    cfg = AutopilotConfig(min_confidence=70.0)
    sched = _schedule_fixture("A", "B", "BTTS", "Yes", 85.0, match_id="m-x")
    ranked = rank_candidates(sched, cfg)
    assert select_next(ranked, set()) is not None
    assert select_next(ranked, {ranked[0].dedup_key}) is None


def test_select_next_respects_one_market_per_fixture():
    cfg = AutopilotConfig(min_confidence=70.0)
    # Same fixture, 2 markets
    now = datetime.now(timezone.utc)
    ko = (now + timedelta(hours=4)).isoformat()
    sched = {
        "leagues": [{
            "league_name": "UEL",
            "betway_eligible": True,
            "fixtures": [{
                "match_id": "m-same",
                "status": "NS",
                "kickoff_iso": ko,
                "home_team": {"name": "A"},
                "away_team": {"name": "B"},
                "markets": [
                    {"market_type": "BTTS", "prediction": "Yes", "confidence": 85.0, "risk_level": "Low"},
                    {"market_type": "Over/Under 2.5", "prediction": "Over 2.5 Goals", "confidence": 82.0, "risk_level": "Low"},
                ],
            }],
        }],
    }
    ranked = rank_candidates(sched, cfg)
    assert len(ranked) == 2
    # Pretend the top one is already queued → second one on same fixture should be skipped
    used = {ranked[0].dedup_key}
    assert select_next(ranked, used, one_market_per_fixture=True) is None
    # Without the flag, we would pick the second
    assert select_next(ranked, used, one_market_per_fixture=False) is not None


# ────────────────────────────────────────────────────────────
# summarise_day + should_stop
# ────────────────────────────────────────────────────────────
def test_summarise_counts_states():
    bets = [
        {"state": "queued", "stake": 2, "odds": 1.9},
        {"state": "rejected", "stake": 2, "odds": 1.9},
        {"state": "placed", "stake": 3, "odds": 2.0},
        {"state": "settled", "stake": 2, "odds": 1.9, "settlement": {"verdict": "won", "payout": 3.80}},
        {"state": "settled", "stake": 2, "odds": 1.9, "settlement": {"verdict": "lost", "payout": 0}},
        {"state": "settled", "stake": 2, "odds": 1.9, "settlement": {"verdict": "void", "payout": 2.0}},
    ]
    s = summarise_day(bets)
    assert s.bets_queued == 5           # queued + placed + 3 settled (count as queued too)
    assert s.bets_placed == 1
    assert s.bets_rejected == 1
    assert s.bets_settled_won == 1
    assert s.bets_settled_lost == 1
    assert s.bets_settled_void == 1
    assert pytest.approx(s.realised_pnl, abs=0.01) == (3.80 - 2) + (-2)   # 1.80 - 2 = -0.20
    assert s.daily_realised_loss == 2.0


def test_should_stop_disabled():
    cfg = AutopilotConfig(enabled=False)
    stop, reason = should_stop(cfg, summarise_day([]))
    assert stop and reason == "autopilot_disabled"


def test_should_stop_loss_breach():
    cfg = AutopilotConfig(enabled=True, daily_loss_stop=10)
    bets = [{"state": "settled", "stake": 11, "odds": 2.0,
             "settlement": {"verdict": "lost", "payout": 0}}]
    stop, reason = should_stop(cfg, summarise_day(bets))
    assert stop and "daily_loss_stop" in reason


def test_should_stop_profit_target():
    cfg = AutopilotConfig(enabled=True, daily_profit_target=5.0)
    bets = [{"state": "settled", "stake": 10, "odds": 2.0,
             "settlement": {"verdict": "won", "payout": 20.0}}]
    stop, reason = should_stop(cfg, summarise_day(bets))
    assert stop and "daily_profit_target" in reason


def test_should_stop_max_bets_per_day():
    cfg = AutopilotConfig(enabled=True, max_bets_per_day=2)
    bets = [
        {"state": "queued", "stake": 2, "odds": 1.9},
        {"state": "placed", "stake": 2, "odds": 1.9},
    ]
    stop, reason = should_stop(cfg, summarise_day(bets))
    assert stop and "max_bets_per_day" in reason


def test_should_not_stop_when_within_limits():
    cfg = AutopilotConfig(enabled=True, daily_loss_stop=100, max_bets_per_day=50)
    bets = [{"state": "placed", "stake": 2, "odds": 1.9}]
    stop, reason = should_stop(cfg, summarise_day(bets))
    assert not stop
    assert reason == ""


# ────────────────────────────────────────────────────────────
# Config round-trip
# ────────────────────────────────────────────────────────────
def test_config_round_trip():
    cfg = AutopilotConfig(min_confidence=73.5, kelly_fraction=0.25, bankroll=250)
    d = cfg.to_dict()
    cfg2 = AutopilotConfig.from_dict(d)
    assert cfg2.min_confidence == 73.5
    assert cfg2.kelly_fraction == 0.25
    assert cfg2.bankroll == 250


def test_provider_market_map_covers_defaults():
    for canonical in DEFAULT_ALLOWED_MARKETS:
        assert canonical in PROVIDER_MARKET_MAP.values(), (
            f"canonical key {canonical} should be reachable from a provider label"
        )
