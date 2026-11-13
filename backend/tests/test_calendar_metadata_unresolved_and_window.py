"""2026-02 — Tighter metadata handling.

Two policy tightenings:

1. ``_match_whitelist`` — a DOMESTIC-looking fixture (non-intl row)
   with no / unresolvable country returns ``None``.  The previous
   league-only fallback that returned the single matching row
   (``Ligue 1`` → France because France was the sole candidate) is
   removed: guessing from the whitelist's uniqueness corrupts
   country-specific availability (a bare Algerian "Ligue 1" is NOT
   France).  International competitions legitimately have no
   sovereign country and still resolve via the ``intl`` dict.

2. ``adapt_group_name_event`` — when ANY window bound is requested
   (``date_window_start_utc`` or ``date_window_end_utc`` is given),
   the raw event MUST carry a parseable ``startsAt``.  Missing or
   invalid kickoffs no longer slip through the filter.  Comparisons
   are timezone-aware; the interval is half-open [start, end).

These tests pin the new behaviour and the five explicit cases the
brief asked for: missing country, ambiguous country, invalid
kickoff, missing kickoff, and both window boundaries.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

from betway_calendar_feed import (
    _match_whitelist,
    _norm_key,
    _country_norm_key,
    adapt_group_name_event,
)


def _wl(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    wl: Dict[str, Any] = {"intl": {}, "by_country": {}}
    for row in rows:
        bw_key = _norm_key(row["betway_name"])
        if row.get("is_international"):
            wl["intl"][bw_key] = row
        else:
            ck = _country_norm_key(row.get("country"))
            wl["by_country"][(ck, bw_key)] = row
    return wl


# ────────────────── 1. country resolution ──────────────────


def test_missing_country_domestic_returns_none_even_with_single_candidate():
    """Only France has a Ligue 1 row.  A countryless "Ligue 1"
    fixture must NOT be silently promoted to France: the whitelist's
    uniqueness is not evidence that this fixture belongs to France.
    """
    wl = _wl([
        {"country": "France", "betway_name": "Ligue 1", "app_aliases": [],
         "is_international": False},
    ])
    assert _match_whitelist(None, "Ligue 1", wl) is None
    assert _match_whitelist("", "Ligue 1", wl) is None


def test_ambiguous_country_domestic_returns_none():
    """Serie A exists for Italy AND Brazil.  A countryless "Serie A"
    must return None (no guessing), same as before."""
    wl = _wl([
        {"country": "Italy", "betway_name": "Serie A", "app_aliases": [],
         "is_international": False},
        {"country": "Brazil", "betway_name": "Serie A", "app_aliases": [],
         "is_international": False},
    ])
    assert _match_whitelist(None, "Serie A", wl) is None


def test_missing_country_international_still_resolves():
    """International competitions have no sovereign country — the
    ``intl`` dict matches on league key alone, preserving policy."""
    wl = _wl([
        {"country": None, "betway_name": "UEFA Nations League",
         "app_aliases": [], "is_international": True},
    ])
    row = _match_whitelist(None, "UEFA Nations League", wl)
    assert row is not None
    assert row.get("is_international") is True


def test_authoritative_country_still_resolves_correctly():
    """Sanity: an authoritative country still maps to the right row."""
    wl = _wl([
        {"country": "France", "betway_name": "Ligue 1", "app_aliases": [],
         "is_international": False},
        {"country": "Algeria", "betway_name": "Ligue 1", "app_aliases": [],
         "is_international": False},
    ])
    row_fr = _match_whitelist("France", "Ligue 1", wl)
    assert row_fr is not None
    assert row_fr.get("country") == "France"
    row_dz = _match_whitelist("Algeria", "Ligue 1", wl)
    assert row_dz is not None
    assert row_dz.get("country") == "Algeria"


# ────────────────── 2. adapter kickoff & window ──────────────────


def _raw(**overrides) -> Dict[str, Any]:
    base = {
        "groupName": "Serie A", "subcategoryName": "Italy",
        "groupCName": "serie-a", "subcategoryCName": "italy",
        "id": 1, "startsAt": "2026-02-10T19:30:00+00:00",
        "categoryCName": "soccer",
    }
    base.update(overrides)
    return base


def test_adapter_rejects_invalid_kickoff_when_window_requested():
    """``startsAt="not-a-date"`` with ANY window bound → rejected."""
    start = datetime(2026, 2, 10, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 2, 11, 0, 0, tzinfo=timezone.utc)
    assert adapt_group_name_event(
        _raw(startsAt="not-a-date"),
        date_window_start_utc=start,
        date_window_end_utc=end,
    ) is None
    # also when only one bound is given
    assert adapt_group_name_event(
        _raw(startsAt="not-a-date"),
        date_window_start_utc=start,
    ) is None
    assert adapt_group_name_event(
        _raw(startsAt="2026-99-99T25:61:00+00:00"),
        date_window_end_utc=end,
    ) is None


def test_adapter_rejects_missing_kickoff_when_window_requested():
    """``startsAt`` missing or empty with ANY window bound → rejected."""
    end = datetime(2026, 2, 11, 0, 0, tzinfo=timezone.utc)
    assert adapt_group_name_event(
        _raw(startsAt=None),
        date_window_end_utc=end,
    ) is None
    assert adapt_group_name_event(
        _raw(startsAt=""),
        date_window_end_utc=end,
    ) is None
    # Non-string types count as missing.
    assert adapt_group_name_event(
        _raw(startsAt=1_700_000_000),
        date_window_end_utc=end,
    ) is None


def test_adapter_allows_missing_kickoff_when_no_window_requested():
    """Without a window, missing kickoff is still allowed (pre-
    existing contract — the identity itself is valid).  Window
    enforcement is opt-in by the caller."""
    ev = adapt_group_name_event(_raw(startsAt=None))
    assert ev is not None
    assert ev["kickoff_utc"] is None
    assert ev["betway_event_id"] == 1


def test_adapter_lower_bound_is_inclusive():
    """[start, end) — kickoff exactly on ``start`` is KEPT."""
    start = datetime(2026, 2, 10, 19, 30, tzinfo=timezone.utc)
    end = datetime(2026, 2, 11, 0, 0, tzinfo=timezone.utc)
    ev = adapt_group_name_event(
        _raw(startsAt="2026-02-10T19:30:00+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    )
    assert ev is not None
    # Exactly one second before start — dropped.
    assert adapt_group_name_event(
        _raw(startsAt="2026-02-10T19:29:59+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    ) is None


def test_adapter_upper_bound_is_exclusive():
    """[start, end) — kickoff exactly on ``end`` is DROPPED."""
    start = datetime(2026, 2, 10, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 2, 11, 0, 0, tzinfo=timezone.utc)
    # Exactly on end — dropped.
    assert adapt_group_name_event(
        _raw(startsAt="2026-02-11T00:00:00+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    ) is None
    # One second before end — kept.
    ev = adapt_group_name_event(
        _raw(startsAt="2026-02-10T23:59:59+00:00"),
        date_window_start_utc=start, date_window_end_utc=end,
    )
    assert ev is not None


def test_adapter_accepts_tznaive_bounds_and_coerces_to_utc():
    """If the caller passes tz-naive bounds, the adapter must still
    behave deterministically by coercing them to UTC — comparisons
    are then unambiguous (no ``offset-naive vs offset-aware``
    TypeError)."""
    start_naive = datetime(2026, 2, 10, 0, 0)       # tz-naive
    end_naive = datetime(2026, 2, 11, 0, 0)         # tz-naive
    ev = adapt_group_name_event(
        _raw(startsAt="2026-02-10T19:30:00+00:00"),
        date_window_start_utc=start_naive,
        date_window_end_utc=end_naive,
    )
    assert ev is not None
    # Kickoff outside → still rejected, no exception raised.
    assert adapt_group_name_event(
        _raw(startsAt="2026-02-12T00:00:00+00:00"),
        date_window_start_utc=start_naive,
        date_window_end_utc=end_naive,
    ) is None


def test_adapter_parses_tznaive_kickoff_as_utc():
    """A tz-naive ISO kickoff is interpreted as UTC (documented
    fallback).  Ensures comparison is always tz-aware."""
    start = datetime(2026, 2, 10, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 2, 11, 0, 0, tzinfo=timezone.utc)
    ev = adapt_group_name_event(
        _raw(startsAt="2026-02-10T19:30:00"),   # no tz → treat as UTC
        date_window_start_utc=start, date_window_end_utc=end,
    )
    assert ev is not None
    assert ev["kickoff_utc"].tzinfo is not None
    assert ev["kickoff_utc"].tzinfo.utcoffset(None) == timedelta(0)
