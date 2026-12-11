"""2026-12 → 2026-12-III — Regression for the Autopilot market checklist.

Covers:
  * AUTOPILOT_MARKET_OPTIONS catalogue: one entry per side-aware
    label (BTTS Yes/No, OU 2.5 Over/Under, HT variants split).
  * AutopilotConfig persists disabled_market_labels through
    from_dict/to_dict; fresh defaults turn HT BTTS Yes + HT Under
    0.5 OFF.
  * rank_candidates:
      – defaults behave the same way the UI does out of the box
        (HT BTTS No + HT Over 0.5 enabled, sides off per spec),
      – disabling "Over/Under 1.5" still keeps "Over 2.5 Goals",
      – side-aware filter: disabling "HT BTTS Yes" keeps "HT BTTS No".
"""
from __future__ import annotations

import os
import pathlib
import sys

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from autopilot_engine import (  # noqa: E402
    AUTOPILOT_MARKET_OPTIONS,
    AUTOPILOT_MARKET_LABELS,
    AutopilotConfig,
    DEFAULT_DISABLED_MARKET_LABELS,
    PROVIDER_MARKET_MAP,
    _SIDE_SPLIT_MARKETS,
    rank_candidates,
    recompute_allowed_markets,
    side_label_for,
)


def _schedule_payload():
    """Minimal payload shape ``rank_candidates`` consumes (leagues[].fixtures[])."""
    from datetime import datetime, timezone, timedelta
    ko = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    return {
        "leagues": [{
            "league_name": "Premier League",
            "league_country": "England",
            "betway_eligible": True,
            "fixtures": [{
                "home_team": {"name": "Arsenal"},
                "away_team": {"name": "Tottenham"},
                "match_id": "m-1",
                "fixture_id": 42001,
                "kickoff_iso": ko,
                "status": "NS",
                "markets": [
                    {"market_type": "Over/Under 1.5",
                     "prediction": "Over 1.5", "confidence": 85.0,
                     "odds": 1.30, "risk_level": "Low"},
                    {"market_type": "Over/Under 2.5",
                     "prediction": "Over 2.5", "confidence": 78.0,
                     "odds": 1.90, "risk_level": "Medium"},
                    {"market_type": "Over/Under 2.5",
                     "prediction": "Under 2.5", "confidence": 76.0,
                     "odds": 1.95, "risk_level": "Medium"},
                    {"market_type": "Over/Under 3.5",
                     "prediction": "Under 3.5", "confidence": 72.0,
                     "odds": 1.80, "risk_level": "Low"},
                    {"market_type": "1X2 Match Result",
                     "prediction": "Home", "confidence": 74.0,
                     "odds": 2.10, "risk_level": "Medium"},
                    {"market_type": "Both Teams to Score (BTTS)",
                     "prediction": "Yes", "confidence": 71.0,
                     "odds": 1.75, "risk_level": "Medium"},
                    {"market_type": "Both Teams to Score (BTTS)",
                     "prediction": "No", "confidence": 73.0,
                     "odds": 2.00, "risk_level": "Medium"},
                    {"market_type": "HT BTTS",
                     "prediction": "No", "confidence": 76.0,
                     "odds": 1.45, "risk_level": "Low"},
                    {"market_type": "HT BTTS",
                     "prediction": "Yes", "confidence": 71.0,
                     "odds": 2.60, "risk_level": "Medium"},
                    {"market_type": "HT O/U 0.5",
                     "prediction": "Over 0.5", "confidence": 80.0,
                     "odds": 1.70, "risk_level": "Low"},
                    {"market_type": "HT O/U 0.5",
                     "prediction": "Under 0.5", "confidence": 72.0,
                     "odds": 2.00, "risk_level": "Medium"},
                ],
            }],
        }],
    }


# ── AUTOPILOT_MARKET_OPTIONS ────────────────────────────────────


def test_market_options_catalogue_shape():
    labels = {o["label"] for o in AUTOPILOT_MARKET_OPTIONS}
    assert labels == AUTOPILOT_MARKET_LABELS
    # Alias collapsing: "1X2" ↔ "1X2 Match Result" (canonical wins).
    assert "1X2" not in labels
    assert "1X2 Match Result" in labels
    # 2026-12-III — BTTS and HT markets now split per direction.
    assert "Both Teams to Score (BTTS)" not in labels
    assert "BTTS Yes" in labels and "BTTS No" in labels
    assert "HT BTTS" not in labels
    assert "HT BTTS Yes" in labels and "HT BTTS No" in labels
    assert "HT Over/Under 0.5" not in labels
    assert "HT Over 0.5" in labels and "HT Under 0.5" in labels
    # OU 2.5 split; 1.5 and 3.5 remain single labels.
    assert "Over/Under 2.5" not in labels
    assert "Over 2.5 Goals" in labels and "Under 2.5 Goals" in labels
    assert "Over/Under 1.5" in labels
    assert "Over/Under 3.5" in labels


