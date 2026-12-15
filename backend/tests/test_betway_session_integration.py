"""
Iter 230 — Integration test: verify storageState wiring in betway_automation.

Validates the *code paths* of the storage_state hookup WITHOUT making
any real Betway network call:

  1. `_launch(storage_state=...)` is called with the hydrated state
     when a fresh saved state exists.
  2. After a successful login, `betway_session.save_state` is invoked
     on the post-login page.context.
  3. When `is_logged_in` probe returns True, the login flow is
     SKIPPED entirely (we never hit `_safe_fill` for username/password).
  4. When the probe returns False, the stale state is cleared and
     fresh login proceeds.

We monkeypatch every Playwright primitive and pass `selections=[]` so
the post-login selections loop is a no-op — keeping the test focused
on the session-persistence code paths only.
"""
from __future__ import annotations

import os
import pathlib
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Throwaway test key (same one the other backend tests use).
os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")
ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

mongomock_motor = pytest.importorskip("mongomock_motor")


@pytest.fixture
def isolated_state_dir(monkeypatch):
    """Sessions live in Mongo now: give betway_session a fresh mock DB
    for this test.  (Ticket 335223: the old fixture deleted the modules
    from sys.modules and re-imported them, which left other modules
    holding stale copies and leaked state into later tests.)"""
    import betway_session as bs  # noqa: WPS433
    import betway_automation as ba  # noqa: WPS433
    monkeypatch.setattr(bs, "_db", mongomock_motor.AsyncMongoMockClient().test_db)
    assert ba.betway_session is bs
    return bs, ba, None


# _run rejects an empty slip before it launches a browser, so every
# test sends one simple leg (the selection steps themselves are mocked).
ONE_LEG = {"match_id": "m1", "market_label": "1X2", "pick": "Home",
           "home_team": "A", "away_team": "B"}


def _make_fake_page(logged_in_state=True):
    page = MagicMock()
    page.url = "https://www.betway.com/g/en-ca"
    page.goto = AsyncMock()
    page.content = AsyncMock(return_value="<html><body></body></html>")
    page.screenshot = AsyncMock(return_value=b"\x89PNG_FAKE")
    page.add_init_script = AsyncMock()
    page.context = MagicMock()
    page.context.storage_state = AsyncMock(
        return_value={
            "cookies": [{"name": "auth", "value": "fresh", "domain": ".betway.com"}],
            "origins": [],
        }
    )

    # Answer by WHICH probe is asking (not by call order, which changed
    # as the login flow grew): the error-banner scan returns text or
    # None; every other probe gets one dict holding all the keys the
    # login-state / modal / Turnstile probes read.
    signed_in = {
        "login_visible": False, "signup_visible": False,
        "header_login_visible": False, "header_signup_visible": False,
        "modal_open": False, "balance": True, "logout": False,
        "my_account": False, "error_banner": False,
        "signup": False, "login": False, "banner": None,
        "submit_button_visible": True, "submit_button_disabled": False,
        "turnstile_present": False, "turnstile_token_length": 0,
    }
    signed_out = {**signed_in, "login_visible": True, "signup_visible": True,
                  "header_login_visible": True, "header_signup_visible": True,
                  "modal_open": True, "balance": False, "signup": True,
                  "login": True}

    async def fake_eval(script=None, *a, **kw):
        if "unexpected error" in str(script or ""):
            return None  # no error banner on the page
        return dict(signed_in if logged_in_state else signed_out)
    page.evaluate = fake_eval

    # Locator chain for password.press("Enter")
    fake_locator = MagicMock()
    fake_first = MagicMock()
    fake_first.press = AsyncMock()
    fake_first.click = AsyncMock()
    fake_locator.first = fake_first
    page.locator = MagicMock(return_value=fake_locator)
    return page


def _make_fake_browser():
    b = MagicMock()
    b.close = AsyncMock()
    return b


def _make_fake_pw():
    pw = MagicMock()
    pw.stop = AsyncMock()
    return pw


def _patch_playwright_primitives(ba, fake_page, launch_kwargs_sink, fill_mock):
    """Apply all monkeypatches needed to drive _run() in-process."""
    async def fake_launch(headless, slowmo_ms, storage_state=None, **_kw):
        launch_kwargs_sink.append({"storage_state": storage_state})
        return _make_fake_pw(), _make_fake_browser(), fake_page

    # _find_first is called for multiple selector groups during login.
    # Return a truthy selector for username/password inputs (so the
    # bot believes the login form is already visible), and None for
    # the captcha probe + MFA probe (so the bot continues past them).
    async def selective_find_first(page, selectors, timeout=4000):
        # Heuristic: any list containing a 'wager', 'username', 'password',
        # or 'login-button' selector returns the first selector; anything
        # captcha / mfa-shaped returns None.
        joined = " ".join(selectors).lower() if selectors else ""
        if "captcha" in joined or "mfa" in joined or "two-factor" in joined or "2fa" in joined:
            return None
        if not selectors:
            return None
        return selectors[0]

    return [
        patch.object(ba, "_launch", fake_launch),
        patch.object(ba, "_safe_click", AsyncMock(return_value=True)),
        patch.object(ba, "_safe_fill", fill_mock),
        patch.object(ba, "_find_first", selective_find_first),
        patch.object(ba, "_find_first_attached", AsyncMock(return_value=None)),
        patch.object(ba, "_scrub_overlays", AsyncMock()),
        patch.object(ba, "_dismiss_promo_dialogs", AsyncMock()),
        patch.object(ba, "_screenshot_b64", AsyncMock(return_value="")),
        patch.object(ba, "_dom_probe", AsyncMock(return_value={})),
        # Slip clearing is out of scope here; on a fake page it would
        # loop 30 x 1 s "removing" a pick that never goes away.
        patch.object(ba, "_clear_betslip", AsyncMock(return_value=0)),
        # The Turnstile gate has its own tests (test_betway_turnstile_and_
        # session.py); here it is simply open so the login can submit.
        patch.object(ba, "_wait_for_turnstile_and_button", AsyncMock(return_value={
            "submit_button_visible": True, "submit_button_disabled": False,
            "turnstile_present": False, "turnstile_token_length": 0,
        })),
    ]


