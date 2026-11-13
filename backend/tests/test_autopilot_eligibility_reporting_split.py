"""2026-02 — Eligibility reporting split in ``run_tick``.

Verifies:

1. ``blacklist_removed_count`` is reported SEPARATELY from
   ``betway_filter_removed_count``.
2. The whitelist before/after/removed counts are derived from
   ``ranked_after_blacklist`` → ``kept`` (NOT from the original
   ranked list) so blacklist drops don't leak into the Betway-filter
   counters.
3. The invariant::

       envelope["betway_filter_removed_count"]
           == len(envelope["betway_filter_removed_items"])
           == sum(envelope["betway_filter_removed"].values())

   holds whenever Stage 2 ran.
4. The placement boundary is stubbed so the test can never place
   real bets (``_place_worker`` is replaced with a call-tracking
   no-op AND the autobet master-kill is OFF).

The scenario constructs one blacklist removal + one whitelist
removal + one kept candidate, then calls ``run_tick`` end-to-end.

Run: ``pytest -q backend/tests/test_autopilot_eligibility_reporting_split.py``
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import sys
from typing import Any, Dict, List, Optional

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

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
    not _HAS_MOCK, reason="mongomock_motor not installed",
)


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _mk(
    match_id: str,
    league: str,
    country: Optional[str],
    *,
    odds: float = 1.80,
    confidence: float = 72.0,
):
    from autopilot_engine import Candidate
    return Candidate(
        match_id=match_id,
        home_team=f"Home-{match_id}",
        away_team=f"Away-{match_id}",
        league=league,
        country=country,
        kickoff_iso="2026-12-10T15:00:00+00:00",
        market_type="1X2",
        prediction="Home Win",
        canonical_market_key="FT_1X2",
        canonical_side="home",
        pick_label="Home Win",
        confidence=confidence,
        risk_level="low",
        estimated_odds=odds,
        stake=1.0,
        dedup_key=f"{match_id}|FT_1X2|home",
        score=confidence + odds,
    )


async def _seed_whitelist_and_blacklist(db):
    """Seed:
      * One Betway whitelist row for England / Premier League (so a
        Premier League candidate survives the whitelist).
      * The ``second division`` league on the active blacklist so a
        candidate in that league is removed by Stage 1.
    """
    import betway_supported_leagues as bsl
    bsl._cache.clear()

    from datetime import datetime, timezone, timedelta
    now = datetime.now(timezone.utc).isoformat()
    await db.betway_supported_leagues.insert_many([
        {
            "betway_name": "Premier League",
            "country": "England",
            "app_aliases": ["Premier League"],
            "is_international": False,
        },
    ])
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

    # Blacklist Stage 1 — one league is actively blacklisted.
    future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    await db.betway_league_blacklist.insert_one({
        "league_name": "second division",
        "blacklisted_until": future,
    })


@_skip_no_mock
def test_tick_reports_blacklist_and_whitelist_removals_separately(monkeypatch):
    """End-to-end ``run_tick`` with:
      * 1 kept candidate (Premier League / England — whitelisted).
      * 1 blacklist removal (Second Division / Any country).
      * 1 whitelist removal (Fake League / Nowhere).

    Verifies the three envelope invariants and asserts the stubbed
    placement boundary is never called.
    """

    async def _scenario():
        from routes import autopilot_routes
        from routes.autopilot_routes import run_tick
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client["test_tick_elig_split"]
        await _seed_whitelist_and_blacklist(db)

        # Stub config loader → AutopilotConfig with whitelist ON so
        # Stage 2 runs.  Autobet master-kill OFF so run_tick aborts
        # before placement — defence-in-depth against the test
        # accidentally touching the worker.
        cfg = AutopilotConfig(
            enabled=True,
            only_betway_eligible_leagues=True,
        )

        async def _fake_load_config(_db, _user_id):
            return cfg

        async def _fake_bets_today(_db, _user_id):
            return []

        class _FakeSchedule:
            def model_dump(self):
                return {}

        async def _fake_get_day_schedule(_db, _today, engine="standard"):
            return _FakeSchedule()

        ranked = [
            _mk("m1", "Premier League", "England"),     # survives both stages
            _mk("m2", "Second Division", "Narnia"),     # dropped by BLACKLIST
            _mk("m3", "Fake League", "Nowhere"),        # dropped by WHITELIST
        ]

        def _fake_rank_candidates(payload, config, live_fixture_ids=None):
            return list(ranked)

        class _FakeAutobetCfg:
            enabled = False  # master-kill OFF — placement path aborts
            dry_run_first_n = 0

        async def _fake_load_autobet_config(_db, _user_id):
            return _FakeAutobetCfg()

        place_worker_calls: List[Any] = []

        async def _fake_place_worker(*_args, **_kwargs):
            # Hard stub — recorded but never actually places a bet.
            place_worker_calls.append((_args, _kwargs))

        # Patch the live tick's boundary helpers.
        monkeypatch.setattr(autopilot_routes, "_load_config",
                            _fake_load_config)
        monkeypatch.setattr(autopilot_routes, "_bets_today",
                            _fake_bets_today)
        monkeypatch.setattr(autopilot_routes, "get_day_schedule",
                            _fake_get_day_schedule)
        monkeypatch.setattr(autopilot_routes, "rank_candidates",
                            _fake_rank_candidates)
        monkeypatch.setattr(autopilot_routes, "_load_autobet_config",
                            _fake_load_autobet_config)
        # Placement boundary — belt-and-braces: the module import is
        # late (`from routes.auto_bet_routes import _place_worker`),
        # so patch the symbol in `routes.auto_bet_routes` too.
        from routes import auto_bet_routes as _ab
        monkeypatch.setattr(_ab, "_place_worker", _fake_place_worker)

        envelope = await run_tick(db, user_id="test-user", trigger="unit")

        # ─── blacklist reporting is separate ───
        assert envelope["pre_blacklist_count"] == 3
        assert envelope["after_blacklist_count"] == 2
        assert envelope["blacklist_removed_count"] == 1, (
            f"expected 1 blacklist removal, got "
            f"{envelope['blacklist_removed_count']}"
        )

        # ─── whitelist reporting is derived from
        # ranked_after_blacklist → kept ───
        assert envelope["betway_filter_before"] == 2, (
            "whitelist before-count must be len(ranked_after_blacklist), "
            f"got {envelope['betway_filter_before']}"
        )
        assert envelope["betway_filter_after"] == 1, (
            f"whitelist after-count must be len(kept); got "
            f"{envelope['betway_filter_after']}"
        )

        removed_count = envelope["betway_filter_removed_count"]
        dropped_items = envelope["betway_filter_removed_items"]
        bucket = envelope["betway_filter_removed"]
        bucket_sum = sum(bucket.values())

        # ─── THE KEY INVARIANT ───
        assert removed_count == len(dropped_items), (
            f"betway_filter_removed_count ({removed_count}) must equal "
            f"len(dropped_items) ({len(dropped_items)})"
        )
        assert removed_count == bucket_sum, (
            f"betway_filter_removed_count ({removed_count}) must equal "
            f"sum(dropped_by_reason.values()) ({bucket_sum})"
        )
        assert removed_count == 1, (
            f"scenario has exactly 1 whitelist removal; got {removed_count}"
        )

        # ─── blacklist drop MUST NOT be in the whitelist bucket ───
        app_leagues = {d["app_league"].lower() for d in dropped_items}
        assert "second division" not in app_leagues, (
            "blacklist drop leaked into betway_filter_removed_items"
        )
        assert "fake league" in app_leagues

        # ─── the one kept candidate is the whitelisted one ───
        assert envelope["candidate"]["match_id"] == "m1"

        # ─── placement boundary was NEVER called ───
        assert place_worker_calls == [], (
            f"placement worker must not run when autobet master-kill "
            f"is OFF; was called with {place_worker_calls}"
        )
        # The autobet kill switch halt is the explicit skip reason.
        assert envelope["skip_reason"] == "auto-bet master kill switch OFF"
        assert envelope["placed_bet_id"] is None

        # Sanity: no real tickets persisted to the DB.
        assert await db.auto_bet_tickets.count_documents({}) == 0

    _run(_scenario())


@_skip_no_mock
def test_tick_reporting_invariant_holds_with_only_whitelist_drops(monkeypatch):
    """When ONLY whitelist drops happen (no blacklist), the three
    whitelist counters still satisfy the invariant AND
    ``blacklist_removed_count`` is zero."""

    async def _scenario():
        from routes import autopilot_routes
        from routes.autopilot_routes import run_tick
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client["test_tick_elig_wl_only"]
        # Seed whitelist (so m1 survives) but NO blacklist row.
        import betway_supported_leagues as bsl
        bsl._cache.clear()
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        await db.betway_supported_leagues.insert_many([
            {"betway_name": "Premier League", "country": "England",
             "app_aliases": ["Premier League"], "is_international": False},
        ])
        await db.betway_league_last_seen.insert_many([
            {"country_normalized": "england", "normalized": "premier league",
             "country": "England", "league": "Premier League",
             "last_seen_at": now, "first_seen_at": now},
        ])

        cfg = AutopilotConfig(enabled=True, only_betway_eligible_leagues=True)

        async def _fake_load_config(_db, _user_id):
            return cfg

        async def _fake_bets_today(_db, _user_id):
            return []

        class _FakeSchedule:
            def model_dump(self):
                return {}

        async def _fake_get_day_schedule(_db, _today, engine="standard"):
            return _FakeSchedule()

        ranked = [
            _mk("m1", "Premier League", "England"),  # kept
            _mk("m2", "Fake League", "Nowhere"),     # wl drop
            _mk("m3", "Imaginary Cup", "Narnia"),    # wl drop
        ]

        def _fake_rank_candidates(payload, config, live_fixture_ids=None):
            return list(ranked)

        class _FakeAutobetCfg:
            enabled = False
            dry_run_first_n = 0

        async def _fake_load_autobet_config(_db, _user_id):
            return _FakeAutobetCfg()

        async def _fake_place_worker(*_a, **_kw):
            raise AssertionError("placement worker must not be invoked")

        monkeypatch.setattr(autopilot_routes, "_load_config",
                            _fake_load_config)
        monkeypatch.setattr(autopilot_routes, "_bets_today",
                            _fake_bets_today)
        monkeypatch.setattr(autopilot_routes, "get_day_schedule",
                            _fake_get_day_schedule)
        monkeypatch.setattr(autopilot_routes, "rank_candidates",
                            _fake_rank_candidates)
        monkeypatch.setattr(autopilot_routes, "_load_autobet_config",
                            _fake_load_autobet_config)
        from routes import auto_bet_routes as _ab
        monkeypatch.setattr(_ab, "_place_worker", _fake_place_worker)

        envelope = await run_tick(db, user_id="u2", trigger="unit")

        assert envelope["pre_blacklist_count"] == 3
        assert envelope["after_blacklist_count"] == 3
        assert envelope["blacklist_removed_count"] == 0

        assert envelope["betway_filter_before"] == 3
        assert envelope["betway_filter_after"] == 1
        removed_count = envelope["betway_filter_removed_count"]
        assert removed_count == 2
        assert removed_count == len(envelope["betway_filter_removed_items"])
        assert removed_count == sum(
            envelope["betway_filter_removed"].values()
        )

    _run(_scenario())


@_skip_no_mock
def test_tick_reporting_invariant_holds_with_only_blacklist_drops(monkeypatch):
    """When ONLY blacklist drops happen (no whitelist drops),
    ``blacklist_removed_count`` is reported and the Betway-filter
    counters match (whitelist ran but removed nothing)."""

    async def _scenario():
        from routes import autopilot_routes
        from routes.autopilot_routes import run_tick
        from autopilot_engine import AutopilotConfig

        client = AsyncMongoMockClient()
        db = client["test_tick_elig_bl_only"]
        import betway_supported_leagues as bsl
        bsl._cache.clear()
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc).isoformat()
        await db.betway_supported_leagues.insert_many([
            {"betway_name": "Premier League", "country": "England",
             "app_aliases": ["Premier League"], "is_international": False},
        ])
        await db.betway_league_last_seen.insert_many([
            {"country_normalized": "england", "normalized": "premier league",
             "country": "England", "league": "Premier League",
             "last_seen_at": now, "first_seen_at": now},
        ])
        future = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        await db.betway_league_blacklist.insert_one({
            "league_name": "banned league",
            "blacklisted_until": future,
        })

        cfg = AutopilotConfig(enabled=True, only_betway_eligible_leagues=True)

        async def _fake_load_config(_db, _user_id):
            return cfg

        async def _fake_bets_today(_db, _user_id):
            return []

        class _FakeSchedule:
            def model_dump(self):
                return {}

        async def _fake_get_day_schedule(_db, _today, engine="standard"):
            return _FakeSchedule()

        ranked = [
            _mk("m1", "Premier League", "England"),  # kept
            _mk("m2", "Banned League", "Narnia"),    # bl drop
        ]

        def _fake_rank_candidates(payload, config, live_fixture_ids=None):
            return list(ranked)

        class _FakeAutobetCfg:
            enabled = False
            dry_run_first_n = 0

        async def _fake_load_autobet_config(_db, _user_id):
            return _FakeAutobetCfg()

        async def _fake_place_worker(*_a, **_kw):
            raise AssertionError("placement worker must not run")

        monkeypatch.setattr(autopilot_routes, "_load_config",
                            _fake_load_config)
        monkeypatch.setattr(autopilot_routes, "_bets_today",
                            _fake_bets_today)
        monkeypatch.setattr(autopilot_routes, "get_day_schedule",
                            _fake_get_day_schedule)
        monkeypatch.setattr(autopilot_routes, "rank_candidates",
                            _fake_rank_candidates)
        monkeypatch.setattr(autopilot_routes, "_load_autobet_config",
                            _fake_load_autobet_config)
        from routes import auto_bet_routes as _ab
        monkeypatch.setattr(_ab, "_place_worker", _fake_place_worker)

        envelope = await run_tick(db, user_id="u3", trigger="unit")

        assert envelope["pre_blacklist_count"] == 2
        assert envelope["after_blacklist_count"] == 1
        assert envelope["blacklist_removed_count"] == 1

        # Whitelist ran but removed nothing.
        assert envelope["betway_filter_before"] == 1
        assert envelope["betway_filter_after"] == 1
        # 2026-02 — when the whitelist produced no drops the
        # removed_* keys are not set (branch keeps them absent).
        assert envelope.get("betway_filter_removed_count", 0) == 0

    _run(_scenario())
