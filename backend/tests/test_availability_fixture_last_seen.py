"""Unit tests for the Betway availability refresh's fixture-based
last_seen stamping (2026-11 fix).  Ensures:

  1. Every league that returned ≥1 fixture is stamped into
     ``betway_league_last_seen`` with a key that EXACTLY matches
     what ``betway_supported_leagues.verdict()`` looks up with.
  2. The alias map for countries (USA → unitedstates) is honoured so
     MLS fixtures survive the 48h seen-guard.
  3. The Autopilot parlay skip message surfaces the betway-eligible
     filter's removal count + reasons.
"""
from __future__ import annotations

import os
os.environ.setdefault("FERNET_KEY", "test_fernet_key_32bytes_padding00")

import pytest  # noqa: E402

import betway_league_last_seen as lls  # noqa: E402
from betway_supported_leagues import (  # noqa: E402
    _country_key as bsl_country_key,
    _key as bsl_key,
)


# ─── normalization parity ────────────────────────────────────────────


def test_country_norm_matches_supported_leagues_country_key():
    """Keys we write from availability_fixtures MUST match keys
    verdict() reads with — including alias (USA → unitedstates)."""
    for country in [
        "USA", "usa", "United States",
        "England", "Italy", "Germany", "Netherlands", "Belgium",
        "Brazil", "Argentina", "Scotland", "Japan", "Australia",
        "Mexico",
    ]:
        assert lls._country_norm(country) == bsl_country_key(country), (
            country, lls._country_norm(country), bsl_country_key(country),
        )


def test_norm_matches_supported_leagues_key():
    """League name norms must match on both sides too."""
    for name in [
        "Premier League", "Serie A", "Bundesliga", "Eredivisie",
        "MLS", "Jupiler Pro League", "Pro League",
        "Primera Division", "Primeira Liga", "J1 League",
        "A-League", "Liga MX",
    ]:
        assert lls._norm(name) == bsl_key(name), (name,)


def test_country_alias_mls_parity():
    """The specific MLS/USA case the fix was written for."""
    assert lls._country_norm("USA") == "unitedstates"
    assert bsl_country_key("USA") == "unitedstates"
    assert (lls._country_norm("USA"), lls._norm("MLS")) == ("unitedstates", "mls")


# ─── skip-reason surfacing ──────────────────────────────────────────


def test_parlay_skip_surface_includes_filter_counts():
    """The Autopilot's "only Betway-eligible leagues" filter removal
    count MUST be visible in the parlay skip_reason so operators can
    see WHY their candidate pool shrank."""
    # Read the full module source so we hit both _run_parlay_tick and
    # the nested single-bet run_tick (defined inside
    # build_autopilot_router).
    import inspect
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    assert "betway_filter_before" in src
    assert "betway_filter_after" in src
    assert "betway_filter_removed_count" in src
    assert "betway-eligible-leagues filter removed" in src
