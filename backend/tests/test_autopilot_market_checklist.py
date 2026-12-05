"""2026-12 — Regression for the per-label Autopilot market checklist.

Covers:
  * AUTOPILOT_MARKET_OPTIONS catalogue: one entry per canonical
    label (aliases collapsed), groups wired correctly.
  * AutopilotConfig persists disabled_market_labels through
    from_dict/to_dict.
  * rank_candidates:
      – empty list behaves exactly as today (regression guard),
      – disabling "Over/Under 1.5" still keeps "Over/Under 2.5",
      – the label filter runs AFTER allowed_markets and can only
        narrow eligibility.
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
    PROVIDER_MARKET_MAP,
    rank_candidates,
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
                    {"market_type": "Over/Under 3.5",
                     "prediction": "Under 3.5", "confidence": 72.0,
                     "odds": 1.80, "risk_level": "Low"},
                    {"market_type": "1X2 Match Result",
                     "prediction": "Home", "confidence": 74.0,
                     "odds": 2.10, "risk_level": "Medium"},
                    {"market_type": "Both Teams to Score (BTTS)",
                     "prediction": "Yes", "confidence": 71.0,
                     "odds": 1.75, "risk_level": "Medium"},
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
    assert "BTTS" not in labels
    assert "Both Teams to Score (BTTS)" in labels
    assert "HT O/U 0.5" not in labels
    assert "HT Over/Under 0.5" in labels
    # Over/Under 1.5 / 2.5 / 3.5 are DISTINCT entries even though
    # they all map to FT_OU_GOALS — that's the whole point of the
    # label-level filter.
    assert {"Over/Under 1.5", "Over/Under 2.5", "Over/Under 3.5"}.issubset(labels)


def test_market_options_groups_wire_correctly():
    by_label = {o["label"]: o for o in AUTOPILOT_MARKET_OPTIONS}
    assert by_label["1X2 Match Result"]["group"] == "full_time"
    assert by_label["Over/Under 2.5"]["group"] == "goals"
    assert by_label["Both Teams to Score (BTTS)"]["group"] == "goals"
    assert by_label["HT Over/Under 0.5"]["group"] == "half_time"
    assert by_label["HT BTTS"]["group"] == "half_time"


def test_market_options_canonical_keys_match_provider_map():
    for opt in AUTOPILOT_MARKET_OPTIONS:
        assert PROVIDER_MARKET_MAP[opt["label"]] == opt["canonical_key"]


# ── AutopilotConfig round-trip ──────────────────────────────────


def test_config_round_trip_disabled_markets():
    cfg = AutopilotConfig.from_dict({
        "min_confidence": 65.0,
        "disabled_market_labels": ["Over/Under 1.5", "HT BTTS"],
    })
    assert cfg.disabled_market_labels == ["Over/Under 1.5", "HT BTTS"]
    d = cfg.to_dict()
    assert d["disabled_market_labels"] == ["Over/Under 1.5", "HT BTTS"]
    # Default = empty list (regression guard — today's behaviour).
    assert AutopilotConfig().disabled_market_labels == []


# ── rank_candidates filter integration ──────────────────────────


def test_rank_candidates_empty_disabled_list_is_regression_safe():
    """Empty list = same ranking as before the feature."""
    cfg = AutopilotConfig(min_confidence=70.0)
    assert cfg.disabled_market_labels == []
    candidates = rank_candidates(_schedule_payload(), cfg)
    labels = sorted({c.market_type for c in candidates})
    # Every FT market in the fixture passes the confidence floor.
    assert "Over/Under 1.5" in labels
    assert "Over/Under 2.5" in labels
    assert "1X2 Match Result" in labels


def test_rank_candidates_disable_over_under_15_keeps_25():
    """Toggling off ONE OU label must not affect the others."""
    cfg = AutopilotConfig(
        min_confidence=70.0,
        disabled_market_labels=["Over/Under 1.5"],
    )
    candidates = rank_candidates(_schedule_payload(), cfg)
    labels = sorted({c.market_type for c in candidates})
    assert "Over/Under 1.5" not in labels
    assert "Over/Under 2.5" in labels, (
        "Disabling OU 1.5 must not drag OU 2.5 off the slate — "
        "they share the FT_OU_GOALS canonical, but the UI toggle "
        "operates at LABEL level."
    )
    assert "Over/Under 3.5" in labels


def test_rank_candidates_label_filter_runs_after_allowed_markets():
    """Disabled labels can only narrow; disabling a label whose
    canonical key is NOT in allowed_markets is a no-op (because
    the candidate was already filtered out upstream)."""
    cfg = AutopilotConfig(
        min_confidence=70.0,
        # Remove FT_OU_GOALS entirely from the canonical list.
        allowed_markets=["FT_1X2", "FT_BTTS"],
        disabled_market_labels=["Over/Under 2.5"],
    )
    candidates = rank_candidates(_schedule_payload(), cfg)
    labels = sorted({c.market_type for c in candidates})
    assert "Over/Under 2.5" not in labels     # removed upstream anyway
    assert "Over/Under 1.5" not in labels     # same reason
    assert "1X2 Match Result" in labels
    assert "Both Teams to Score (BTTS)" in labels


def test_rank_candidates_disable_all_ou_labels_keeps_other_markets():
    """Disabling every OU label must still leave 1X2 + BTTS alive."""
    cfg = AutopilotConfig(
        min_confidence=70.0,
        disabled_market_labels=[
            "Over/Under 1.5", "Over/Under 2.5", "Over/Under 3.5",
        ],
    )
    candidates = rank_candidates(_schedule_payload(), cfg)
    labels = sorted({c.market_type for c in candidates})
    assert "Over/Under 1.5" not in labels
    assert "Over/Under 2.5" not in labels
    assert "Over/Under 3.5" not in labels
    assert "1X2 Match Result" in labels
    assert "Both Teams to Score (BTTS)" in labels
