"""Iter 205g — "Who's dominating" 50/50 fake-data bug fix.

Verifies:
* `_calc_lmi` no longer defaults `ball_possession` to 50 → empty stats
  block now yields LMI 0, not 0.075 (which caused the fake 50/50).
* `build_halftime_triggers` falls back to BetsAPI when API-Sports has
  no stats (live data still real even on lower-tier matches).
* `build_halftime_triggers` merges both providers per-metric (max wins)
  when both have data.
"""
from unittest.mock import patch

from halftime_lmi import _calc_lmi, build_halftime_triggers


# ── 50/50 bug fix ───────────────────────────────────────────────────────

def test_empty_stats_yields_zero_lmi_not_half():
    """The single most important regression — empty stats must NOT
    produce equal positive LMI on both sides."""
    assert _calc_lmi({}) == 0.0


def test_missing_possession_contributes_zero():
    stats = {
        "dangerous_attacks": 20, "shots_on_target": 1,
        "attacks": 30, "total_shots": 3,
        # Note: no ball_possession key
    }
    lmi = _calc_lmi(stats)
    # Computed without the spurious +0.075 possession default.
    # da=0.20 → 0.3*0.20=0.06; sot=0.1 → 0.25*0.1=0.025; poss=0;
    # attacks=0.20 → 0.15*0.20=0.030; total_shots=0.15 → 0.15*0.15=0.0225
    # Total ≈ 0.137
    assert 0.13 <= lmi <= 0.14


def test_explicit_possession_uses_real_value():
    stats = {"ball_possession": 62}
    lmi = _calc_lmi(stats)
    # Only possession contributes — 0.15 * 0.62 = 0.093
    assert 0.09 <= lmi <= 0.10


# ── BetsAPI fallback ────────────────────────────────────────────────────

_LIVE_FX = {
    "fixture": {"id": 9999, "status": {"short": "2H", "elapsed": 67}},
    "teams":   {"home": {"id": 11, "name": "Kumu"}, "away": {"id": 22, "name": "KoPa"}},
    "goals":   {"home": 0, "away": 1},
    "score":   {"halftime": {"home": 0, "away": 1}},
}


def test_bets_fallback_used_when_api_sports_empty():
    """When API-Sports has no stats for a low-tier match, the engine
    must pick up BetsAPI numbers and the dominance bar must be real."""
    bets_block = {
        0: {"dangerous_attacks": 55, "shots_on_target": 4, "ball_possession": 58,
            "attacks": 105, "total_shots": 9},
        1: {"dangerous_attacks": 22, "shots_on_target": 1, "ball_possession": 42,
            "attacks": 70,  "total_shots": 4},
    }
    with patch("halftime_lmi._fetch_live_fixture", return_value=_LIVE_FX), \
         patch("halftime_lmi._fetch_fixture_statistics", return_value={}), \
         patch("betsapi_live_stats.fetch_live_stats_for", return_value=bets_block):
        payload = build_halftime_triggers("k", 9999)
    assert payload["data_source"] == "betsapi"
    assert payload["lmi"]["home"] > 0
    assert payload["lmi"]["away"] > 0
    # Home dominated → home LMI must exceed away.
    assert payload["lmi"]["home"] > payload["lmi"]["away"]
    # And the stats block now carries real numbers, not zeros.
    assert payload["stats"]["home"]["dangerous_attacks"] == 55
    assert payload["stats"]["away"]["shots_on_target"] == 1


def test_merge_prefers_higher_provider_signal_per_metric():
    as_stats = {
        11: {"dangerous_attacks": 30, "shots_on_target": 2, "ball_possession": 55},
        22: {"dangerous_attacks": 25, "shots_on_target": 1, "ball_possession": 45},
    }
    bets_block = {
        0: {"dangerous_attacks": 50, "shots_on_target": 1, "ball_possession": 0},
        1: {"dangerous_attacks": 15, "shots_on_target": 3, "ball_possession": 0},
    }
    with patch("halftime_lmi._fetch_live_fixture", return_value=_LIVE_FX), \
         patch("halftime_lmi._fetch_fixture_statistics", return_value=as_stats), \
         patch("betsapi_live_stats.fetch_live_stats_for", return_value=bets_block):
        payload = build_halftime_triggers("k", 9999)
    assert payload["data_source"] == "api_sports+betsapi"
    # Max per metric should win.
    assert payload["stats"]["home"]["dangerous_attacks"] == 50  # bets > AS
    assert payload["stats"]["away"]["shots_on_target"] == 3     # bets > AS
    # Possession from API-Sports kept (BetsAPI sent 0).
    assert payload["stats"]["home"]["ball_possession"] == 55
    assert payload["stats"]["away"]["ball_possession"] == 45


def test_no_50_50_when_both_providers_silent():
    """If neither API-Sports nor BetsAPI has stats, LMI must be 0/0,
    NOT 0.075/0.075.  The frontend then renders the empty-state."""
    with patch("halftime_lmi._fetch_live_fixture", return_value=_LIVE_FX), \
         patch("halftime_lmi._fetch_fixture_statistics", return_value={}), \
         patch("betsapi_live_stats.fetch_live_stats_for", return_value=None):
        payload = build_halftime_triggers("k", 9999)
    assert payload["lmi"]["home"] == 0.0
    assert payload["lmi"]["away"] == 0.0
    assert payload["data_source"] == "api_sports"
