"""
Iter 104 — Betway live-stream extractor (per user request, with explicit
acknowledgement of legal risk per ToS).

Logs into the user's Betway account via Playwright (using already-stored
encrypted credentials), navigates to the fixture's live event page, and
captures the HLS / DASH manifest URL by intercepting network traffic.

The captured URL ships back to the frontend together with the cookies
the manifest needs.  The frontend's video player attempts to play it;
DRM-protected segments will fail to decrypt and the player falls back
to aiscore — that's by design (we don't decrypt DRM, that would be a
CFAA violation).

User mandate (in writing): "I understand this likely violates Betway's
ToS and may expose my platform / users to legal risk. Proceed anyway."

Entry point:
    extract_betway_stream(db, user_id, fixture_id) -> {url, kind, cookies, source}

DB columns referenced:
    db.betway_accounts.{enc_username, enc_password, betway_url}
    db.betway_stream_cache.{fixture_id, user_id, url, kind, cookies, expires_at}
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from security_utils import decrypt_pair
from betway_automation import (
    SELECTORS,
    _launch,
    _safe_fill,
    _safe_click,
    _find_first,
)

logger = logging.getLogger(__name__)

CACHE_TTL_S = 6 * 60  # tokens in HLS URLs typically rotate every 5-10 min
DEFAULT_BETWAY_URL = "https://www.betway.co.za"

# Match `*.m3u8`, `*.mpd`, or known Betway video CDN paths.  We'll
# prefer `.m3u8` (HLS) since browsers can play it natively.
STREAM_URL_RE = re.compile(r"https?://[^\s\"'<>]+\.(?:m3u8|mpd)(?:\?[^\s\"'<>]*)?", re.IGNORECASE)


async def _login_to_betway(page, base_url: str, username: str, password: str) -> bool:
    """Lightweight login flow — opens the homepage's login form and submits."""
    try:
        await page.goto(base_url, wait_until="domcontentloaded", timeout=20000)
        await page.wait_for_timeout(1500)
        # The login form on betway.co.za is already rendered in the header
        u_ok = await _safe_fill(page, SELECTORS["username_input"], username, timeout=8000)
        p_ok = await _safe_fill(page, SELECTORS["password_input"], password, timeout=8000)
        if not (u_ok and p_ok):
            # Some regions need a "login" toggle click first
            await _safe_click(page, SELECTORS["login_btn"], timeout=4000)
            await page.wait_for_timeout(1000)
            u_ok = await _safe_fill(page, SELECTORS["username_input"], username, timeout=8000)
            p_ok = await _safe_fill(page, SELECTORS["password_input"], password, timeout=8000)
            if not (u_ok and p_ok):
                return False
        await _safe_click(page, SELECTORS["submit_login"], timeout=8000)
        # Cookie / "logged in" indicator — wait briefly
        await page.wait_for_timeout(4000)
        # Heuristic: look for a logout link or an account-balance element
        logged_in = await _find_first(
            page,
            ["text=Logout", "text=Log out", "[data-testid='balance']",
             "[data-testid='header-balance']"],
            timeout=4000,
        )
        return bool(logged_in)
    except Exception as e:
        logger.warning(f"Betway login flow failed: {e}")
        return False


async def _capture_stream_url_for_fixture(
    page, fixture_url: str, capture_window_s: int = 25
) -> Optional[Dict[str, Any]]:
    """Visit `fixture_url` (already authed) and intercept network for
    HLS/DASH manifest URLs."""
    captured: List[str] = []

    def _on_response(resp):
        try:
            url = resp.url or ""
            if STREAM_URL_RE.search(url):
                captured.append(url)
        except Exception:
            pass

    page.on("response", _on_response)
    try:
        try:
            await page.goto(fixture_url, wait_until="domcontentloaded", timeout=25000)
        except Exception as e:
            logger.warning(f"Betway fixture navigation failed: {e}")
            return None
        # Click any "Watch live" / play button if present
        try:
            await _safe_click(
                page,
                [
                    "[data-testid='video-stream-play-button']",
                    "button:has-text('Watch live')",
                    "button:has-text('Watch Live')",
                    "button[aria-label*='play' i]",
                    "video",
                ],
                timeout=4000,
            )
        except Exception:
            pass
        # Idle wait for the player to start fetching segments
        elapsed = 0
        while elapsed < capture_window_s and not captured:
            await page.wait_for_timeout(1000)
            elapsed += 1
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

    if not captured:
        return None
    # Prefer m3u8 first
    captured.sort(key=lambda u: (0 if ".m3u8" in u.lower() else 1, len(u)))
    chosen = captured[0]
    kind = "hls" if ".m3u8" in chosen.lower() else "dash"
    cookies = await page.context.cookies()
    return {"url": chosen, "kind": kind, "cookies": cookies, "source": "betway"}


