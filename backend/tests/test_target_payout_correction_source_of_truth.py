"""Correction tests (2026-02) — Target Payout Builder must be a
pure consumer of the Schedule's Quantum Engine predictions.

These tests enforce the user's correction brief:

  * Every leg the builder emits must originate from a row that
    exists in ``db.compiled_predictions`` (the SAME collection the
    Schedule's ``/api/predictions/tiered`` endpoint reads).
  * ``confidence`` and ``odds`` on every emitted leg must equal
    the source values byte-for-byte — no recomputation.
  * ``prediction_key`` (composite identity used throughout the
    app) and ``generated_at`` (parent prediction timestamp) must
    be propagated end-to-end.
  * ``source = "compiled_predictions"`` must be stamped on every
    leg; the build response must carry a ``predictions_source``
    block that names the shared endpoint.
  * The builder must never return a (fixture, market, pick) that
    isn't in the source dataset.
"""
from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from tests.test_target_payout_phase1 import (  # noqa: E402
    _FakeColl, _FakeDB, _match, _tier_doc, _run,
)


def _seed_preds(n: int, *, conf: float = 75.0, odds: float = 1.70,
                 generated_at: str = "2026-02-15T10:00:00+00:00"):
    """Build ``n`` compiled_predictions-style match+top_predictions
    tuples with explicit ``generated_at`` on the parent doc."""
    out = []
    for i in range(n):
        m = _match(
            fixture_id=2000 + i,
            league_name=f"L{i % 3}",
            country="C",
            home=f"Home{i}", away=f"Away{i}",
        )
        top = [
            {
                "market_type": "1X2 Match Result",
                "prediction": "Home Win",
                "confidence": conf + (i * 0.1),  # distinct per row
                "odds": odds + (i * 0.01),        # distinct per row
                "risk_level": "Low",
                "edge": 3.2,
                "trust_score": 2,
            }
        ]
        out.append((m, top, generated_at))
    return out


def _tier_doc_with_gen_at(day, tier, triples):
    """Variant of ``_tier_doc`` that stamps each prediction's
    ``generated_at`` so our test can prove the field is propagated."""
    preds = []
    for (m, top, gen_at) in triples:
        preds.append({
            "match": m,
            "top_predictions": top,
            "generated_at": gen_at,
        })
    return {"day": day, "tier": tier, "predictions": preds}


# ── 1. Pure pass-through of the Quantum Engine's values ───────────

def test_candidate_pool_passes_through_confidence_and_odds_unchanged():
    from target_payout_candidates import assemble_candidate_pool

    triples = _seed_preds(6, conf=72.0, odds=1.80)
    db = _FakeDB(compiled=[_tier_doc_with_gen_at("today", "gold", triples)])

    pool = _run(assemble_candidate_pool(db, date_window="today"))
    assert pool["total_candidates"] == 6
    for cand in pool["candidates"]:
        # fixture_id lets us look the source pick back up
        i = int(cand["fixture_id"]) - 2000
        src_conf = 72.0 + (i * 0.1)
        src_odds = round(1.80 + (i * 0.01), 10)
        assert cand["confidence"] == src_conf, (
            f"confidence MUTATED for fixture {cand['fixture_id']}: "
            f"source={src_conf}, output={cand['confidence']}"
        )
        assert abs(cand["odds"] - src_odds) < 1e-9, (
            f"odds MUTATED for fixture {cand['fixture_id']}: "
            f"source={src_odds}, output={cand['odds']}"
        )


def test_candidate_pool_propagates_prediction_key_and_generated_at_and_source():
    from target_payout_candidates import assemble_candidate_pool

    gen_at = "2026-02-15T12:34:56+00:00"
    triples = _seed_preds(3, generated_at=gen_at)
    db = _FakeDB(compiled=[_tier_doc_with_gen_at("today", "gold", triples)])

    pool = _run(assemble_candidate_pool(db, date_window="today"))
    for cand in pool["candidates"]:
        assert cand.get("source") == "compiled_predictions"
        assert cand.get("generated_at") == gen_at
        # prediction_key is lowercased (market|prediction); match_id
        # is kept raw.  Composite shape = match_id|market|pick.
        key = cand["prediction_key"]
        parts = key.split("|")
        assert len(parts) == 3, f"prediction_key must be 3-tuple, got {key!r}"
        assert parts[0] == str(cand["match_id"])
        assert parts[1] == "1x2 match result"
        assert parts[2] == "home win"


# ── 2. Builder preserves identity + source on each emitted leg ────

def test_generated_legs_carry_source_and_prediction_key():
    from target_payout_candidates import assemble_candidate_pool
    from target_payout_builder import generate_strategies

    triples = _seed_preds(8, conf=75.0, odds=1.70)
    db = _FakeDB(compiled=[_tier_doc_with_gen_at("today", "gold", triples)])
    pool = _run(assemble_candidate_pool(db, date_window="today"))

    out = generate_strategies(
        config={
            "stake": 10, "target": 80, "target_type": "total_payout",
            "max_legs": 6, "risk_profile": "balanced",
        },
        candidate_pool=pool["candidates"],
    )
    assert out["ok"] is True
    alts = out["alternatives"]
    assert len(alts) > 0
    for alt in alts:
        for leg in alt["legs"]:
            assert leg.get("source") == "compiled_predictions", (
                f"leg missing source stamp: {leg}"
            )
            assert leg.get("prediction_key"), (
                f"leg missing prediction_key: {leg}"
            )
            assert leg.get("generated_at"), (
                f"leg missing generated_at: {leg}"
            )
            # The leg's (match_id, market_type, prediction) tuple
            # must EXIST in the source candidate pool — no fabricated
            # picks.
            src_keys = {
                (c["match_id"], c["market_type"], c["prediction"])
                for c in pool["candidates"]
            }
            assert (
                str(leg["match_id"]), leg["market_type"], leg["prediction"],
            ) in src_keys, (
                f"leg fabricated a pick not present in the source pool: {leg}"
            )


