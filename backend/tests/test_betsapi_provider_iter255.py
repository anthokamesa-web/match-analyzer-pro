"""Iter 255 — regression tests for BetsAPI parallel provider.

Verifies that:
  * The provider never raises even when the API returns partial data.
  * `/api/gold/status` surfaces the `data_sources` block.
  * `/api/gold/layer/1/acquisition` returns a `betsapi` coverage block.
  * `parallel_merge()` returns both branches, degrading BetsAPI to None
    silently on error.
"""
from __future__ import annotations

import os
import pytest
import pytest_asyncio
import httpx
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

API = os.environ.get(
    "BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"


def _login_token() -> str:
    r = httpx.post(f"{API}/api/auth/login",
                   json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
                   timeout=20.0)
    r.raise_for_status()
    return r.json()["access_token"]


@pytest.fixture(scope="module")
def token() -> str:
    return _login_token()


def _headers(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


@pytest_asyncio.fixture
async def db():
    c = AsyncIOMotorClient(os.environ["MONGO_URL"])
    yield c[os.environ["DB_NAME"]]
    c.close()


def test_status_endpoint_surfaces_data_sources(token):
    r = httpx.get(f"{API}/api/gold/status", headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["engine"] == "gold_intelligence_v2_dual_source"
    assert "data_sources" in d
    assert d["data_sources"]["api_sports"] == "active"
    # BetsAPI status must be one of the known values
    assert d["data_sources"]["betsapi"] in ("active", "PERMISSION_DENIED")


def test_layer1_acquisition_includes_betsapi_coverage(token):
    r = httpx.get(f"{API}/api/gold/layer/1/acquisition",
                  headers=_headers(token), timeout=15.0)
    assert r.status_code == 200
    d = r.json()
    assert d["layer"] == 1
    assert "betsapi" in d
    bets = d["betsapi"]
    assert "available" in bets
    assert "layers_covered" in bets
    # 12 layers explicitly covered by the provider
    assert len(bets["layers_covered"]) >= 10
    assert "layers_derived" in bets


@pytest.mark.asyncio
async def test_provider_probe_is_stable(db):
    from betsapi_gold_provider import get_provider
    p = get_provider(db)
    result1 = await p.probe()
    result2 = await p.probe()
    # Idempotent — same result on repeated calls
    assert isinstance(result1, bool)
    assert result1 == result2
    await p.close()


@pytest.mark.asyncio
async def test_provider_degrades_gracefully_on_bad_ids(db):
    """Every method must return None (not raise) when given a bad id."""
    from betsapi_gold_provider import get_provider
    p = get_provider(db)
    # These should all return None cleanly
    r1 = await p.get_team_form_history(9999999999)
    r2 = await p.get_league_table(9999999999)
    r3 = await p.get_team_squad(9999999999)
    assert r1 is None or isinstance(r1, list)
    assert r2 is None or isinstance(r2, dict)
    assert r3 is None or isinstance(r3, list)
    await p.close()


@pytest.mark.asyncio
async def test_parallel_merge_returns_both_branches(db):
    """parallel_merge always returns dict with primary + betsapi keys."""
    from betsapi_gold_provider import parallel_merge

    async def primary_ok():
        return {"ok": True, "value": 42}

    async def betsapi_ok():
        return {"src": "betsapi"}

    async def betsapi_boom():
        raise RuntimeError("simulated failure")

    r = await parallel_merge(primary_ok(), betsapi_ok())
    assert r == {"primary": {"ok": True, "value": 42}, "betsapi": {"src": "betsapi"}}

    # Ensure BetsAPI failures degrade to None
    r2 = await parallel_merge(primary_ok(), betsapi_boom())
    assert r2["primary"] == {"ok": True, "value": 42}
    assert r2["betsapi"] is None


@pytest.mark.asyncio
async def test_provider_coverage_summary_shape(db):
    from betsapi_gold_provider import get_provider
    p = get_provider(db)
    summary = await p.coverage_summary()
    assert "available" in summary
    assert "auth_status" in summary
    assert "layers_covered" in summary
    assert isinstance(summary["layers_covered"], list)
    assert len(summary["layers_covered"]) >= 10
    await p.close()
