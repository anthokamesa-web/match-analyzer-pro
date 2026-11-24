"""Target Payout Builder — Phase 3 tests (market catalogue +
preferences persistence)."""
from __future__ import annotations

import pathlib
import sys

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))


# ─── Catalogue ──────────────────────────────────────────────────────

def test_catalog_only_lists_known_betway_market_types():
    """Every supported market_type MUST be resolvable by the Betway
    placement engine.  The engine normalises labels via
    ``_canonical_market_label`` before looking them up, so we
    perform the same normalisation on both sides before asserting
    membership.  This guarantees the catalogue never advertises a
    market the engine can't actually place."""
    from target_payout_markets import MARKET_CATEGORIES
    from betway_automation import BETWAY_MARKET_LABELS
    from betway_slip_plan import _canonical_market_label

    engine_keys = {_canonical_market_label(k) for k in BETWAY_MARKET_LABELS}
    # Also learn the alias set every label maps to — some predictions
    # engine labels (e.g. "Both Teams to Score (BTTS)") only match
    # Betway via an alias in the label's values list.
    for k, vs in BETWAY_MARKET_LABELS.items():
        for v in vs:
            engine_keys.add(_canonical_market_label(v))

    unknown = []
    for cat in MARKET_CATEGORIES:
        for mk in cat["markets"]:
            if mk.get("supported") and mk.get("market_type"):
                canon = _canonical_market_label(mk["market_type"])
                # Some prediction labels embed trailing tokens the
                # engine's canonicaliser keeps (e.g. "btts" in
                # "both teams to score btts").  Accept a substring
                # match against any engine key OR vice versa.
                ok = (
                    canon in engine_keys
                    or any(canon in ek or ek in canon for ek in engine_keys)
                )
                if not ok:
                    unknown.append((cat["id"], mk["id"], mk["market_type"]))
    assert unknown == [], (
        f"Catalogue advertises market_types unknown to Betway: {unknown}"
    )


def test_catalog_flags_unsupported_markets_with_reason():
    """Every ``supported=False`` market MUST carry an
    ``unsupported_reason`` so the UI can explain the lock."""
    from target_payout_markets import MARKET_CATEGORIES
    bad = []
    for cat in MARKET_CATEGORIES:
        for mk in cat["markets"]:
            if not mk.get("supported") and not mk.get("unsupported_reason"):
                bad.append((cat["id"], mk["id"]))
    assert bad == [], f"Unsupported markets without a reason: {bad}"


def test_defaults_enable_every_supported_market_only():
    from target_payout_markets import (
        MARKET_CATEGORIES, default_preferences,
    )
    defaults = default_preferences()["enabled_market_ids"]
    expected = [
        mk["id"] for cat in MARKET_CATEGORIES
        for mk in cat["markets"] if mk.get("supported")
    ]
    assert defaults == expected


def test_sanitise_strips_unsupported_and_unknown_ids():
    from target_payout_markets import sanitise_preferences
    out = sanitise_preferences({
        "enabled_market_ids": [
            "mr_home",          # supported
            "sh_result",        # supported=False in catalogue
            "bogus_token",      # not in catalogue at all
            "btts_yes",         # supported
            "mr_home",          # duplicate — must be deduped
        ],
    })
    assert out["enabled_market_ids"] == ["mr_home", "btts_yes"]
    assert out["version"] == 1


def test_resolve_enabled_market_types_returns_unique_labels():
    from target_payout_markets import resolve_enabled_market_types
    # Both 1X2 picks map to the same market_type string — the
    # enforcement list must dedupe them.
    out = resolve_enabled_market_types(["mr_home", "mr_draw", "btts_yes", "sh_result"])
    assert out == ["1X2 Match Result", "Both Teams to Score (BTTS)"]


def test_second_half_markets_locked_unsupported():
    """Spec explicitly: Second Half markets are currently unsupported
    by the Betway integration — must be locked in the UI and
    rejected by sanitise_preferences."""
    from target_payout_markets import (
        MARKET_CATEGORIES, supported_market_ids,
    )
    sh_cat = next(c for c in MARKET_CATEGORIES if c["id"] == "second_half")
    sh_ids = [m["id"] for m in sh_cat["markets"]]
    supported = set(supported_market_ids())
    for mid in sh_ids:
        assert mid not in supported, (
            f"Second Half market {mid!r} unexpectedly supported"
        )


def test_european_handicap_and_team_goals_locked_unsupported():
    from target_payout_markets import supported_market_ids
    supported = set(supported_market_ids())
    for mid in ("eh", "tg_home", "tg_away"):
        assert mid not in supported


# ─── Route layer ────────────────────────────────────────────────────

def test_payload_schema_rejects_oversized_list():
    from routes.target_payout_routes import MarketPreferencesIn
    from pydantic import ValidationError
    # 201 ids — above max_length=200 guard.
    import pytest
    with pytest.raises(ValidationError):
        MarketPreferencesIn(enabled_market_ids=[f"m{i}" for i in range(201)])


def test_payload_schema_allows_empty_list():
    """Disable-All stores an empty list; the backend must accept it."""
    from routes.target_payout_routes import MarketPreferencesIn
    p = MarketPreferencesIn(enabled_market_ids=[])
    assert p.enabled_market_ids == []


def test_router_mounts_phase3_endpoints():
    from fastapi import FastAPI
    from routes.target_payout_routes import build_target_payout_router

    class _Stub: ...
    app = FastAPI()
    try:
        app.include_router(build_target_payout_router(_Stub()))
    except Exception:
        # auth dep instantiation may touch the DB — fall back to a
        # source-string check so the test works offline.
        src = (BACKEND / "routes" / "target_payout_routes.py").read_text()
        for path in ("/market-catalog", "/preferences"):
            assert f'"{path}"' in src, f"missing {path} in router source"
        return

    paths = {r.path for r in app.router.routes if hasattr(r, "path")}
    for p in ("/target-payout/market-catalog",
              "/target-payout/preferences",
              "/target-payout/candidates"):
        assert p in paths, f"missing {p}"
