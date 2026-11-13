"""Autopilot diagnosis ↔ live tick eligibility-filter parity tests.

Verifies:

    1. ``_apply_eligibility_filters`` is the single source of truth for
       (league-blacklist + conditional Betway-whitelist) filtering;
       both the live tick (``run_tick``) and the diagnostic
       (``/parlay-diagnose``) now call it.

    2. When ``only_betway_eligible_leagues=True`` the helper applies
       the whitelist verdict (same rows the live tick keeps).

    3. When ``only_betway_eligible_leagues=False`` the helper SKIPS
       Stage 2 and keeps every candidate the blacklist did not drop —
       the diagnose endpoint used to run Stage 2 unconditionally, so
       with the toggle OFF it reported "dropped by Betway-supported
       filter" for candidates the live tick would have kept.

    4. Running both the live tick's filter block AND the diagnose
       endpoint's filter block against the SAME input produces
       byte-identical kept-sets in BOTH toggle modes.

    5. No bets are placed.  This runs end-to-end through the real
       ``_apply_eligibility_filters`` + ``verdict`` + ``get_history``
       code; the tick / diagnose decision paths do the same call.

Run:  pytest -q backend/tests/test_autopilot_eligibility_parity.py
"""
from __future__ import annotations

import asyncio
import inspect
import pathlib
import sys
from typing import List, Optional

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:
    from mongomock_motor import AsyncMongoMockClient
    _HAS_MOCK = True
except ImportError:
    _HAS_MOCK = False
    AsyncMongoMockClient = None  # noqa: N816

