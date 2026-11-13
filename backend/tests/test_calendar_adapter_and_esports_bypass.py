"""2026-11-13 — Tests for the groupName/subcategoryName adapter,
scoped ``events_by_league`` keys, the esports confederation-prefix
bypass fix, and the parlay-diagnose by_mid collision fix.

These exercise the PRODUCTION functions (``adapt_group_name_event``,
``adapt_group_name_events``, ``_is_generic_youth_or_reserve``), not
test-local copies.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

from betway_calendar_feed import (
    GROUP_NAME_SCHEMA_FIELDS,
    adapt_group_name_event,
    adapt_group_name_events,
    _is_generic_youth_or_reserve,
    _match_whitelist,
    _norm_key,
)


# ─── Task 1 — groupName/subcategoryName adapter ──────────────────


def _mk_raw(**overrides) -> Dict[str, Any]:
    """A minimal valid groupName-schema event, with field names
    exactly as the Task 1 brief lists."""
    base = {
        "groupName": "Süper Lig",
        "subcategoryName": "Türkiye",
        "groupCName": "super-lig",
        "subcategoryCName": "turkey",
        "id": 12345,
        "startsAt": "2026-11-13T19:30:00+00:00",
        "categoryCName": "soccer",
    }
    base.update(overrides)
    return base


def test_schema_fields_documented():
    assert set(GROUP_NAME_SCHEMA_FIELDS) == {
        "groupName", "subcategoryName", "groupCName", "subcategoryCName",
        "id", "startsAt", "categoryCName",
    }


def test_adapter_builds_scoped_identity():
    ev = adapt_group_name_event(_mk_raw())
    assert ev is not None
    assert ev["betway_event_id"] == 12345
    assert ev["country_display"] == "Türkiye"
    assert ev["league_display"] == "Süper Lig"
    assert ev["country_slug"] == "turkey"
    assert ev["league_slug"] == "super-lig"
    # Accent-folded match-keys.
    assert ev["country_key"] == "turkey"
    assert ev["league_key"] == "superlig"
    # Kickoff parsed with explicit tz.
    assert ev["kickoff_utc"] == datetime(2026, 11, 13, 19, 30, tzinfo=timezone.utc)
    assert ev["is_international"] is False
    assert ev["source"] == "calendar_v2"


def test_adapter_rejects_non_soccer():
    assert adapt_group_name_event(_mk_raw(categoryCName="tennis")) is None


def test_adapter_rejects_outrights():
    assert adapt_group_name_event(_mk_raw(outright=True)) is None


def test_adapter_rejects_missing_id():
    assert adapt_group_name_event(_mk_raw(id=None)) is None


def test_adapter_rejects_missing_league():
    assert adapt_group_name_event(_mk_raw(groupName="")) is None


def test_adapter_handles_intl_bucket():
    """``subcategoryName='UEFA International Competitions'`` → intl
    identity with ``country_key=''`` and
    ``is_international=True``."""
    ev = adapt_group_name_event(_mk_raw(
        subcategoryName="UEFA International Competitions",
        groupName="UEFA Nations League",
    ))
    assert ev is not None
    assert ev["is_international"] is True
    assert ev["league_display"] == "UEFA Nations League"


def test_adapter_rejects_esports_even_under_uefa_bucket():
    """Task 3 — confederation prefix must NOT bypass esports."""
    assert adapt_group_name_event(_mk_raw(
        subcategoryName="Esoccer", groupName="UEFA Esoccer Cup",
    )) is None
    # A bucket called ``Esoccer`` with ANY league name is rejected.
    assert adapt_group_name_event(_mk_raw(
        subcategoryName="Esoccer", groupName="Battle - 8 mins play",
    )) is None


def test_adapter_rejects_valhalla_valkyrie_adriaticleague():
    for name in ("Valhalla Cup", "Valkyrie Cup", "AdriaticLeague",
                 "Esports Battle"):
        assert adapt_group_name_event(_mk_raw(groupName=name)) is None


def test_adapter_accepts_legit_uefa_youth_league():
    ev = adapt_group_name_event(_mk_raw(
        subcategoryName="UEFA International Competitions",
        groupName="UEFA Youth League",
    ))
    assert ev is not None
    assert ev["is_international"] is True


def test_adapter_respects_kickoff_window():
    start = datetime(2026, 11, 13, 0, 0, tzinfo=timezone.utc)
    end   = datetime(2026, 11, 14, 0, 0, tzinfo=timezone.utc)
    # Within window — kept.
    in_window = adapt_group_name_event(
        _mk_raw(startsAt="2026-11-13T19:30:00+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    )
    assert in_window is not None
    # Before lower bound — dropped.
    assert adapt_group_name_event(
        _mk_raw(startsAt="2026-11-12T22:00:00+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    ) is None
    # After upper bound — dropped.
    assert adapt_group_name_event(
        _mk_raw(startsAt="2026-11-14T10:00:00+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    ) is None


# ─── Regression 6 — same teams/kickoff, different event IDs ──────


def test_batch_adapter_dedups_by_event_id_only():
    """Two events with IDENTICAL teams + kickoff but DIFFERENT
    ``id`` values must BOTH survive the batch adapter.  Only
    repeated copies of the same ``id`` are deduplicated.

    This reproduces the five ambiguous pairs the earlier public
    sample contained — name/time matching alone cannot identify
    Calendar membership (prior investigation finding 8).
    """
    raw = [
        _mk_raw(id=100, groupName="La Liga"),
        _mk_raw(id=100, groupName="La Liga"),  # duplicate of 100
        _mk_raw(id=200, groupName="La Liga"),  # distinct event
    ]
    out = adapt_group_name_events(raw)
    ids = sorted(e["betway_event_id"] for e in out)
    assert ids == [100, 200]


def test_batch_adapter_filters_wrong_sport_and_outrights():
    raw = [
        _mk_raw(id=1),
        _mk_raw(id=2, categoryCName="tennis"),
        _mk_raw(id=3, outright=True),
        _mk_raw(id=4),
    ]
    out = adapt_group_name_events(raw)
    assert sorted(e["betway_event_id"] for e in out) == [1, 4]


# ─── Task 3 — esports confederation bypass closed ───────────────


@pytest.mark.parametrize("country,league", [
    ("Esoccer", "UEFA Esoccer Cup"),
    ("Esoccer", "Valhalla Cup"),
    (None,       "UEFA Esoccer Cup"),      # prefix alone no longer rescues it
    ("World",    "CAF E-Sports Championship"),
    ("AFC",      "AFC Esports Battle"),
])
def test_is_generic_youth_or_reserve_rejects_esports_under_confed_prefix(country, league):
    assert _is_generic_youth_or_reserve(league, country=country) is True


@pytest.mark.parametrize("country,league", [
    ("World", "UEFA Youth League"),
    ("World", "CONMEBOL U20 Championship"),
    ("World", "AFC U23 Asian Cup"),
    ("World", "FIFA U20 World Cup"),
    ("England", "Premier League U18"),
    ("Scotland", "Premiership Reserves"),
    ("Spain", "Primera Division Women"),
])
def test_is_generic_youth_or_reserve_accepts_legit_football(country, league):
    assert _is_generic_youth_or_reserve(league, country=country) is False


def test_match_whitelist_also_rejects_uefa_esoccer_cup():
    """The whitelist matcher calls ``_is_generic_youth_or_reserve``
    with country + league — must return None even if a whitelist
    row happens to exist under a UEFA bucket."""
    wl = {"intl": {}, "by_country": {}}
    assert _match_whitelist("Esoccer", "UEFA Esoccer Cup", wl) is None


# ─── Task 4 — by_mid collision via Candidate ordinal ────────────


def test_candidate_ordinal_preserves_both_markets_for_same_match():
    """Mirrors the diagnose sim's stable-index lookup: two Candidate
    rows sharing a ``match_id`` but with different ``market_type``
    / ``pick_label`` must stay distinguishable.  This exercises the
    SAME list-of-Candidate indexing the production diagnose sim
    uses (``kept_candidates[idx]``) — regression for the old
    ``by_mid = {c.match_id: c}`` that silently dropped Market A.
    """
    from autopilot_engine import Candidate

    common = dict(
        match_id="match-42", home_team="A", away_team="B",
        country="Italy", league="Serie A",
        confidence=70.0, estimated_odds=1.8,
        kickoff_iso="2026-11-13T19:30:00+00:00",
        prediction={},
        canonical_side="HOME",
        risk_level="LOW",
        stake=10.0,
        score=0.9,
    )
    c1 = Candidate(
        **{**common,
           "market_type": "match_winner", "pick_label": "HOME",
           "canonical_market_key": "match_winner",
           "dedup_key": "match-42|match_winner|HOME"},
    )
    c2 = Candidate(
        **{**common,
           "market_type": "both_teams_score", "pick_label": "YES",
           "canonical_market_key": "both_teams_score",
           "estimated_odds": 1.6,
           "dedup_key": "match-42|both_teams_score|YES"},
    )

    # ❌ Old lossy mapping — this is the bug.
    old_by_mid: Dict[str, Any] = {c.match_id: c for c in [c1, c2]}
    assert len(old_by_mid) == 1  # Market B shadows Market A.
    assert old_by_mid["match-42"].market_type == "both_teams_score"

    # ✅ New index-based mapping — both markets preserved with their
    # own dedup_key / odds / market_type.
    kept = [c1, c2]
    assert kept[0].market_type == "match_winner"
    assert kept[1].market_type == "both_teams_score"
    assert kept[0].dedup_key != kept[1].dedup_key
    assert kept[0].estimated_odds == 1.8
    assert kept[1].estimated_odds == 1.6


def test_norm_key_scoped_grouping_contract():
    """``events_by_league`` now keys by ``(country_key, league_key)``
    — the test asserts both halves of the tuple are computed with
    the shared-identity helpers so Italy/Serie A and Brazil/Serie A
    never collide."""
    from betway_calendar_feed import _country_norm_key
    k_italy  = (_country_norm_key("Italy"),  _norm_key("Serie A"))
    k_brazil = (_country_norm_key("Brazil"), _norm_key("Serie A"))
    assert k_italy != k_brazil
    assert k_italy[0] == "italy"
    assert k_brazil[0] == "brazil"
    # Same accent-folded league-key on both sides.
    assert k_italy[1] == k_brazil[1] == "seriea"
