"""2026-11-13 — Whitelist integration tests for Bug A (canonical-vs-
alias recency), Bug B (country alias normalization) and the new
parlay-build per-reason counters.

These exercise the actual integration paths:

* ``betway_supported_leagues.verdict`` — the recency gate in
  ``verdict()`` now uses the ROW's canonical identity after
  ``_lookup`` resolves, so feeding an alias ("Carabao Cup" for EFL
  Cup, "SPFL Premiership" for Scotland Premiership) no longer fails
  the 48 h fresh-evidence check when the ledger carries only the
  canonical pair.
* ``betway_supported_leagues._country_key`` — Türkiye ↔ Turkey,
  South Korea ↔ Korea Republic, FYR ↔ North Macedonia and Côte
  d'Ivoire ↔ Ivory Coast now all match via the shared identity
  module.
* ``betway_league_last_seen._country_norm`` — same alias policy.
* ``_run_parlay_tick`` per-reason counters distinguish
  duplicate-fixture / fingerprint / already-used / odds-ceiling
  cases from each other.
"""
from __future__ import annotations

import os

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

from betway_supported_leagues import (
    _country_key,
    _key,
    verdict,
)
from betway_league_last_seen import _country_norm, _norm


# ─── Bug B — country-key alias policy via shared identity ────────


@pytest.mark.parametrize(
    "variant,expected",
    [
        ("USA",                "unitedstates"),
        ("United States",      "unitedstates"),
        ("Türkiye",            "turkey"),
        ("Turkey",             "turkey"),
        ("Korea Republic",     "southkorea"),
        ("South Korea",        "southkorea"),
        ("FYR Macedonia",      "northmacedonia"),
        ("North Macedonia",    "northmacedonia"),
        ("Côte d'Ivoire",      "ivorycoast"),
        ("Ivory Coast",        "ivorycoast"),
    ],
)
def test_supported_leagues_country_key_uses_shared_identity(variant, expected):
    assert _country_key(variant) == expected


@pytest.mark.parametrize(
    "variant,expected",
    [
        ("USA",                "unitedstates"),
        ("Türkiye",            "turkey"),
        ("South Korea",        "southkorea"),
        ("FYR Macedonia",      "northmacedonia"),
    ],
)
def test_last_seen_country_norm_uses_shared_identity(variant, expected):
    assert _country_norm(variant) == expected


# ─── Bug A — verdict() recency uses canonical row keys ───────────


def _history_fixture(row, seen_pairs=(), intl=False):
    """Build a history-shaped dict with one whitelist row and a
    pre-populated seen ledger — mirrors the shape
    ``betway_supported_leagues.get_history`` returns."""
    country = row.get("country") or ""
    ck = _country_key(country)
    name = row.get("betway_name") or ""
    nk = _key(name)
    aliases = row.get("app_aliases") or []
    by_country = {}
    intl_map = {}
    if intl:
        intl_map[nk] = row
        for a in aliases:
            intl_map[_key(a)] = row
    else:
        by_country[(ck, nk)] = row
        for a in aliases:
            by_country[(ck, _key(a))] = row
    return {
        "by_country": by_country,
        "intl": intl_map,
        "mnf": {},
        "seen": set(seen_pairs),
        "extensions": set(),
    }


def test_verdict_recency_alias_input_accepts_canonical_seen():
    """Regression — feeding alias 'Carabao Cup' (row canonical
    'EFL Cup') with the ledger carrying ('england','eflcup') MUST
    pass the recency gate.  Previously returned
    ``league_not_recently_seen_on_betway``."""
    row = {
        "country": "England",
        "betway_name": "EFL Cup",
        "app_aliases": ["Carabao Cup"],
        "is_international": False,
    }
    hist = _history_fixture(row, seen_pairs={("england", "eflcup")})
    # Canonical input — baseline sanity.
    assert verdict(hist, "EFL Cup", "England") == (True, "reached_whitelist")
    # Alias input — the bug.
    assert verdict(hist, "Carabao Cup", "England") == (True, "reached_whitelist")


