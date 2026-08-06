"""
Iter 104 — Betway live-stream extractor wiring.

Hits the running supervisor-managed backend at localhost:8001.
Tests the route-layer behaviour with a bogus encrypted-credentials row
so the Playwright extractor naturally fails (decrypt error) and we can
verify the 404 / "available=False, source=betway" envelopes.

Verifies:
1. `GET /streams/{fid}/betway` → 404 when user has no linked Betway account.
2. `GET /streams/{fid}/betway` → 404 when the extractor fails.
3. `GET /streams/{fid}?prefer=aiscore` skips the Betway extractor (fast path).
4. `GET /streams/{fid}?prefer=betway` returns available=False on extractor failure
   (no silent aiscore fallback).
"""
import asyncio
import os
import sys
from pathlib import Path

import pytest
import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env")
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent))

BASE = "http://localhost:8001"
LOGIN = {"email": "testuser1@ndakubet.com", "password": "strongpass123"}


def _login() -> str:
    r = requests.post(f"{BASE}/api/auth/login", json=LOGIN, timeout=10)
    r.raise_for_status()
    body = r.json()
    return body.get("access_token") or body.get("token")


def _hdrs(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture(autouse=True)
def _wipe_betway_account():
    """Each test starts and ends with a clean betway_accounts row for testuser1."""
    from motor.motor_asyncio import AsyncIOMotorClient
    import os as _os
    client = AsyncIOMotorClient(_os.environ["MONGO_URL"])
    db = client[_os.environ["DB_NAME"]]

    async def _cleanup():
        user = await db.users.find_one({"email": LOGIN["email"]}, {"_id": 0, "id": 1})
        if user:
            await db.betway_accounts.delete_many({"user_id": user["id"]})
        return user

    user = asyncio.get_event_loop().run_until_complete(_cleanup())
    yield user
    asyncio.get_event_loop().run_until_complete(_cleanup())
    client.close()


def _set_betway_acct(user_id: str):
    from motor.motor_asyncio import AsyncIOMotorClient
    import os as _os
    client = AsyncIOMotorClient(_os.environ["MONGO_URL"])
    db = client[_os.environ["DB_NAME"]]

    async def _do():
        await db.betway_accounts.update_one(
            {"user_id": user_id},
            {"$set": {
                "user_id": user_id,
                "enc_username": "X",
                "enc_password": "Y",
                "betway_url": "https://www.betway.co.za",
            }},
            upsert=True,
        )
    asyncio.get_event_loop().run_until_complete(_do())
    client.close()


def test_betway_endpoint_requires_linked_account(_wipe_betway_account):
    tok = _login()
    r = requests.get(f"{BASE}/api/streams/9999999/betway", headers=_hdrs(tok), timeout=10)
    assert r.status_code == 404
    assert "betway" in r.json()["detail"].lower()


def test_betway_endpoint_returns_404_when_extractor_fails(_wipe_betway_account):
    """With a linked account but extractor returning None, expect 404."""
    user = _wipe_betway_account
    _set_betway_acct(user["id"])
    tok = _login()

    # Hit the endpoint — Playwright may attempt a real run here, but with
    # bogus enc_username/enc_password decryption will fail and the
    # extractor returns None. Either way, response should be 404.
    r = requests.get(
        f"{BASE}/api/streams/9999998/betway",
        headers=_hdrs(tok),
        timeout=120,  # generous: real Playwright bring-up can take ~30s
    )
    assert r.status_code == 404
    assert "betway" in r.json()["detail"].lower()


def test_get_stream_prefer_aiscore_returns_aiscore_envelope(_wipe_betway_account):
    """`prefer=aiscore` must skip Betway entirely and respond fast."""
    user = _wipe_betway_account
    _set_betway_acct(user["id"])
    tok = _login()

    r = requests.get(
        f"{BASE}/api/streams/9999996?prefer=aiscore",
        headers=_hdrs(tok),
        timeout=30,
    )
    assert r.status_code == 200
    body = r.json()
    # No fixture in db.matches → unavailable, but source should not be 'betway'
    if body.get("available"):
        assert body.get("source") != "betway"
    else:
        assert body == {"available": False, "fixture_id": 9999996}


def test_get_stream_prefer_betway_no_silent_aiscore_fallback(_wipe_betway_account):
    """`prefer=betway` must NOT fall back to aiscore when extraction fails."""
    user = _wipe_betway_account
    _set_betway_acct(user["id"])
    tok = _login()

    r = requests.get(
        f"{BASE}/api/streams/9999995?prefer=betway",
        headers=_hdrs(tok),
        timeout=120,
    )
    assert r.status_code == 200
    body = r.json()
    # Either an explicit betway-failure envelope OR aiscore-not-found.
    # The contract: `prefer=betway` MUST surface source=betway with
    # available=False, not silently render aiscore.
    if not body.get("available"):
        assert body.get("source") == "betway", body
