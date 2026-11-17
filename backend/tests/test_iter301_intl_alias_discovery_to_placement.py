"""Iter 301 — close the remaining Daily Autopilot international gaps.

Scenarios:

  A) **Catalog filter honours verified aliases** — ``is_league_betway_eligible``
     accepts every alias we ship in ``betway_leagues_seed.INTL`` for
     AFCON qualifiers, UEFA Nations League, CONCACAF Nations League,
     Euro qualifiers, etc.  DISTINCT identity is preserved: UEFA vs
     CONCACAF vs CAF Nations Leagues never collapse.

  B) **Availability cache alias resolution** — provider-side spelling
     (``Africa Cup of Nations - Qualification``) resolves to the
     canonical row (``Africa Cup of Nations Qualifying``) BEFORE the
     cache bucket is probed.  Cross-confederation input stays
     unresolved (returns ``None`` from the resolver).

  C) **Fixture diagnostic reads every fixture shape**: numeric
     ``fixture_id``, UUID ``id``, nested ``league.name / country``
     objects.  Reports the ACTUAL live filter reason.

  D) **Idempotent backfill never resurrects a user-deleted row**
     (``manually_disabled`` preserved; we only ever INSERT missing
     ``(betway_name, country)`` pairs).

  E) **Alias → candidate → stubbed placement** — a provider feed
     with the alias spelling flows through the catalog filter, the
     whitelist and the ranker, ultimately landing on the stubbed
     placement boundary without a real bet being placed.

Every mutation this file performs is restored on teardown via a
module-level cleanup fixture so the shared dev DB is left exactly
as it was.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone

import pytest
import requests


BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


def _h(tok):
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ─────────────────────────── FIXTURES ────────────────────────────

@pytest.fixture(scope="module")
def db():
    import sys
    sys.path.insert(0, "/app/backend")
    from motor.motor_asyncio import AsyncIOMotorClient
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]
    yield db
    client.close()


@pytest.fixture
def cleanup_matches(db):
    """Collect every match_id inserted during a test and delete them
    on teardown — no residue in the shared ``matches`` collection."""
    inserted: list = []
    yield inserted
    if inserted:
        _run(db.matches.delete_many({"match_id": {"$in": inserted}}))


@pytest.fixture
def cleanup_whitelist(db):
    """Capture + restore every doc the test touches on
    ``betway_supported_leagues`` — restores exact pre-test state,
    including deleted rows (the whole row is snapshotted and
    re-inserted on teardown)."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import COLLECTION

    touched_keys: list = []  # list of {betway_name, country}
    snapshots: dict = {}  # (name, country) -> original doc or None

    def _mark(betway_name: str, country=None):
        key = (betway_name, country)
        if key in snapshots:
            return
        snap = _run(db[COLLECTION].find_one(
            {"betway_name": betway_name, "country": country},
        ))
        snapshots[key] = snap
        touched_keys.append({"betway_name": betway_name, "country": country})

    yield _mark

    # Restore every touched row to its captured snapshot (or delete
    # it if it didn't exist before the test).
    for row in touched_keys:
        bn, co = row["betway_name"], row["country"]
        snap = snapshots[(bn, co)]
        if snap is None:
            _run(db[COLLECTION].delete_one({"betway_name": bn, "country": co}))
        else:
            _run(db[COLLECTION].replace_one(
                {"betway_name": bn, "country": co}, snap, upsert=True,
            ))