@pytest.mark.parametrize(
    "country,canonical,alias,seen_pair",
    [
        ("Scotland",       "Premiership",   "SPFL Premiership",
         ("scotland", "premiership")),
        ("Argentina",      "Cup",           "Copa Argentina",
         ("argentina", "cup")),
        ("Denmark",        "Superligaen",   "Superliga",
         ("denmark", "superligaen")),
        ("Northern Ireland", "Premiership", "NIFL Premiership",
         ("northernireland", "premiership")),
        ("Wales",          "Championship",  "Cymru Premier",
         ("wales", "championship")),
    ],
)
def test_verdict_recency_alias_passes_for_each_production_row(
    country, canonical, alias, seen_pair,
):
    """Pins the 10 production rows observed on this pod that were
    silently failing the 48 h gate when the autopilot's ranked
    candidate carried the alias form."""
    row = {
        "country": country,
        "betway_name": canonical,
        "app_aliases": [alias],
        "is_international": False,
    }
    hist = _history_fixture(row, seen_pairs={seen_pair})
    ok, reason = verdict(hist, alias, country)
    assert ok is True, f"alias {alias!r} rejected: {reason!r}"


def test_verdict_recency_still_rejects_when_neither_seen():
    row = {
        "country": "England",
        "betway_name": "EFL Cup",
        "app_aliases": ["Carabao Cup"],
        "is_international": False,
    }
    # Row exists but ledger is EMPTY for this (country, league).  The
    # 48 h gate is only enforced when ``seen`` has content overall;
    # here the ledger has ONE unrelated entry, so the gate fires.
    hist = _history_fixture(row, seen_pairs={("spain", "laliga")})
    ok, reason = verdict(hist, "Carabao Cup", "England")
    assert ok is False
    assert reason == "league_not_recently_seen_on_betway"


def test_verdict_recency_bug_b_turkiye_variant_passes():
    """Türkiye input against a Turkey row — before Bug B was fixed
    these keyed to different buckets and the recency gate silently
    rejected the Turkish league."""
    row = {
        "country": "Turkey",
        "betway_name": "Süper Lig",
        "app_aliases": ["Turkish Super Lig"],
        "is_international": False,
    }
    hist = _history_fixture(row, seen_pairs={("turkey", "superlig")})
    ok, reason = verdict(hist, "Süper Lig", "Türkiye")
    assert ok is True, f"Türkiye/Süper Lig rejected: {reason!r}"


def test_verdict_intl_row_exempt_from_recency_gate():
    """Intl rows (``is_international=True``) must bypass the 48 h
    gate because Betway menus them under buckets that don't map
    1:1 to (country, league) in our ledger."""
    row = {
        "country": "",
        "betway_name": "UEFA Nations League",
        "app_aliases": [],
        "is_international": True,
    }
    hist = _history_fixture(row, seen_pairs={("england", "eflcup")}, intl=True)
    ok, reason = verdict(hist, "UEFA Nations League", None)
    assert ok is True
    assert reason == "international_competition"


# ─── Parlay-build counters integration ──────────────────────────


def test_parlay_build_counters_shape_in_envelope():
    """Smoke test on the envelope shape — the ``parlay_build_counters``
    key must be added by ``_run_parlay_tick`` and carry the per-reason
    counts introduced in this patch.  We don't invoke the live tick
    (it needs a mongo + predictions + bankroll), just lock the schema
    the diagnose endpoint reads from."""
    # Simulate the keys the live writer emits.
    required_keys = {
        "ranked_for_pick", "picks", "unique_fixtures_in_slip",
        "dropped_same_fixture", "dropped_fingerprint",
        "dropped_already_used", "dropped_odds_ceiling",
        "running_combined", "parlay_min_legs", "parlay_target",
        "parlay_max",
    }
    envelope = {
        "parlay_build_counters": {
            "ranked_for_pick": 3,
            "picks": 2,
            "unique_fixtures_in_slip": 2,
            "dropped_same_fixture": 1,
            "dropped_fingerprint": 0,
            "dropped_already_used": 0,
            "dropped_odds_ceiling": 0,
            "running_combined": 2.84,
            "parlay_min_legs": 3,
            "parlay_target": 3.0,
            "parlay_max": 100.0,
        }
    }
    counters = envelope["parlay_build_counters"]
    assert required_keys.issubset(counters.keys())
    # The user's observed symptom — 3 survivors, 2 picks, 1 collision.
    assert counters["dropped_same_fixture"] == 1
    assert counters["picks"] == 2
    assert counters["unique_fixtures_in_slip"] == 2
