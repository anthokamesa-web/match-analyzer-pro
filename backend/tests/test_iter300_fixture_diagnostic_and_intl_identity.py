"""Iter 300 — tests covering the three Betway-eligibility deliverables:

  1. **Fixture diagnostic endpoint** — read-only; never writes.
  2. **International competition identity** — AFCON Qualifiers vs
     AFCON, UEFA Nations League vs CONCACAF Nations League, Euro
     Qualifying.  Includes "do not merge qualifiers with finals"
     and "do not merge UEFA with CONCACAF" invariants.
  3. **Idempotent whitelist backfill** — new intl rows land without
     overwriting ``manually_disabled`` or user-edited rows.

Fast + isolated: no Playwright, no Betway.  Mongo seeding is
scoped to each test's unique user_id / betway_name pair so tests
are safe to run against the shared dev DB.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


# ───────────────────────────── 2) IDENTITY ────────────────────────

def test_catalog_contains_distinct_intl_qualifier_rows():
    """``betway_league_catalog.BETWAY_KNOWN_LEAGUES`` must contain
    DISTINCT entries for AFCON finals vs qualifying, UEFA Nations
    League vs CONCACAF Nations League, and Euro Championship vs
    Euro Qualifying.  Merging any pair would route the schedule
    filter to the wrong Betway menu."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_league_catalog import BETWAY_KNOWN_LEAGUES
    names = {(r["name"], r.get("country")) for r in BETWAY_KNOWN_LEAGUES}
    assert ("UEFA Nations League", "World") in names
    assert ("UEFA Nations League Qualifying", "World") in names
    assert ("Africa Cup of Nations", "World") in names
    assert ("Africa Cup of Nations Qualifying", "World") in names
    assert ("CONCACAF Nations League", "World") in names
    assert ("CONCACAF Nations League Qualifying", "World") in names
    assert ("Euro Championship", "World") in names
    assert ("Euro Qualifying", "World") in names


def test_schedule_filter_accepts_all_new_intl_competitions():
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_league_filter import is_league_betway_eligible

    for name, country in [
        ("UEFA Nations League", "World"),
        ("UEFA Nations League Qualifying", "World"),
        ("Africa Cup of Nations", "World"),
        ("Africa Cup of Nations Qualifying", "World"),
        ("CONCACAF Nations League", "World"),
        ("CONCACAF Nations League Qualifying", "World"),
        ("Euro Qualifying", "World"),
    ]:
        assert is_league_betway_eligible(name, country), (name, country)


def test_schedule_filter_does_not_cross_confederations():
    """UEFA Nations League and CONCACAF Nations League must NEVER
    be collapsed to the same identity.  The schedule filter must
    match each one separately."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_league_filter import is_league_betway_eligible
    assert is_league_betway_eligible("UEFA Nations League", "World")
    assert is_league_betway_eligible("CONCACAF Nations League", "World")
    # Unknown confederation Nations League must NOT match either.
    assert not is_league_betway_eligible("FIFA Nations League", "World")


def test_seed_rows_include_qualifier_aliases():
    """INTL seed rows include aliases for the common provider
    spellings so the whitelist's alias-aware matcher resolves
    ``Africa Cup of Nations - Qualification`` → canonical row."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_leagues_seed import INTL
    by_name = {r["betway_name"]: r for r in INTL}
    assert "Africa Cup of Nations Qualifying" in by_name
    aliases = by_name["Africa Cup of Nations Qualifying"]["app_aliases"]
    assert any("Qualification" in a for a in aliases)
    # AFCON finals row should NOT include the qualifier alias.
    finals_aliases = by_name["Africa Cup of Nations"]["app_aliases"]
    assert not any("Qualif" in a for a in finals_aliases)
    # CONCACAF Nations League — qualifier/finals are separate rows.
    assert "CONCACAF Nations League" in by_name
    assert "CONCACAF Nations League Qualifying" in by_name
    cnl_finals_aliases = by_name["CONCACAF Nations League"]["app_aliases"]
    assert not any("Qualif" in a for a in cnl_finals_aliases)


# ───────────────────── 3) IDEMPOTENT BACKFILL ────────────────────

