"""Iter 209d — market_settings module unit tests."""
from __future__ import annotations

import asyncio
import os
import sys
import pathlib
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

from market_settings import (  # noqa: E402
    get_disabled_markets,
    set_market_enabled,
    list_settings,
    invalidate_cache,
)


def _db_factory():
    cli = AsyncIOMotorClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))
    name = f"test_iter209d_{uuid.uuid4().hex[:8]}"
    return cli, cli[name], name


def test_disable_then_listed():
    async def _go():
        cli, db, name = _db_factory()
        try:
            invalidate_cache()
            await set_market_enabled(
                db, "BTTS", "classic", enabled=False,
                reason="60% miss rate", admin_email="a@x.io",
            )
            disabled = await get_disabled_markets(db, "classic")
            assert "BTTS" in disabled

            settings = await list_settings(db)
            assert len(settings) == 1
            assert settings[0]["enabled"] is False
            assert settings[0]["disabled_reason"] == "60% miss rate"
            assert settings[0]["disabled_by"] == "a@x.io"
        finally:
            await cli.drop_database(name); cli.close()
    asyncio.run(_go())


def test_engines_isolated():
    """Disabling on Quantum must not affect Classic."""
    async def _go():
        cli, db, name = _db_factory()
        try:
            invalidate_cache()
            await set_market_enabled(db, "Cards", "quantum", enabled=False)
            q = await get_disabled_markets(db, "quantum")
            c = await get_disabled_markets(db, "classic")
            assert "Cards" in q
            assert "Cards" not in c
        finally:
            await cli.drop_database(name); cli.close()
    asyncio.run(_go())


def test_reenable_clears_metadata():
    async def _go():
        cli, db, name = _db_factory()
        try:
            invalidate_cache()
            await set_market_enabled(db, "Corners", "classic", enabled=False, reason="x")
            await set_market_enabled(db, "Corners", "classic", enabled=True)
            disabled = await get_disabled_markets(db, "classic")
            assert "Corners" not in disabled

            settings = await list_settings(db)
            assert settings[0]["enabled"] is True
            assert settings[0]["disabled_reason"] is None
            assert settings[0]["disabled_at"] is None
        finally:
            await cli.drop_database(name); cli.close()
    asyncio.run(_go())


def test_invalid_engine_raises():
    async def _go():
        cli, db, name = _db_factory()
        try:
            invalidate_cache()
            import pytest
            with pytest.raises(ValueError):
                await set_market_enabled(db, "BTTS", "xgboost", enabled=False)
            with pytest.raises(ValueError):
                await set_market_enabled(db, "", "classic", enabled=False)
        finally:
            await cli.drop_database(name); cli.close()
    asyncio.run(_go())


def test_cache_invalidates_on_write():
    """Cache must NOT hold stale data after a toggle."""
    async def _go():
        cli, db, name = _db_factory()
        try:
            invalidate_cache()
            # Cold read — empty
            assert await get_disabled_markets(db, "classic") == set()
            # Write
            await set_market_enabled(db, "DNB", "classic", enabled=False)
            # Immediate re-read sees the change (no stale cache)
            assert "DNB" in await get_disabled_markets(db, "classic")
            # Re-enable
            await set_market_enabled(db, "DNB", "classic", enabled=True)
            assert "DNB" not in await get_disabled_markets(db, "classic")
        finally:
            await cli.drop_database(name); cli.close()
    asyncio.run(_go())
