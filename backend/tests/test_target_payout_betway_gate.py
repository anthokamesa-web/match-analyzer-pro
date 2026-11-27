"""2026-11-III — Regression for the Betway-calendar gate on the
Target Payout candidate pool.

Scenario: the user had slips where every leg came back
``fixture_not_on_betway_calendar`` because
``target_payout_candidates`` happily emitted legs for leagues the
Betway scraper hadn't seen in the current recency window.

Fix under test: ``assemble_candidate_pool`` now consults
``betway_league_last_seen.recently_seen_keys`` and drops every
candidate whose ``(country, league)`` normalised pair isn't in
the live set.  Fail-open if the collection is empty (so an
availability-service hiccup doesn't wipe out every candidate).

Paths covered:
  * Hard-drop: a league NOT in last-seen is excluded and counted in
    ``filtered_out["not_on_betway_calendar"]``.
  * Pass-through: a league IN last-seen is kept with its market.
  * Fail-open: empty last-seen ⇒ every candidate passes (no
    regression on fresh pods where the ledger is empty).
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(not _HAS_MOCK,
                                    reason="mongomock_motor not installed")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# Minimal compiled-predictions doc the assembler expects.
def _compiled_doc(*, match_id, fixture_id, home, away, league, country,
                   kickoff, pick, odds, conf):
    return {
        "day": "today",
        "tier": "gold",
        "generated_at": "2026-11-27T12:00:00+00:00",
        "predictions": [{
            "match": {
                "id": match_id,
                "fixture_id": fixture_id,
                "home_team": home,
                "away_team": away,
                "league": {"name": league, "country": country},
                "status": "NS",
                "date": kickoff,
                "kickoff_at": kickoff,
            },
            "top_predictions": [{
                "market_type": "1X2 Match Result",
                "prediction": pick,
                "odds": odds,
                "confidence": conf,
                "risk_level": "medium",
            }],
            "generated_at": "2026-11-27T12:00:00+00:00",
        }],
    }


async def _seed_three_leagues(db):
    """One prediction each in England/PL (live), Nigeria/NPFL (not
    on Betway) and Spain/La Liga (live)."""
    await db.compiled_predictions.insert_many([
        _compiled_doc(
            match_id="m-england",
            fixture_id=5000001,
            home="Nottingham Forest", away="Chelsea",
            league="Premier League", country="England",
            kickoff="2026-11-30T15:00:00+00:00",
            pick="Home", odds=2.15, conf=72.0,
        ),
        _compiled_doc(
            match_id="m-nigeria",
            fixture_id=5000002,
            home="Enyimba", away="Rangers",
            league="NPFL", country="Nigeria",
            kickoff="2026-11-30T16:00:00+00:00",
            pick="Home", odds=1.85, conf=68.0,
        ),
        _compiled_doc(
            match_id="m-spain",
            fixture_id=5000003,
            home="Barcelona", away="Real Madrid",
            league="La Liga", country="Spain",
            kickoff="2026-11-30T20:00:00+00:00",
            pick="Draw", odds=3.50, conf=55.0,
        ),
    ])


async def _seed_betway_last_seen(db, *, pairs):
    """Insert normalised ``(country, league)`` tuples into
    ``betway_league_last_seen`` so ``recently_seen_keys`` picks
    them up."""
    from betway_league_last_seen import _norm, _country_norm
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    docs = []
    for country, league in pairs:
        docs.append({
            "country_normalized": _country_norm(country),
            "normalized": _norm(league),
            "country_display": country,
            "league_display": league,
            "last_seen_at": now,
        })
    await db.betway_league_last_seen.insert_many(docs)


@_skip_no_mock
def test_candidate_pool_drops_leagues_not_on_betway():
    """Candidate for Nigeria/NPFL (not in last-seen) must be
    dropped and counted in ``filtered_out["not_on_betway_calendar"]``,
    while England/PL and Spain/La Liga pass through."""
    async def _main():
        from target_payout_candidates import assemble_candidate_pool

        db = AsyncMongoMockClient().test_db
        await _seed_three_leagues(db)
        await _seed_betway_last_seen(db, pairs=[
            ("England", "Premier League"),
            ("Spain", "La Liga"),
        ])

        out = await assemble_candidate_pool(
            db,
            date_window="today",
            min_confidence=0,
            league_whitelist=None,
            league_blacklist=None,
            market_whitelist=None,
            exclude_live=True,
        )
        countries = sorted(
            {c["country"] for c in out["candidates"]}
        )
        assert "England" in countries
        assert "Spain" in countries
        assert "Nigeria" not in countries, \
            "NPFL must be dropped — not in betway_league_last_seen"
        assert out["filtered_out"]["not_on_betway_calendar"] == 1
        assert out["total_candidates"] == 2

    _run(_main())


@_skip_no_mock
def test_candidate_pool_fails_open_on_empty_last_seen():
    """When ``betway_league_last_seen`` is empty we must NOT drop
    everything — an availability outage would otherwise zero out
    the whole builder.  Every candidate passes through."""
    async def _main():
        from target_payout_candidates import assemble_candidate_pool

        db = AsyncMongoMockClient().test_db
        await _seed_three_leagues(db)
        # Deliberately NO betway_league_last_seen rows.

        out = await assemble_candidate_pool(
            db,
            date_window="today",
            min_confidence=0,
            league_whitelist=None,
            league_blacklist=None,
            market_whitelist=None,
            exclude_live=True,
        )
        assert out["total_candidates"] == 3
        assert out["filtered_out"]["not_on_betway_calendar"] == 0

    _run(_main())


@_skip_no_mock
def test_candidate_pool_country_norm_handles_aliases():
    """Country normalisation must treat "England" ↔ "England "
    (padded) ↔ "ENGLAND" as the same pair so the ledger scrapes
    (which may vary in casing / whitespace) still drive the gate."""
    async def _main():
        from target_payout_candidates import assemble_candidate_pool

        db = AsyncMongoMockClient().test_db
        await _seed_three_leagues(db)
        await _seed_betway_last_seen(db, pairs=[
            ("  ENGLAND  ", "Premier League"),   # funky casing
            ("Spain", "La Liga"),
        ])

        out = await assemble_candidate_pool(
            db,
            date_window="today",
            min_confidence=0,
            league_whitelist=None,
            league_blacklist=None,
            market_whitelist=None,
            exclude_live=True,
        )
        assert out["total_candidates"] == 2
        assert out["filtered_out"]["not_on_betway_calendar"] == 1

    _run(_main())