def test_market_options_groups_wire_correctly():
    by_label = {o["label"]: o for o in AUTOPILOT_MARKET_OPTIONS}
    assert by_label["1X2 Match Result"]["group"] == "full_time"
    assert by_label["Over 2.5 Goals"]["group"] == "goals"
    assert by_label["BTTS Yes"]["group"] == "goals"
    assert by_label["HT Over 0.5"]["group"] == "half_time"
    assert by_label["HT BTTS No"]["group"] == "half_time"


def test_market_options_canonical_keys_match_provider_map():
    for opt in AUTOPILOT_MARKET_OPTIONS:
        # Split options don't live in PROVIDER_MARKET_MAP directly
        # (they're derived from _SIDE_SPLIT_MARKETS); we just check
        # the canonical_key is a valid autobet canonical and the
        # provider→canonical mapping stays consistent for the
        # non-split half.
        if opt["label"] in PROVIDER_MARKET_MAP:
            assert PROVIDER_MARKET_MAP[opt["label"]] == opt["canonical_key"]
        else:
            # Must be a split label — its canonical must appear in
            # at least one provider mapping.
            canon = opt["canonical_key"]
            assert any(v == canon for v in PROVIDER_MARKET_MAP.values())
            assert opt["canonical_side"] in {
                "yes", "no", "over", "under",
                "home", "away", "draw", "1x", "x2", "12",
            }


def test_side_label_for_resolution():
    assert side_label_for("HT BTTS", "yes") == "HT BTTS Yes"
    assert side_label_for("HT BTTS", "no") == "HT BTTS No"
    assert side_label_for("HT O/U 0.5", "under") == "HT Under 0.5"
    assert side_label_for("Over/Under 2.5", "over") == "Over 2.5 Goals"
    assert side_label_for("Both Teams to Score (BTTS)", "yes") == "BTTS Yes"
    # Non-split falls through to canonical display label.
    assert side_label_for("1X2", "home") == "1X2 Match Result"
    assert side_label_for("Over/Under 1.5", "over") == "Over/Under 1.5"


# ── AutopilotConfig defaults + round-trip ──────────────────────


def test_fresh_config_defaults_turn_off_ht_yes_and_ht_under():
    cfg = AutopilotConfig()
    # The two sides singled out by the spec start OFF.
    assert "HT BTTS Yes" in cfg.disabled_market_labels
    assert "HT Under 0.5" in cfg.disabled_market_labels
    # Everything else starts ON — the counterpart sides must still be
    # enabled so Autopilot can pick them.
    assert "HT BTTS No" not in cfg.disabled_market_labels
    assert "HT Over 0.5" not in cfg.disabled_market_labels
    # Canonical allowed_markets includes the HT keys now.
    assert "HT_BTTS" in cfg.allowed_markets
    assert "HT_OU_GOALS" in cfg.allowed_markets


def test_config_round_trip_disabled_markets():
    cfg = AutopilotConfig.from_dict({
        "min_confidence": 65.0,
        "disabled_market_labels": ["Over/Under 1.5", "HT BTTS Yes"],
    })
    assert cfg.disabled_market_labels == ["Over/Under 1.5", "HT BTTS Yes"]
    d = cfg.to_dict()
    assert d["disabled_market_labels"] == ["Over/Under 1.5", "HT BTTS Yes"]


def test_recompute_allowed_markets_full_cycle():
    # No disables → every canonical key stays.
    assert set(recompute_allowed_markets([])) == {
        "FT_1X2", "FT_OU_GOALS", "FT_BTTS", "FT_DNB",
        "FT_DOUBLE_CHANCE", "HT_BTTS", "HT_OU_GOALS",
    }
    # Disable every HT label → HT canonicals drop out.
    without_ht = set(recompute_allowed_markets([
        "HT BTTS Yes", "HT BTTS No", "HT Over 0.5", "HT Under 0.5",
    ]))
    assert "HT_BTTS" not in without_ht
    assert "HT_OU_GOALS" not in without_ht
    # Disabling only ONE OU label leaves FT_OU_GOALS alive — the
    # other OU labels still cover it.
    one_ou = set(recompute_allowed_markets(["Over/Under 1.5"]))
    assert "FT_OU_GOALS" in one_ou


# ── rank_candidates integration (THE critical regression) ──────


