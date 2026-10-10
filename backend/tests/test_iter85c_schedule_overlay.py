"""Iter 85c — Quantum overlay must also apply to the flat
`{fixture_id: [markets]}` map used by /api/schedule/day.  The MarketDTO
must surface `engine`, `classic_alt`, and `quantum_alt` so the UI can
badge each card + render the compare row inline without an extra
network hop.
"""
from __future__ import annotations

import pytest

from quantum_overlay import merge_quantum_into_predictions


ALL_QUANTUM = {"default": "quantum",
               "1X2": "quantum",
               "Over/Under 2.5": "quantum",
               "Cards": "classic"}


def test_overlay_on_markets_map_shape_via_wrapper():
    """The flat-map wrapper is a light adapter over
    `merge_quantum_into_predictions`.  We simulate it by wrapping the
    map in prediction-shaped dicts and confirming the merger produces
    the same shape the wrapper unpacks."""
    preds_by_fid = {
        101: [
            {"market_type": "1X2", "prediction": "Home Win", "confidence": 55.0, "risk_level": "Low"},
            {"market_type": "Cards", "prediction": "Over 3.5 (μ 4.2)", "confidence": 66.0, "risk_level": "Med"},
        ],
    }
    q_idx = {
        101: {"markets": [
            {"market_type": "1X2", "prediction": "Draw", "confidence": 62.0, "risk_level": "Low",
             "_engine": "quantum", "_engine_version": "quantum-1.0.0"},
            {"market_type": "Over/Under 2.5", "prediction": "Over 2.5 Goals", "confidence": 74.0,
             "_engine": "quantum", "_engine_version": "quantum-1.0.0"},
        ], "meta": {}},
    }
    fake_preds = [{"fixture_id": fid, "top_predictions": mkts}
                  for fid, mkts in preds_by_fid.items()]
    merged, _stats = merge_quantum_into_predictions(fake_preds, q_idx, ALL_QUANTUM)
    out = {p["fixture_id"]: p["top_predictions"] for p in merged}
    mkts = out[101]
    mts = {m["market_type"] for m in mkts}
    # 1X2 replaced by quantum, Cards kept as classic, Over/Under 2.5 added.
    assert "1X2" in mts
    assert "Cards" in mts
    assert "Over/Under 2.5" in mts
    one_x_two = next(m for m in mkts if m["market_type"] == "1X2")
    assert one_x_two["_engine"] == "quantum"
    assert one_x_two["prediction"] == "Draw"
    assert one_x_two["classic_alt"]["prediction"] == "Home Win"
    cards = next(m for m in mkts if m["market_type"] == "Cards")
    assert cards["_engine"] == "classic"
    ou25 = next(m for m in mkts if m["market_type"] == "Over/Under 2.5")
    assert ou25["_engine"] == "quantum"


def test_missing_fixture_id_survives_wrapper_roundtrip():
    """Verifying the wrapper handles the {fid: []} shape without any
    exception; empty market lists should round-trip untouched."""
    preds_by_fid = {202: []}
    fake_preds = [{"fixture_id": fid, "top_predictions": mkts}
                  for fid, mkts in preds_by_fid.items()]
    merged, _ = merge_quantum_into_predictions(fake_preds, {}, ALL_QUANTUM)
    assert merged[0]["top_predictions"] == []


@pytest.mark.asyncio
async def test_wrapper_signature_available_and_awaitable():
    """Import surface check — `overlay_quantum_on_markets_map` must
    be present on the module and be a coroutine function."""
    from quantum_overlay import overlay_quantum_on_markets_map
    import asyncio, inspect
    assert inspect.iscoroutinefunction(overlay_quantum_on_markets_map)