def test_generated_legs_preserve_confidence_and_odds_byte_for_byte():
    """The builder MUST NOT recompute confidence or odds — the
    values on each emitted leg must equal the Quantum Engine's
    stored values exactly."""
    from target_payout_candidates import assemble_candidate_pool
    from target_payout_builder import generate_strategies

    triples = _seed_preds(10, conf=78.0, odds=1.60)
    db = _FakeDB(compiled=[_tier_doc_with_gen_at("today", "gold", triples)])
    pool = _run(assemble_candidate_pool(db, date_window="today"))
    pool_by_key = {
        (c["match_id"], c["market_type"], c["prediction"]): c
        for c in pool["candidates"]
    }

    out = generate_strategies(
        config={
            "stake": 20, "target": 160, "target_type": "total_payout",
            "max_legs": 8, "risk_profile": "balanced",
        },
        candidate_pool=pool["candidates"],
    )
    for alt in out["alternatives"]:
        for leg in alt["legs"]:
            src = pool_by_key[(
                str(leg["match_id"]), leg["market_type"], leg["prediction"],
            )]
            assert leg["confidence"] == src["confidence"], (
                f"confidence RECOMPUTED: {leg['confidence']} != {src['confidence']}"
            )
            assert leg["odds"] == src["odds"], (
                f"odds RECOMPUTED: {leg['odds']} != {src['odds']}"
            )


# ── 3. Disabled markets never selected (preferences hard-filter) ──

def test_disabled_market_never_appears_in_pool_or_legs():
    """The builder must apply market preferences at SELECTION
    time (DB whitelist), not display time.  A disabled market
    must not appear in the candidate pool OR in any emitted leg."""
    from target_payout_candidates import assemble_candidate_pool
    from target_payout_builder import generate_strategies

    # Seed a mixed pool: Match Result and Over/Under — simulate the
    # user disabling Over/Under markets via `market_whitelist`.
    triples = []
    for i in range(6):
        m = _match(fixture_id=3000 + i, league_name=f"L{i}", country="C")
        triples.append((m, [
            {"market_type": "1X2 Match Result", "prediction": "Home Win",
             "confidence": 75.0, "odds": 1.70},
            {"market_type": "Over/Under 2.5 Goals", "prediction": "Over 2.5",
             "confidence": 68.0, "odds": 1.85},
        ], "2026-02-15T10:00:00+00:00"))
    db = _FakeDB(compiled=[_tier_doc_with_gen_at("today", "gold", triples)])

    pool = _run(assemble_candidate_pool(
        db, date_window="today",
        market_whitelist=["1X2 Match Result"],  # only 1X2 enabled
    ))
    # No O/U candidate leaked through.
    for c in pool["candidates"]:
        assert c["market_type"] == "1X2 Match Result"
    # Builder can only emit from the pool; verify legs inherit that.
    out = generate_strategies(
        config={"stake": 10, "target": 60, "target_type": "total_payout",
                "max_legs": 6, "risk_profile": "balanced"},
        candidate_pool=pool["candidates"],
    )
    for alt in out["alternatives"]:
        for leg in alt["legs"]:
            assert leg["market_type"] == "1X2 Match Result"


# ── 4. Build response carries the predictions_source block ───────

def test_build_response_advertises_shared_source_endpoint():
    """The /target-payout/build response must include a
    ``predictions_source`` block naming the shared Schedule
    endpoint so clients + support can confirm no second engine."""
    from routes.target_payout_routes import build_target_payout_router, BuildIn

    triples = _seed_preds(10, conf=78.0, odds=1.60)
    db = _FakeDB(compiled=[_tier_doc_with_gen_at("today", "gold", triples)])
    db.target_payout_prefs = _FakeColl([])
    db.target_payout_builds = _FakeColl([])

    async def _insert(doc):
        db.target_payout_builds._docs.append(doc)
    db.target_payout_builds.insert_one = _insert  # type: ignore[attr-defined]

    router = build_target_payout_router(db)
    build_fn = next(
        r.endpoint for r in router.routes
        if getattr(r, "path", "") == "/target-payout/build"
        and "POST" in getattr(r, "methods", set())
    )

    async def _go():
        payload = BuildIn(
            stake=20, target=160, target_type="total_payout",
            max_legs=6, risk_profile="balanced",
            use_saved_market_prefs=False,
        )
        return await build_fn(payload=payload, user={"id": "u"})

    out = _run(_go())
    src = out.get("predictions_source")
    assert isinstance(src, dict)
    assert src.get("collection") == "compiled_predictions"
    assert src.get("endpoint") == "/api/predictions/tiered"
    assert src.get("mode") == "read-only"
    assert "Quantum Engine" in (src.get("note") or "")


# ── 5. Never fabricate when the pool is empty ────────────────────

def test_empty_pool_returns_no_alternatives_never_fabricates():
    from target_payout_builder import generate_strategies
    out = generate_strategies(
        config={"stake": 20, "target": 500, "target_type": "total_payout",
                "max_legs": 8, "risk_profile": "balanced"},
        candidate_pool=[],
    )
    # Even with target_odds computable, zero source candidates must
    # yield zero alternatives — the builder cannot invent picks.
    assert out["ok"] is True
    assert out["alternatives"] == []
    # And every strategy explains WHY it was skipped.
    assert len(out["skipped_strategies"]) == 3