# --- Path 1: cached state + logged-in probe = True → skip login -------------


@pytest.mark.asyncio
async def test_session_reused_skips_login(isolated_state_dir):
    bs, ba, _ = isolated_state_dir

    # Pre-seed saved state for "testuser"
    seed_ctx = MagicMock()
    seed_ctx.storage_state = AsyncMock(
        return_value={"cookies": [{"name": "auth", "value": "OLD"}], "origins": []}
    )
    await bs.save_state(seed_ctx, "testuser")
    assert await bs.is_state_fresh("testuser")

    fake_page = _make_fake_page(logged_in_state=True)
    launch_calls: list = []
    fill_mock = AsyncMock(return_value=True)

    async def fake_is_logged_in(page):
        return True  # Saved cookies still valid

    patches = _patch_playwright_primitives(ba, fake_page, launch_calls, fill_mock)
    patches.append(patch.object(ba.betway_session, "is_logged_in", fake_is_logged_in))

    for p in patches:
        p.start()
    try:
        result = await ba._run(
            username="testuser",
            password="anything",
            stake=5.0,
            selections=[ONE_LEG],
        )
    finally:
        for p in reversed(patches):
            p.stop()

    # _launch was called with the previously-saved storage_state hydrated.
    assert len(launch_calls) == 1
    assert launch_calls[0]["storage_state"] is not None
    assert launch_calls[0]["storage_state"]["cookies"][0]["value"] == "OLD"

    # CRITICAL: session reused → _safe_fill never called (login skipped).
    fill_mock.assert_not_called()

    # _run reached the post-login phase
    assert result["stage"] in ("add_selections", "no_selections", "selections_failed", "place_bet")


# --- Path 2: no cached state → fresh login → save state ---------------------


@pytest.mark.asyncio
async def test_fresh_login_persists_state(isolated_state_dir):
    bs, ba, _ = isolated_state_dir
    assert not await bs.is_state_fresh("newuser")

    fake_page = _make_fake_page(logged_in_state=True)
    launch_calls: list = []
    fill_mock = AsyncMock(return_value=True)

    patches = _patch_playwright_primitives(ba, fake_page, launch_calls, fill_mock)
    for p in patches:
        p.start()
    try:
        await ba._run(
            username="newuser",
            password="freshpass",
            stake=5.0,
            selections=[ONE_LEG],
        )
    finally:
        for p in reversed(patches):
            p.stop()

    # No storage_state was hydrated (first-ever run)
    assert launch_calls[0]["storage_state"] is None

    # Fresh login filled credentials
    assert fill_mock.await_count >= 2

    # And state was saved post-login
    assert await bs.is_state_fresh("newuser"), "expected newuser state to be saved"
    loaded = await bs.load_state("newuser")
    assert loaded["cookies"][0]["value"] == "fresh"


# --- Path 3: cached state but probe says NOT logged in → clear + fresh ------


@pytest.mark.asyncio
async def test_stale_session_cleared_and_fresh_login(isolated_state_dir):
    bs, ba, _ = isolated_state_dir

    # Pre-seed stale state
    seed_ctx = MagicMock()
    seed_ctx.storage_state = AsyncMock(
        return_value={"cookies": [{"name": "stale", "value": "OLD"}], "origins": []}
    )
    await bs.save_state(seed_ctx, "staleuser")
    assert await bs.load_state("staleuser") is not None

    fake_page = _make_fake_page(logged_in_state=True)
    launch_calls: list = []
    fill_mock = AsyncMock(return_value=True)

    async def fake_is_logged_in(page):
        return False  # Saved cookies rejected by Betway

    patches = _patch_playwright_primitives(ba, fake_page, launch_calls, fill_mock)
    patches.append(patch.object(ba.betway_session, "is_logged_in", fake_is_logged_in))

    for p in patches:
        p.start()
    try:
        await ba._run(
            username="staleuser",
            password="freshpass",
            stake=5.0,
            selections=[ONE_LEG],
        )
    finally:
        for p in reversed(patches):
            p.stop()

    # storage_state was passed in initially…
    assert launch_calls[0]["storage_state"] is not None
    # …but fresh login still ran (probe returned False)
    assert fill_mock.await_count >= 2

    # New state overwrote the stale one (cookie value changed from OLD → fresh)
    new_state = await bs.load_state("staleuser")
    assert new_state["cookies"][0]["value"] == "fresh"
    assert new_state["cookies"][0]["name"] == "auth"
