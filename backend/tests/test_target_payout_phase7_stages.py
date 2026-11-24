"""Phase 7 — analysis progress telemetry tests.

Covers:
  * ``generate_strategies`` emits real elapsed timings via
    ``stage_sink`` for the three internal phases.
  * The ``/target-payout/build`` response carries a 7-item
    ``stages`` list, in canonical order, with ``status`` +
    ``elapsed_ms`` reflecting REAL work (never fabricated
    ``completed`` when a stage didn't run).
  * The 422 "all markets disabled" short-circuit stamps
    ``apply_market_preferences`` as ``failed`` and leaves every
    downstream stage ``pending`` (honest, not completed).
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


def _cand(match_id, fixture_id, odds, conf, *, league="L", country="C",
          market="1X2 Match Result", pick="Home Win", tier="gold"):
    return {
        "match_id": str(match_id),
        "fixture_id": fixture_id,
        "home_team": f"H{match_id}",
        "away_team": f"A{match_id}",
        "league": league,
        "country": country,
        "kickoff_at": "2026-11-20T18:00:00+00:00",
        "status": "NS",
        "market_type": market,
        "prediction": pick,
        "odds": odds,
        "confidence": conf,
        "risk_level": "Low",
        "tier": tier,
    }


# ── Pure helper: stage_sink wiring ────────────────────────────────

def test_generate_strategies_emits_three_real_stage_timings():
    from target_payout_builder import generate_strategies
    pool = [
        _cand(i, 1000 + i, odds=1.70, conf=75.0, league=f"L{i}")
        for i in range(8)
    ]
    recorded = {}

    def sink(stage_id: str, elapsed_ms: float) -> None:
        recorded[stage_id] = elapsed_ms

    out = generate_strategies(
        config={"stake": 20, "target": 120, "target_type": "total_payout",
                "max_legs": 6, "risk_profile": "balanced"},
        candidate_pool=pool,
        stage_sink=sink,
    )
    assert out["ok"] is True
    # Exactly the three internal phases should be reported.
    assert set(recorded.keys()) == {
        "evaluate_probabilities",
        "optimize_combinations",
        "validate_target_payout",
    }
    # Every timing is a real non-negative float (perf_counter never
    # returns negatives; 0 is allowed for very fast stages).
    for sid, v in recorded.items():
        assert isinstance(v, float), f"{sid} elapsed_ms must be float"
        assert v >= 0.0, f"{sid} elapsed_ms negative"


def test_generate_strategies_without_sink_still_works():
    """Backwards-compatibility: the sink is optional — existing
    callers (pre-Phase 7) must keep working."""
    from target_payout_builder import generate_strategies
    pool = [
        _cand(i, 1000 + i, odds=1.70, conf=75.0, league=f"L{i}")
        for i in range(6)
    ]
    out = generate_strategies(
        config={"stake": 20, "target": 120, "target_type": "total_payout",
                "max_legs": 6, "risk_profile": "balanced"},
        candidate_pool=pool,
    )
    assert out["ok"] is True
    assert len(out["alternatives"]) > 0


def test_invalid_stake_target_never_calls_sink():
    """Early-exit path (invalid stake/target) must NOT emit stage
    timings — honest telemetry: a stage that didn't run isn't
    reported as completed."""
    from target_payout_builder import generate_strategies
    recorded = {}
    out = generate_strategies(
        config={"stake": 0, "target": 500, "target_type": "total_payout",
                "max_legs": 6, "risk_profile": "balanced"},
        candidate_pool=[],
        stage_sink=lambda k, v: recorded.__setitem__(k, v),
    )
    assert out["ok"] is False
    assert recorded == {}, "sink must not fire on early-exit"


def test_sink_exception_never_breaks_result():
    """A buggy sink callback must not corrupt the builder's output
    — telemetry is strictly best-effort."""
    from target_payout_builder import generate_strategies
    pool = [
        _cand(i, 1000 + i, odds=1.70, conf=75.0, league=f"L{i}")
        for i in range(6)
    ]

    def bad_sink(_id, _ms):
        raise RuntimeError("sink exploded")

    out = generate_strategies(
        config={"stake": 20, "target": 120, "target_type": "total_payout",
                "max_legs": 6, "risk_profile": "balanced"},
        candidate_pool=pool,
        stage_sink=bad_sink,
    )
    assert out["ok"] is True
    assert len(out["alternatives"]) > 0


# ── Route-level: stages array shape ───────────────────────────────

def test_stage_ids_match_canonical_order():
    from routes.target_payout_routes import STAGE_IDS, STAGE_LABELS
    assert STAGE_IDS == (
        "discover_fixtures",
        "retrieve_markets",
        "apply_market_preferences",
        "analyze_statistics",
        "evaluate_probabilities",
        "optimize_combinations",
        "validate_target_payout",
    )
    # Every id has a human label.
    for sid in STAGE_IDS:
        assert sid in STAGE_LABELS
        assert STAGE_LABELS[sid].strip()


def test_blank_stages_shape():
    from routes.target_payout_routes import _blank_stages, STAGE_IDS
    s = _blank_stages()
    assert len(s) == len(STAGE_IDS)
    for i, row in enumerate(s):
        assert row["id"] == STAGE_IDS[i]
        assert row["status"] == "pending"
        assert row["elapsed_ms"] == 0.0
        assert "label" in row and row["label"]


def test_mark_stage_mutation():
    from routes.target_payout_routes import _blank_stages, _mark_stage
    s = _blank_stages()
    _mark_stage(s, "apply_market_preferences", "completed", 12.34, note="ok")
    row = next(r for r in s if r["id"] == "apply_market_preferences")
    assert row["status"] == "completed"
    assert row["elapsed_ms"] == 12.34
    assert row["note"] == "ok"
    # Un-touched stages stay pending.
    other = next(r for r in s if r["id"] == "discover_fixtures")
    assert other["status"] == "pending"


# ── Route-level: integration with fake DB ─────────────────────────
# Reuse the Phase 1 test's fake DB + cursor (they correctly
# implement __aiter__ for ``async for`` iteration).
from tests.test_target_payout_phase1 import (  # noqa: E402
    _FakeCursor, _FakeColl, _FakeDB as _P1FakeDB, _run as _run_coro,
    _match, _tier_doc,
)


def _build_fake_db():
    """Minimal DB that the build endpoint can read against — 10
    pre-match 1X2 picks, no live state, no saved prefs."""
    preds = [
        (
            _match(
                fixture_id=1000 + i,
                league_name=f"L{i}",
                country="C",
                home=f"Home{i}", away=f"Away{i}",
            ),
            [
                {
                    "market_type": "1X2 Match Result",
                    "prediction": "Home Win",
                    "confidence": 75.0,
                    "odds": 1.70,
                    "risk_level": "Low",
                }
            ],
        )
        for i in range(10)
    ]
    db = _P1FakeDB(compiled=[_tier_doc("today", "gold", preds)])
    # Add the extra collections the Phase 4 route touches.
    db.target_payout_prefs = _FakeColl([])
    db.target_payout_builds = _FakeColl([])
    # insert_one is needed for the audit write.
    async def _insert_one(doc):
        db.target_payout_builds._docs.append(doc)
    db.target_payout_builds.insert_one = _insert_one  # type: ignore[attr-defined]

    async def _find_one_prefs(q=None, proj=None):
        for d in db.target_payout_prefs._docs:
            if not q or all(d.get(k) == v for k, v in q.items()):
                return d
        return None
    db.target_payout_prefs.find_one = _find_one_prefs  # type: ignore[attr-defined]

    async def _update_one_prefs(q, u, upsert=False):
        # Minimal upsert: find or create; patch $set.
        existing = await _find_one_prefs(q)
        if existing is None and upsert:
            doc = dict(q)
            if "$set" in u:
                doc.update(u["$set"])
            if "$setOnInsert" in u:
                doc.update(u["$setOnInsert"])
            db.target_payout_prefs._docs.append(doc)
        elif existing is not None:
            if "$set" in u:
                existing.update(u["$set"])
    db.target_payout_prefs.update_one = _update_one_prefs  # type: ignore[attr-defined]

    async def _create_index(*_a, **_kw):
        return "idx"
    db.target_payout_prefs.create_index = _create_index  # type: ignore[attr-defined]
    return db


def _resolve_build_endpoint(db):
    from routes.target_payout_routes import build_target_payout_router
    router = build_target_payout_router(db)
    for route in router.routes:
        if getattr(route, "path", "") == "/target-payout/build" \
                and "POST" in getattr(route, "methods", set()):
            return route.endpoint
    raise RuntimeError("POST /target-payout/build not registered")


def test_build_endpoint_happy_path_returns_seven_stages_all_completed():
    """End-to-end: run the route handler (synchronously via the
    event loop) against a fake DB and check the response ``stages``
    list contains exactly 7 entries, in canonical order, all
    ``completed`` with real (>= 0) timings."""
    from routes.target_payout_routes import STAGE_IDS, BuildIn

    db = _build_fake_db()
    build_fn = _resolve_build_endpoint(db)

    async def _go():
        payload = BuildIn(
            stake=20, target=120, target_type="total_payout",
            max_legs=6, risk_profile="balanced",
            use_saved_market_prefs=False,  # avoids needing prefs doc
        )
        return await build_fn(payload=payload, user={"id": "test-user"})

    out = _run_coro(_go())

    assert "stages" in out, "response missing stages"
    stages = out["stages"]
    assert len(stages) == len(STAGE_IDS)
    for i, row in enumerate(stages):
        assert row["id"] == STAGE_IDS[i], (
            f"stage {i} id mismatch: {row['id']} != {STAGE_IDS[i]}"
        )
        assert row["status"] == "completed", (
            f"{row['id']} status = {row['status']} (expected completed)"
        )
        assert row["elapsed_ms"] >= 0.0

    assert out.get("total_elapsed_ms", -1) >= 0


def test_build_endpoint_all_markets_disabled_marks_only_prefs_failed():
    """When the preferences short-circuit fires, only
    ``apply_market_preferences`` has a non-pending status; every
    downstream stage remains ``pending`` — honest, no fabricated
    completions."""
    from fastapi import HTTPException
    from routes.target_payout_routes import BuildIn, STAGE_IDS

    db = _build_fake_db()
    # Seed a saved prefs doc with empty market list so the route
    # hits the 422 branch.
    db.target_payout_prefs._docs.append({
        "user_id": "test-user",
        "enabled_market_ids": [],
        "version": 1,
        "updated_at": "2026-11-20",
        "created_at": "2026-11-20",
    })

    build_fn = _resolve_build_endpoint(db)

    async def _go():
        payload = BuildIn(
            stake=20, target=120, target_type="total_payout",
            max_legs=6, risk_profile="balanced",
            use_saved_market_prefs=True,
        )
        return await build_fn(payload=payload, user={"id": "test-user"})

    with pytest.raises(HTTPException) as exc:
        _run_coro(_go())
    assert exc.value.status_code == 422
    detail = exc.value.detail
    assert isinstance(detail, dict)
    assert "stages" in detail
    stages = detail["stages"]
    assert len(stages) == len(STAGE_IDS)
    prefs = next(s for s in stages if s["id"] == "apply_market_preferences")
    assert prefs["status"] == "failed"
    downstream = [
        "discover_fixtures", "retrieve_markets", "analyze_statistics",
        "evaluate_probabilities", "optimize_combinations",
        "validate_target_payout",
    ]
    for sid in downstream:
        row = next(s for s in stages if s["id"] == sid)
        assert row["status"] == "pending", (
            f"{sid} must stay pending, got {row['status']}"
        )