@pytest.fixture(scope="module")
def db():
    import sys
    sys.path.insert(0, "/app/backend")
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield client[os.environ["DB_NAME"]]
    client.close()


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.mark.skip(
    reason="Iter 303 — superseded by test_iter303_scoped_alias_resolution_"
    "parity::test_add_missing_intl_rows_preserves_user_disabled_synthetic_row. "
    "The original form upserted the real 'Africa Cup of Nations' whitelist "
    "row with manually_disabled=True, which leaked across the shared dev DB "
    "and left AFCON genuinely disabled for other tests / the running backend. "
    "Rewrite uses a per-run synthetic betway_name monkey-patched into INTL.",
)
def test_add_missing_intl_rows_is_idempotent_and_non_overwriting(db):
    """``add_missing_intl_rows`` must:
      * insert missing intl rows,
      * leave existing rows alone (including ``manually_disabled``),
      * never overwrite user-edited data.
    """
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import add_missing_intl_rows, COLLECTION

    # Preserve any disabled row the test user may have edited.
    async def _prep():
        # Simulate a user-disabled AFCON row that must survive.
        marker = f"TEST_iter300_user_disabled_{uuid.uuid4().hex[:6]}"
        await db[COLLECTION].update_one(
            {"betway_name": "Africa Cup of Nations", "country": None},
            {"$set": {
                "manually_disabled": True,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "user_marker": marker,
            }},
            upsert=True,
        )
        return marker

    marker = _run(_prep())
    # First run — inserts anything that's genuinely missing.
    r1 = _run(add_missing_intl_rows(db))
    # Second run — should insert zero (fully idempotent).
    r2 = _run(add_missing_intl_rows(db))
    assert r2["inserted"] == 0, r2
    # User-disabled row must STILL be disabled and carry the marker.
    row = _run(db[COLLECTION].find_one(
        {"betway_name": "Africa Cup of Nations", "country": None},
    ))
    assert row is not None
    assert row.get("manually_disabled") is True, row
    assert row.get("user_marker") == marker, row
    # Backfill should have reported the user-disabled row as skipped.
    assert any("user-disabled" in s for s in (r1.get("skipped") or [])
                                       + (r2.get("skipped") or []))


# ────────────────────── 1) DIAGNOSTIC ENDPOINT ───────────────────

@pytest.fixture(scope="module")
def user():
    email = f"TEST_iter300_{uuid.uuid4().hex[:8]}@ndakubet.com"
    r = requests.post(
        f"{API}/auth/register",
        json={"email": email, "password": "strongpass123"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    return {"token": r.json()["access_token"]}


def test_fixture_diagnostic_requires_auth():
    r = requests.get(f"{API}/autopilot/fixture-diagnostic?fixture_id=abc", timeout=20)
    assert r.status_code in (401, 403)


def test_fixture_diagnostic_missing_fixture_reports_first_rejection(user):
    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id=NOT_A_REAL_FIXTURE_{uuid.uuid4().hex[:6]}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["aborted"] is True
    assert data["first_rejection"].startswith("matches_collection:")
    # Must include stages[0] marker even when pipeline bails early.
    assert data["stages"][0]["stage"] == "matches_collection"
    assert data["stages"][0]["ok"] is False
    # Date views always populated.
    assert "preview_date" in data["date_views"]
    assert "live_date" in data["date_views"]


def test_fixture_diagnostic_is_read_only(user, db):
    """A diagnostic probe must not write to any Betway collection."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import COLLECTION

    async def _snap():
        return await db[COLLECTION].count_documents({})

    before = _run(_snap())
    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id=NOT_REAL_{uuid.uuid4().hex[:6]}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 200
    after = _run(_snap())
    assert before == after, (before, after)


def test_fixture_diagnostic_with_real_fixture_reports_stages(user, db):
    """Pick a random fixture that EXISTS in the matches collection
    and walk the pipeline — the stages must all execute (ok or
    rejected) and the raw league/country names must flow through
    verbatim."""
    async def _pick():
        doc = await db.matches.find_one(
            {"status": {"$in": [None, "NS", "TBD"]}},
            {"_id": 0, "match_id": 1, "league": 1, "country": 1},
        )
        return doc

    doc = _run(_pick())
    if not doc or not doc.get("match_id"):
        pytest.skip("no fixture available in dev DB")
    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id={doc['match_id']}",
        headers=_h(user["token"]),
        timeout=30,
    )
    assert r.status_code == 200
    data = r.json()
    # matches_collection stage passed.
    matches_stage = data["stages"][0]
    assert matches_stage["stage"] == "matches_collection"
    assert matches_stage["ok"] is True
    # raw league/country echoed when present.
    if "raw" in data:
        assert "league" in data["raw"]
        assert "country" in data["raw"]