def test_ht_btts_no_and_ht_over_05_appear_when_ticked():
    """The whole point: fresh defaults must surface HT BTTS No AND
    HT Over 0.5 picks (both 'ticked' in the default config)."""
    cfg = AutopilotConfig(min_confidence=70.0)
    candidates = rank_candidates(_schedule_payload(), cfg)

    # Map (market_type, side-label) that made it through.
    seen = {(c.market_type, side_label_for(c.market_type, c.canonical_side))
             for c in candidates}

    # DEFAULTS keep HT BTTS No + HT Over 0.5 ENABLED.
    assert ("HT BTTS", "HT BTTS No") in seen, (
        "HT BTTS No must appear in candidates with the default config"
    )
    assert ("HT O/U 0.5", "HT Over 0.5") in seen, (
        "HT Over 0.5 must appear in candidates with the default config"
    )
    # Defaults turn HT BTTS Yes + HT Under 0.5 OFF.
    assert ("HT BTTS", "HT BTTS Yes") not in seen
    assert ("HT O/U 0.5", "HT Under 0.5") not in seen


def test_enable_ht_btts_yes_and_ht_under_05():
    """Un-ticking the defaults → those two sides appear too."""
    cfg = AutopilotConfig(
        min_confidence=70.0,
        disabled_market_labels=[],      # everything on
    )
    candidates = rank_candidates(_schedule_payload(), cfg)
    seen = {(c.market_type, side_label_for(c.market_type, c.canonical_side))
             for c in candidates}
    assert ("HT BTTS", "HT BTTS Yes") in seen
    assert ("HT O/U 0.5", "HT Under 0.5") in seen


def test_disable_over_under_15_keeps_over_25_goals():
    """Label-level filter is orthogonal across OU lines."""
    cfg = AutopilotConfig(
        min_confidence=70.0,
        disabled_market_labels=["Over/Under 1.5"] + list(DEFAULT_DISABLED_MARKET_LABELS),
    )
    candidates = rank_candidates(_schedule_payload(), cfg)
    labels = sorted({c.market_type for c in candidates})
    assert "Over/Under 1.5" not in labels
    # The OU 2.5 row with prediction "Over 2.5" still survives.
    assert "Over/Under 2.5" in labels
    assert "Over/Under 3.5" in labels


def test_disable_only_over_25_keeps_under_25():
    """Direction-level: disabling 'Over 2.5 Goals' must NOT drop
    the 'Under 2.5 Goals' pick from the same OU 2.5 market."""
    cfg = AutopilotConfig(
        min_confidence=70.0,
        disabled_market_labels=["Over 2.5 Goals"] + list(DEFAULT_DISABLED_MARKET_LABELS),
    )
    candidates = rank_candidates(_schedule_payload(), cfg)
    seen = {(c.market_type, c.canonical_side) for c in candidates}
    assert ("Over/Under 2.5", "over") not in seen
    assert ("Over/Under 2.5", "under") in seen


def test_odds_bonus_only_when_odds_are_from_provider():
    """2026-12-III — estimated odds must NOT contribute to the
    score bonus (model-circular)."""
    from copy import deepcopy
    payload = _schedule_payload()
    # Strip odds from the first market → estimate kicks in.
    payload["leagues"][0]["fixtures"][0]["markets"][0]["odds"] = None
    cfg = AutopilotConfig(min_confidence=70.0)
    out = rank_candidates(payload, cfg)
    estimated = [c for c in out
                  if c.evaluation_record.get("bookmaker_odds_source") == "estimated"]
    assert estimated, "fixture must emit at least one estimated-odds candidate"
    for c in estimated:
        # No edge bonus → selection_score equals conf * (1 + risk_bonus).
        risk_bonus = 0.05 if (c.risk_level or "").lower() == "low" else 0.0
        expected_base = round(c.confidence * (1.0 + risk_bonus), 4)
        assert c.score == expected_base, (
            f"estimated-odds candidate {c.market_type}/{c.pick_label} "
            f"got score {c.score}, expected base {expected_base}"
        )


def test_history_stats_blends_into_score():
    """Historical hit rate is folded into the selection_score when
    provided, and surfaces on the evaluation_record."""
    cfg = AutopilotConfig(min_confidence=70.0)
    hist = {
        ("Over/Under 2.5", "over"): {"hit_rate_pct": 100.0, "sample_size": 200},
    }
    with_hist = rank_candidates(_schedule_payload(), cfg, history_stats=hist)
    without = rank_candidates(_schedule_payload(), cfg)
    hot = next(
        c for c in with_hist
        if c.market_type == "Over/Under 2.5" and c.canonical_side == "over"
    )
    cold = next(
        c for c in without
        if c.market_type == "Over/Under 2.5" and c.canonical_side == "over"
    )
    assert hot.score > cold.score, "100% history must raise the score"
    assert hot.evaluation_record["historical_hit_rate_pct"] == 100.0
    assert hot.evaluation_record["historical_sample_size"] == 200