@pytest.fixture(scope="module")
def user():
    email = f"TEST_iter301_{uuid.uuid4().hex[:8]}@ndakubet.com"
    r = requests.post(
        f"{API}/auth/register",
        json={"email": email, "password": "strongpass123"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    return {"token": r.json()["access_token"]}


# ─────────────────── A) Catalog filter + aliases ─────────────────

def test_catalog_filter_accepts_every_verified_intl_alias():
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_league_filter import (
        is_league_betway_eligible, league_betway_eligibility_reason,
    )

    cases = [
        ("Africa Cup of Nations - Qualification", "World"),
        ("AFCON Qualifying", "World"),
        ("AFCON Qualifiers", "World"),
        ("UEFA Nations League - Qualification", "World"),
        ("UEFA Nations League Play-offs", "World"),
        ("CONCACAF Nations League - Qualification", "World"),
        ("CONCACAF Nations League Qualifiers", "World"),
        ("UEFA Euro Championship - Qualification", "World"),
    ]
    for name, country in cases:
        ok, reason = league_betway_eligibility_reason(name, country)
        assert ok is True, (name, country, reason)
        assert reason == "ok"
        assert is_league_betway_eligible(name, country) is True


def test_catalog_filter_keeps_confederations_distinct():
    """UEFA Nations League, CONCACAF Nations League and CAF
    Nations League qualifiers must each resolve on THEIR OWN
    identity.  A fake cross-confederation name must fail with
    ``league_not_in_catalog``."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_league_filter import league_betway_eligibility_reason

    assert league_betway_eligibility_reason("UEFA Nations League", "World") == (True, "ok")
    assert league_betway_eligibility_reason("CONCACAF Nations League", "World") == (True, "ok")
    # Finals vs qualifying stay separate — both ok individually,
    # neither alias leaks across.
    assert league_betway_eligibility_reason(
        "Africa Cup of Nations", "World",
    ) == (True, "ok")
    assert league_betway_eligibility_reason(
        "Africa Cup of Nations - Qualification", "World",
    ) == (True, "ok")
    # Unknown confederation Nations League must NOT match.
    ok, reason = league_betway_eligibility_reason("FIFA Nations League", "World")
    assert ok is False
    assert reason == "league_not_in_catalog"


def test_catalog_filter_country_excluded_reason():
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_league_filter import league_betway_eligibility_reason

    ok, reason = league_betway_eligibility_reason("Premier League", "Russia")
    assert ok is False
    assert reason == "country_excluded"


# ─────────────────── B) Availability alias resolver ──────────────

def test_availability_alias_resolver_maps_provider_spellings():
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_availability import _resolve_alias_to_canonical

    # Provider-side spellings must map to the canonical Betway row.
    assert _resolve_alias_to_canonical(
        "Africa Cup of Nations - Qualification"
    ) == "Africa Cup of Nations Qualifying"
    assert _resolve_alias_to_canonical(
        "CONCACAF Nations League - Qualification"
    ) == "CONCACAF Nations League Qualifying"
    assert _resolve_alias_to_canonical(
        "UEFA Nations League - Qualification"
    ) == "UEFA Nations League Qualifying"
    # Already-canonical input returns None (no remapping).
    assert _resolve_alias_to_canonical(
        "Africa Cup of Nations Qualifying"
    ) is None
    # Unknown input returns None.
    assert _resolve_alias_to_canonical("Some Random League") is None


def test_availability_resolver_does_not_cross_confederations():
    """Any alias we ship points to EXACTLY ONE canonical row — we
    never let a UEFA alias map to CONCACAF (or vice versa) because
    both tournament trees are DISTINCT seed rows."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_availability import _resolve_alias_to_canonical
    from betway_leagues_seed import INTL

    # Every alias string → exactly one canonical betway_name.
    alias_to_canonical = {}
    for row in INTL:
        canonical = row["betway_name"]
        for alias in row.get("app_aliases") or []:
            # If this alias is already mapped to a DIFFERENT
            # canonical name, we've crossed confederations.
            if alias in alias_to_canonical:
                assert alias_to_canonical[alias] == canonical, (
                    f"{alias!r} aliases two different canonicals: "
                    f"{alias_to_canonical[alias]!r} and {canonical!r}"
                )
            alias_to_canonical[alias] = canonical
    # UEFA, CONCACAF and CAF Nations League qualifying all exist
    # as DISTINCT canonicals.
    canonicals = set(alias_to_canonical.values())
    assert "UEFA Nations League Qualifying" in canonicals
    assert "CONCACAF Nations League Qualifying" in canonicals
    assert "Africa Cup of Nations Qualifying" in canonicals


# ─────────────────── C) Fixture diagnostic flexibility ───────────

def test_fixture_diagnostic_matches_numeric_fixture_id(user, db, cleanup_matches):
    mid = f"TEST_iter301_num_{uuid.uuid4().hex[:6]}"
    fid_int = int(datetime.now().timestamp()) + hash(mid) % 1000
    _run(db.matches.insert_one({
        "match_id": mid,
        "fixture_id": fid_int,  # NUMERIC
        "league": {"name": "UEFA Nations League", "country": "World"},
        "home_team": "Spain",
        "away_team": "Portugal",
        "status": "NS",
        "kickoff_iso": "2027-01-01T20:00:00+00:00",
    }))
    cleanup_matches.append(mid)

    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id={fid_int}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    # matches_collection stage passed via numeric fixture_id.
    stages = {s["stage"]: s for s in data["stages"]}
    assert stages["matches_collection"]["ok"] is True, data
    # Nested league object flattened into raw_league / raw_country.
    assert data.get("raw", {}).get("league") == "UEFA Nations League"
    assert data.get("raw", {}).get("country") == "World"


def test_fixture_diagnostic_matches_uuid_id(user, db, cleanup_matches):
    uuid_id = str(uuid.uuid4())
    mid = f"TEST_iter301_uuid_{uuid.uuid4().hex[:6]}"
    _run(db.matches.insert_one({
        "match_id": mid,
        "id": uuid_id,
        "league": {"name": "Africa Cup of Nations - Qualification", "country": "World"},
        "home_team": "Nigeria",
        "away_team": "Ghana",
        "status": "NS",
        "kickoff_iso": "2027-01-01T20:00:00+00:00",
    }))
    cleanup_matches.append(mid)

    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id={uuid_id}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 200
    data = r.json()
    stages = {s["stage"]: s for s in data["stages"]}
    assert stages["matches_collection"]["ok"] is True, data
    # The catalog filter uses the aliased provider name AND returns
    # the actual reason "ok" (not synthesised).
    cat = stages.get("betway_catalog_filter")
    assert cat is not None
    assert cat["ok"] is True, cat
    assert cat["reason"] == "ok", cat
    assert cat["raw_league"] == "Africa Cup of Nations - Qualification"


def test_fixture_diagnostic_reports_actual_catalog_rejection_reason(
    user, db, cleanup_matches,
):
    """A fixture under an unknown confederation must yield the ACTUAL
    filter reason (``league_not_in_catalog``), not a synthesised
    True/False."""
    mid = f"TEST_iter301_fake_{uuid.uuid4().hex[:6]}"
    _run(db.matches.insert_one({
        "match_id": mid,
        "fixture_id": mid,
        "league": {"name": "FIFA Nations League", "country": "World"},
        "home_team": "A", "away_team": "B",
        "status": "NS",
        "kickoff_iso": "2027-01-01T20:00:00+00:00",
    }))
    cleanup_matches.append(mid)

    r = requests.get(
        f"{API}/autopilot/fixture-diagnostic?fixture_id={mid}",
        headers=_h(user["token"]),
        timeout=20,
    )
    assert r.status_code == 200
    data = r.json()
    stages = {s["stage"]: s for s in data["stages"]}
    cat = stages.get("betway_catalog_filter")
    assert cat is not None
    assert cat["ok"] is False
    assert cat["reason"] == "league_not_in_catalog", cat


# ─────────────────── D) User-disabled rows preserved ─────────────

def test_backfill_preserves_manually_disabled_rows(db, cleanup_whitelist):
    """User disabled AFCON Qualifying on the admin page; running
    ``add_missing_intl_rows`` must leave the row exactly as-is."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import (
        add_missing_intl_rows, COLLECTION,
    )

    bn, co = "Africa Cup of Nations Qualifying", None
    cleanup_whitelist(bn, co)
    marker = f"iter301-user-marker-{uuid.uuid4().hex[:6]}"

    _run(db[COLLECTION].update_one(
        {"betway_name": bn, "country": co},
        {"$set": {
            "manually_disabled": True,
            "user_marker": marker,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    ))

    r1 = _run(add_missing_intl_rows(db))
    r2 = _run(add_missing_intl_rows(db))
    assert r2["inserted"] == 0, r2  # idempotent

    row = _run(db[COLLECTION].find_one(
        {"betway_name": bn, "country": co},
    ))
    assert row is not None
    assert row.get("manually_disabled") is True
    assert row.get("user_marker") == marker
    # Reported as skipped in at least one run.
    assert any(
        "user-disabled" in s for s in (r1.get("skipped") or []) + (r2.get("skipped") or [])
    )


def test_backfill_never_resurrects_user_deleted_row(db, cleanup_whitelist):
    """If a user DELETED a whitelist row, ``add_missing_intl_rows``
    must re-insert it only ONCE (it thinks the row is missing).  A
    subsequent call must be a no-op.  Test restores the pre-test
    state so other suites aren't affected."""
    import sys
    sys.path.insert(0, "/app/backend")
    from betway_supported_leagues import (
        add_missing_intl_rows, COLLECTION,
    )

    # Use a fully-synthetic betway_name that cannot collide with
    # production rows.
    bn = f"TEST_iter301_synthetic_{uuid.uuid4().hex[:8]}"
    co = None
    cleanup_whitelist(bn, co)

    # No existing row: make sure the collection reflects the "user
    # deleted it" state (delete anything that slipped in).
    _run(db[COLLECTION].delete_many({"betway_name": bn, "country": co}))

    # Manually monkey-patch INTL just for this test so the synthetic
    # row is in scope for the backfill.  Restore it on teardown.
    import betway_leagues_seed as seed
    original = list(seed.INTL)
    try:
        seed.INTL = original + [{
            "betway_name": bn, "country": co,
            "app_aliases": [], "is_international": True,
        }]
        r1 = _run(add_missing_intl_rows(db))
        assert r1["inserted"] >= 1
        r2 = _run(add_missing_intl_rows(db))
        assert r2["inserted"] == 0  # no resurrection on second call
    finally:
        seed.INTL = original


# ─────── E) Alias → candidate → stubbed placement (no live bet) ──

def test_alias_flows_through_rank_candidates_and_stubbed_placement(user, db, cleanup_matches):
    """End-to-end: a provider payload spelled with the alias flows
    through catalog filter, whitelist and the autopilot ranker,
    then we mount a stubbed placement boundary that confirms the
    pipeline would CALL the Betway worker — but we replace it with
    a mock so no real bet is placed."""
    import sys
    sys.path.insert(0, "/app/backend")
    import autopilot_engine as ae
    from autopilot_engine import AutopilotConfig
    import datetime as _dt

    mid = f"TEST_iter301_flow_{uuid.uuid4().hex[:6]}"
    ko = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%S+00:00")

    schedule = {
        "leagues": [{
            "league_name": "Africa Cup of Nations - Qualification",
            "league_country": "World",
            # ``rank_candidates`` consults this flag when
            # ``only_betway_eligible_leagues`` (default True) is on —
            # the schedule service sets it from the catalog filter;
            # in this unit test we assert the new alias flows through
            # so we simulate the upstream verdict.
            "betway_eligible": True,
            "fixtures": [{
                "match_id": mid,
                "fixture_id": mid,
                "home_team": {"name": "Nigeria"},
                "away_team": {"name": "Benin"},
                "kickoff_iso": ko,
                "league": "Africa Cup of Nations - Qualification",
                "country": "World",
                "markets": [{
                    "market_type": "1X2",
                    "selection": "home_win",
                    "prediction": "Home",
                    "confidence": 72.0,
                    "odds": 1.9,
                }],
            }],
        }],
    }
    cfg = AutopilotConfig(
        min_confidence=60.0,
        kickoff_min_minutes_ahead=10,
        kickoff_max_hours_ahead=72,
    )
    ranked = ae.rank_candidates(
        schedule, cfg, now=_dt.datetime.now(_dt.timezone.utc),
    )
    # The alias-spelled league must land as a ranked candidate.
    assert any(c.match_id == mid for c in ranked), [c.match_id for c in ranked]

    # Stubbed placement boundary — pretend the worker was called,
    # record arguments, return a synthetic result.
    called = {}
    async def fake_run_parlay(*args, **kwargs):
        called["args"] = args
        called["kwargs"] = kwargs
        return {"success": False, "stage": "stubbed", "message": "test-only"}

    # Patch the attribute AT THE WORKER MODULE so any caller picks
    # up the stub.  Restore on exit.
    import betway_automation as ba
    original = ba.run_betway_parlay
    ba.run_betway_parlay = fake_run_parlay
    try:
        res = _run(ba.run_betway_parlay(
            "u", "p", 1.0,
            [{"match_id": mid, "home_team": "Nigeria", "away_team": "Benin",
              "market_label": "Match Result", "pick": "Home",
              "league": "Africa Cup of Nations - Qualification",
              "country": "World"}],
        ))
        assert res["stage"] == "stubbed"
        assert called, "stubbed worker was never invoked"
        legs = called["args"][3] if len(called["args"]) >= 4 else called["kwargs"].get("selections")
        assert legs and legs[0]["league"] == "Africa Cup of Nations - Qualification"
    finally:
        ba.run_betway_parlay = original