async def extract_betway_stream(db, user_id: str, fixture_id: int) -> Optional[Dict[str, Any]]:
    """High-level entry — looks up creds, navigates, captures stream URL.

    Returns None on any failure (caller falls back to aiscore)."""
    # ── 1. Cache lookup
    now = datetime.now(timezone.utc)
    cached = await db.betway_stream_cache.find_one(
        {"fixture_id": int(fixture_id), "user_id": user_id},
        {"_id": 0},
    )
    if cached and cached.get("expires_at"):
        try:
            exp = datetime.fromisoformat(cached["expires_at"])
            if exp > now:
                return {**cached, "cached": True}
        except Exception:
            pass

    # ── 2. Load + decrypt user's Betway account
    acct = await db.betway_accounts.find_one({"user_id": user_id}, {"_id": 0})
    if not acct:
        return None
    try:
        username, password = decrypt_pair(acct["enc_username"], acct["enc_password"])
    except Exception as e:
        logger.warning(f"Betway creds decrypt failed for {user_id}: {e}")
        return None
    base_url = acct.get("betway_url") or DEFAULT_BETWAY_URL

    # ── 3. Look up fixture URL via existing betway_availability cache
    try:
        from betway_availability import get_match_href
    except Exception:
        get_match_href = None
    fixture_url = None
    if get_match_href:
        match_doc = await db.matches.find_one(
            {"fixture_id": int(fixture_id)},
            {"_id": 0, "home_team": 1, "away_team": 1, "league": 1},
        )
        if match_doc:
            home = (match_doc.get("home_team") or {}).get("name", "")
            away = (match_doc.get("away_team") or {}).get("name", "")
            league = (match_doc.get("league") or {}).get("name", "")
            country = (match_doc.get("league") or {}).get("country", "")
            try:
                fixture_url = get_match_href(home, away, league, country=country)
            except Exception:
                fixture_url = None
    if not fixture_url:
        fixture_url = base_url + "/sports"

    # ── 4. Spin up Playwright + login + capture
    browser_ctx = None
    try:
        browser, ctx = await _launch(headless=True, slowmo_ms=0)
        browser_ctx = browser
        page = await ctx.new_page()
        # Login (skip if Betway URL already has a session cookie cached;
        # for now we always login — token cache is on the result, not the
        # session, so each extraction is a clean session).
        ok = await _login_to_betway(page, base_url, username, password)
        if not ok:
            logger.info(f"Betway login could not be confirmed for user {user_id}")
            # Try to extract anyway — some regions don't gate the player on auth
        result = await _capture_stream_url_for_fixture(page, fixture_url, capture_window_s=25)
        if not result:
            return None
        # ── 5. Cache for CACHE_TTL_S
        result["fixture_id"] = int(fixture_id)
        result["user_id"] = user_id
        result["expires_at"] = (now + timedelta(seconds=CACHE_TTL_S)).isoformat()
        result["captured_at"] = now.isoformat()
        await db.betway_stream_cache.update_one(
            {"fixture_id": int(fixture_id), "user_id": user_id},
            {"$set": result},
            upsert=True,
        )
        return result
    except Exception as e:
        logger.warning(f"Betway stream extract failed: {e}")
        return None
    finally:
        if browser_ctx is not None:
            try:
                await browser_ctx.close()
            except Exception:
                pass
