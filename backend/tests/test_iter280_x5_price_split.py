"""Iter 280 — x5 price semantics (model-implied vs bookmaker).

Model-implied prices (`100 / confidence`) are informational only.
Bookmaker combined odds must be rendered as "unavailable" whenever
any leg's quote is missing or stale — we NEVER substitute the model
price.

Covered scenarios (both price definitions, both unified clamps,
every "unavailable" trigger):

  1. Canonical model-implied price formula is identical across
     ``x5_list_builder.model_implied_price`` and the legacy aliases
     ``x5_list_builder.implied_odds`` / ``x5_elite._implied_odds``.
  2. Model target (``MODEL_TARGET_PRODUCT``) is explicitly named and
     surfaced in return envelopes alongside legacy aliases.
  3. Bookmaker combined odds: missing price, invalid price, missing
     timestamp, stale timestamp, no legs → each returns
     ``available=False`` with a distinct reason and ``product=None``.
     A fully-quoted fresh set returns ``available=True`` with the
     product.
  4. Bookmaker combined NEVER falls back to the model price under
     any failure mode.
  5. ``select_x5_elite`` return envelope exposes both the model and
     the bookmaker fields; snapshot consumers can tell them apart.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List

import pytest

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ─── 1. Canonical formula identity across backend entry points ──────

def test_model_implied_price_formula_identical_everywhere():
    from x5_list_builder import model_implied_price, implied_odds
    from x5_elite import _implied_odds

    for conf in (1, 2, 50, 62, 85, 95, 99, 100, -5, "not-a-number", None):
        canonical = model_implied_price(conf)
        legacy_list = implied_odds(conf)
        legacy_elite = _implied_odds(conf)
        assert canonical == legacy_list == legacy_elite, (
            f"price formula diverged for conf={conf!r}: "
            f"canonical={canonical} list={legacy_list} elite={legacy_elite}"
        )


def test_model_implied_price_clamping_boundaries():
    from x5_list_builder import model_implied_price

    # Very low confidence → price clamped to upper bound 50.0.
    assert model_implied_price(0) == 50.0           # clamped to 99
    assert model_implied_price(1) == 50.0           # clamped
    # Very high confidence → price clamped to lower bound 1.05.
    assert model_implied_price(100) <= 1.05 + 1e-9
    # Stable midpoint.
    assert 1.17 < model_implied_price(85) < 1.18


def test_model_target_product_explicit_name():
    from x5_list_builder import MODEL_TARGET_PRODUCT, TARGET_PARLAY_ODDS
    from x5_elite import TARGET_PARLAY_ODDS as ELITE_TARGET
    assert MODEL_TARGET_PRODUCT == 5.0
    # Legacy aliases still line up for backwards compat.
    assert TARGET_PARLAY_ODDS == MODEL_TARGET_PRODUCT
    assert ELITE_TARGET == MODEL_TARGET_PRODUCT


# ─── 2. bookmaker_combined: missing / invalid / stale / no_legs ─────

def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat()


def test_bookmaker_combined_missing_price():
    from x5_list_builder import bookmaker_combined
    now = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    legs = [
        {"bookmaker_price": None, "bookmaker_price_fetched_at": _iso(now)},
        {"bookmaker_price": 1.50, "bookmaker_price_fetched_at": _iso(now)},
    ]
    r = bookmaker_combined(legs, now_utc=now)
    assert r["available"] is False
    assert r["product"] is None
    assert r["reason"] == "missing_price"
    assert r["details"]["missing"] == 1


def test_bookmaker_combined_invalid_price():
    from x5_list_builder import bookmaker_combined
    now = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    # price must be strictly > 1.0 (books quote decimal odds > 1.00).
    legs = [{"bookmaker_price": 0.98, "bookmaker_price_fetched_at": _iso(now)}]
    r = bookmaker_combined(legs, now_utc=now)
    assert r["available"] is False
    assert r["reason"] == "invalid_price"


def test_bookmaker_combined_missing_timestamp():
    from x5_list_builder import bookmaker_combined
    now = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    legs = [
        {"bookmaker_price": 1.50, "bookmaker_price_fetched_at": None},
        {"bookmaker_price": 2.00, "bookmaker_price_fetched_at": "not-a-date"},
    ]
    r = bookmaker_combined(legs, now_utc=now)
    assert r["available"] is False
    assert r["reason"] == "missing_timestamp"


def test_bookmaker_combined_stale_timestamp():
    from x5_list_builder import bookmaker_combined, BOOKMAKER_PRICE_MAX_STALENESS_S
    now = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    stale_at = now - timedelta(seconds=BOOKMAKER_PRICE_MAX_STALENESS_S + 10)
    legs = [
        {"bookmaker_price": 1.50, "bookmaker_price_fetched_at": _iso(stale_at)},
        {"bookmaker_price": 2.00, "bookmaker_price_fetched_at": _iso(now)},
    ]
    r = bookmaker_combined(legs, now_utc=now)
    assert r["available"] is False
    assert r["reason"] == "stale_price"
    assert r["details"]["stale"] == 1


def test_bookmaker_combined_no_legs():
    from x5_list_builder import bookmaker_combined
    r = bookmaker_combined([], now_utc=datetime(2026, 2, 10, tzinfo=timezone.utc))
    assert r["available"] is False
    assert r["product"] is None
    assert r["reason"] == "no_legs"


def test_bookmaker_combined_fully_quoted_fresh():
    from x5_list_builder import bookmaker_combined
    now = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    legs = [
        {"bookmaker_price": 1.50, "bookmaker_price_fetched_at": _iso(now)},
        {"bookmaker_price": 2.00, "bookmaker_price_fetched_at": _iso(now)},
        {"bookmaker_price": 1.80, "bookmaker_price_fetched_at": _iso(now - timedelta(seconds=30))},
    ]
    r = bookmaker_combined(legs, now_utc=now)
    assert r["available"] is True
    assert r["reason"] is None
    # 1.50 * 2.00 * 1.80 = 5.40.
    assert abs(r["product"] - 5.40) < 1e-6


def test_bookmaker_combined_never_substitutes_model_price():
    """Even when a leg has a very high confidence (strong model price),
    an unavailable bookmaker quote must NOT be replaced with the model
    price."""
    from x5_list_builder import bookmaker_combined, model_implied_price
    now = datetime(2026, 2, 10, 12, 0, 0, tzinfo=timezone.utc)
    legs = [{
        "confidence": 85.0,
        "bookmaker_price": None,
        "bookmaker_price_fetched_at": None,
    }]
    r = bookmaker_combined(legs, now_utc=now)
    assert r["available"] is False
    assert r["product"] is None
    # And the model price is strictly > 1.0 — proving we did NOT
    # fall back to it (which would have yielded product = 1.176).
    assert model_implied_price(85.0) > 1.0


# ─── 3. select_x5_elite envelope exposes explicit model fields ──────

async def _select_envelope_scenario():
    from x5_elite import select_x5_elite

    db = AsyncMongoMockClient()["test_iter280_envelope"]
    # Empty schedule → the selector still runs, returns zero picks and
    # exposes both model and bookmaker fields (unavailable, no_legs).
    res = await select_x5_elite(db, {"leagues": []})

    # Explicit model fields present with correct names.
    assert "model_product" in res
    assert "model_target_product" in res
    assert "model_target_hit" in res
    assert res["model_target_product"] == 5.0
    assert isinstance(res["model_target_hit"], bool)

    # Legacy aliases preserved so existing readers still work.
    assert res["product"] == res["model_product"]
    assert res["hit_target"] == res["model_target_hit"]
    assert res["target_product"] == res["model_target_product"]

    # Bookmaker fields present AND not substituting.
    assert res["bookmaker_product_available"] is False
    assert res["bookmaker_product"] is None
    assert res["bookmaker_product_reason"] in ("no_legs", "missing_price")
    assert "bookmaker_product_details" in res


def test_select_x5_elite_envelope_has_split_price_fields():
    if not _HAS_MOCK:
        pytest.skip("mongomock_motor not installed")
    _run(_select_envelope_scenario())