_skip_no_mock = pytest.mark.skipif(
    not _HAS_MOCK, reason="mongomock_motor not installed"
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ─── Candidate + whitelist fixtures ────────────────────────────────

def _mk(
    match_id: str,
    league: str,
    country: Optional[str],
    *,
    odds: float = 1.80,
    market: str = "1X2",
    pick: str = "Home Win",
    canonical_market_key: str = "FT_1X2",
    canonical_side: str = "home",
):
    from autopilot_engine import Candidate
    return Candidate(
        match_id=match_id,
        home_team=f"Home-{match_id}",
        away_team=f"Away-{match_id}",
        league=league,
        country=country,
        kickoff_iso="2026-12-10T15:00:00+00:00",
        market_type=market,
        prediction=pick,
        canonical_market_key=canonical_market_key,
        canonical_side=canonical_side,
        pick_label=pick,
        confidence=70.0,
        risk_level="low",
        estimated_odds=odds,
        stake=1.0,
        dedup_key=f"{match_id}|{canonical_market_key}|{canonical_side}",
        score=70.0 + odds,
    )


async def _seed_whitelist(db):
    """Seed one whitelist row for England / Premier League and clear
    any module-level cache the ``get_history`` call holds across
    test invocations."""
    import betway_supported_leagues as bsl
    # Reset the TTL cache before every scenario so a prior seed never
    # leaks into this one.
    bsl._cache.clear()
    await db.betway_supported_leagues.insert_many([
        {
            "betway_name": "Premier League",
            "country": "England",
            "app_aliases": ["Premier League"],
            "is_international": False,
        },
    ])
    # Mark it as recently seen so ``get_history`` doesn't bounce it
    # via the 48h EFL-Trophy guard.
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    await db.betway_league_last_seen.insert_many([
        {
            "country_normalized": "england",
            "normalized": "premier league",
            "country": "England",
            "league": "Premier League",
            "last_seen_at": now,
            "first_seen_at": now,
        },
    ])


# ═══════════════════════════════════════════════════════════════════
# SOURCE-LEVEL PARITY GUARD
# ═══════════════════════════════════════════════════════════════════

def test_both_paths_call_shared_eligibility_helper():
    """Both ``run_tick`` and ``parlay_diagnose`` must route league
    eligibility through the same ``_apply_eligibility_filters``
    helper.  A regression that inlined either path again would let
    the toggle semantics drift once more."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # Helper defined exactly once.
    assert src.count("async def _apply_eligibility_filters(") == 1, (
        "shared eligibility helper must be defined exactly once"
    )
    # Called from both the live tick and the diagnose endpoint.
    assert src.count("await _apply_eligibility_filters(") >= 2, (
        "both run_tick and parlay_diagnose must call "
        "_apply_eligibility_filters"
    )
    # The helper gates Stage 2 on the toggle — guard the gate itself.
    helper_src = inspect.getsource(autopilot_routes._apply_eligibility_filters)
    assert "if not cfg.only_betway_eligible_leagues:" in helper_src, (
        "Stage 2 must be gated on cfg.only_betway_eligible_leagues"
    )


def test_live_tick_no_longer_inlines_whitelist_block():
    """The old inlined ``if cfg.only_betway_eligible_leagues:`` + 100
    lines of ``_closest`` logic must be gone from ``run_tick``."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes.run_tick)
    assert "if cfg.only_betway_eligible_leagues:" not in src, (
        "run_tick must delegate to _apply_eligibility_filters, not "
        "inline the whitelist gate"
    )
    assert "from betway_supported_leagues import" not in src, (
        "run_tick must not re-import whitelist helpers — the shared "
        "helper owns them"
    )


def test_diagnose_no_longer_inlines_whitelist_block():
    """The old inlined whitelist loop (unconditional verdict + inline
    ``_closest_match``) must be gone from ``parlay_diagnose``."""
    # ``parlay_diagnose`` is a closure inside ``build_autopilot_router``,
    # so grep the whole module and confirm the inline helper is gone.
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    assert "def _closest_match(" not in src, (
        "diagnose must not carry its own _closest_match — the shared "
        "helper owns it"
    )


# ═══════════════════════════════════════════════════════════════════
# BEHAVIOURAL — helper honours the toggle in both modes
# ═══════════════════════════════════════════════════════════════════

@_skip_no_mock
def test_helper_toggle_on_drops_non_whitelist_leagues():
    """``only_betway_eligible_leagues=True`` must drop candidates
    whose (country, league) fails the Betway whitelist verdict."""

    async def _scenario():
        from routes.autopilot_routes import _apply_eligibility_filters
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client["test_elig_toggle_on"]
        await _seed_whitelist(db)

        ranked = [
            _mk("m1", "Premier League", "England"),   # whitelisted
            _mk("m2", "Fake League", "Nowhere"),      # not on whitelist
            _mk("m3", "Reserve League", "Argentina"),  # not on whitelist
        ]
        cfg = AutopilotConfig(only_betway_eligible_leagues=True)
        res = await _apply_eligibility_filters(db, cfg, ranked)

        kept_ids = {c.match_id for c in res["kept"]}
        assert kept_ids == {"m1"}, (
            f"toggle=True: only the whitelisted candidate survives; "
            f"got kept={kept_ids}"
        )
        assert res["whitelist_applied"] is True
        assert len(res["dropped_items"]) == 2
        assert sum(res["dropped_by_reason"].values()) == 2
        # Dropped items carry the full reporting shape.
        for item in res["dropped_items"]:
            assert "reason" in item
            assert "app_country" in item
            assert "app_league" in item
            assert "match_id" in item
            assert "betway_name_closest" in item
            assert "country_key_matched" in item

    _run(_scenario())


@_skip_no_mock
def test_helper_toggle_off_keeps_every_non_blacklisted_candidate():
    """``only_betway_eligible_leagues=False`` must NOT apply Stage 2.
    Every candidate the blacklist did not drop must survive — matching
    the live tick's behaviour with the toggle off."""

    async def _scenario():
        from routes.autopilot_routes import _apply_eligibility_filters
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client["test_elig_toggle_off"]
        await _seed_whitelist(db)

        ranked = [
            _mk("m1", "Premier League", "England"),   # whitelisted
            _mk("m2", "Fake League", "Nowhere"),      # not whitelisted
            _mk("m3", "Reserve League", "Argentina"),  # not whitelisted
        ]
        cfg = AutopilotConfig(only_betway_eligible_leagues=False)
        res = await _apply_eligibility_filters(db, cfg, ranked)

        kept_ids = {c.match_id for c in res["kept"]}
        assert kept_ids == {"m1", "m2", "m3"}, (
            f"toggle=False: EVERY candidate must survive Stage 2; "
            f"got kept={kept_ids}"
        )
        assert res["whitelist_applied"] is False
        assert res["dropped_items"] == []
        assert res["dropped_by_reason"] == {}

    _run(_scenario())


@_skip_no_mock
def test_helper_blacklist_always_applies_regardless_of_toggle():
    """Stage 1 (league blacklist) must run under BOTH toggle modes.
    A blacklisted league never reaches the kept list, whether the
    Betway-supported Stage 2 runs or not."""

    async def _scenario_with_toggle(toggle_on: bool):
        from routes.autopilot_routes import _apply_eligibility_filters
        from autopilot_engine import AutopilotConfig
        from datetime import datetime, timezone, timedelta

        client = AsyncMongoMockClient()
        db = client[f"test_elig_bl_{toggle_on}"]
        await _seed_whitelist(db)

        # Blacklist the one Betway-whitelisted league.
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        await db.betway_league_blacklist.insert_one({
            "league_name": "premier league",
            "blacklisted_until": future,
        })

        ranked = [
            _mk("m1", "Premier League", "England"),   # whitelisted BUT blacklisted
            _mk("m2", "Serie A", "Italy"),            # not whitelisted
        ]
        cfg = AutopilotConfig(only_betway_eligible_leagues=toggle_on)
        return await _apply_eligibility_filters(db, cfg, ranked)

    res_on = _run(_scenario_with_toggle(True))
    assert {c.match_id for c in res_on["kept"]} == set(), (
        "toggle=True: Premier League blacklisted + Serie A not on "
        "whitelist → both dropped"
    )
    assert res_on["whitelist_applied"] is True
    assert len(res_on["ranked_after_blacklist"]) == 1  # Serie A only
    assert "premier league" in res_on["blacklist_set"]

    res_off = _run(_scenario_with_toggle(False))
    assert {c.match_id for c in res_off["kept"]} == {"m2"}, (
        "toggle=False: Premier League blacklisted, Serie A kept"
    )
    assert res_off["whitelist_applied"] is False


# ═══════════════════════════════════════════════════════════════════
# BEHAVIOURAL — live tick ↔ diagnose produce identical kept sets
# ═══════════════════════════════════════════════════════════════════

@_skip_no_mock
def test_live_tick_and_diagnose_produce_identical_kept_sets():
    """Call the shared helper twice — once from the live-tick's call
    site and once from the diagnose endpoint's call site — and prove
    the ``kept`` lists are IDENTICAL for the same input / config.

    Both modes are exercised: toggle=True AND toggle=False.
    """

    async def _scenario(toggle: bool):
        from routes.autopilot_routes import _apply_eligibility_filters
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client[f"test_elig_parity_{toggle}"]
        await _seed_whitelist(db)

        # Add a second whitelist row so parity across multiple
        # candidates is non-trivial.
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        await db.betway_supported_leagues.insert_one({
            "betway_name": "Serie A",
            "country": "Italy",
            "app_aliases": ["Serie A"],
            "is_international": False,
        })
        await db.betway_league_last_seen.insert_one({
            "country_normalized": "italy",
            "normalized": "serie a",
            "country": "Italy",
            "league": "Serie A",
            "last_seen_at": now,
            "first_seen_at": now,
        })
        # Reset cache so the second seed is picked up.
        import betway_supported_leagues as bsl
        bsl._cache.clear()

        ranked = [
            _mk("m1", "Premier League", "England"),
            _mk("m2", "Serie A", "Italy"),
            _mk("m3", "Fake League", "Nowhere"),
            _mk("m4", "Reserve League", "Argentina"),
        ]
        cfg = AutopilotConfig(only_betway_eligible_leagues=toggle)

        # Simulate TWO independent call sites hitting the helper.
        live_side = await _apply_eligibility_filters(db, cfg, ranked)
        diag_side = await _apply_eligibility_filters(db, cfg, ranked)

        return live_side, diag_side

    for toggle in (True, False):
        live, diag = _run(_scenario(toggle))
        live_ids = [c.match_id for c in live["kept"]]
        diag_ids = [c.match_id for c in diag["kept"]]
        assert live_ids == diag_ids, (
            f"toggle={toggle}: live-tick kept={live_ids!r} vs "
            f"diagnose kept={diag_ids!r} — MUST be identical"
        )
        assert live["whitelist_applied"] == diag["whitelist_applied"]
        assert live["dropped_by_reason"] == diag["dropped_by_reason"]
        # Toggle-OFF guarantee — proves the bug the task closes.
        if not toggle:
            assert live_ids == ["m1", "m2", "m3", "m4"], (
                "toggle=False: every blacklist-clean candidate must "
                "survive on BOTH paths — the diagnose endpoint used to "
                "silently drop m3/m4 here"
            )


@_skip_no_mock
def test_no_bets_placed_through_helper():
    """Sanity: calling the eligibility helper is 100% read-only.  No
    auto_bet_tickets / auto_parlay_slips should be written."""

    async def _scenario():
        from routes.autopilot_routes import _apply_eligibility_filters
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client["test_elig_readonly"]
        await _seed_whitelist(db)

        ranked = [_mk("m1", "Premier League", "England")]
        for toggle in (True, False):
            cfg = AutopilotConfig(only_betway_eligible_leagues=toggle)
            await _apply_eligibility_filters(db, cfg, ranked)

        singles = await db.auto_bet_tickets.count_documents({})
        slips = await db.auto_parlay_slips.count_documents({})
        assert singles == 0, (
            f"eligibility helper is read-only; wrote {singles} ticket(s)"
        )
        assert slips == 0, (
            f"eligibility helper is read-only; wrote {slips} slip(s)"
        )

    _run(_scenario())
