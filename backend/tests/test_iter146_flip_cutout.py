"""Tests for iter-146: Admin flip-cutout endpoint + prompt hardening.

Covers:
- 401 / 403 / 200 auth contract on POST /api/admin/shock-games/flip-cutout/{player_id}
- 404 when no cutout exists
- File mutation invariant (md5 changes after flip, restored after 2 flips)
- Cache-Control header preserved on cutout GET
- Static-code grep on player_cutout_generator._prompt_for
- Regression: regenerate-cutout still admin-gated, /shock-games/today,
  /halftime-betslip/today, /history/day still respond.
"""
import hashlib
import os
import re
from pathlib import Path

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"
PLAYER_ID = 281662  # J. Trenskow — known to have a cutout from smoke test
MISSING_PLAYER_ID = 99999999


def _login(email, password):
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": email, "password": password},
        timeout=15,
    )
    assert r.status_code == 200, f"login {email} failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("access_token") or r.json().get("token")
    assert tok, f"no token in login response: {r.json()}"
    return tok


@pytest.fixture(scope="module")
def admin_token():
    return _login(ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="module")
def user_token():
    return _login(USER_EMAIL, USER_PASS)


# --- AUTH CONTRACT ---------------------------------------------------------

def test_flip_no_auth_returns_401():
    r = requests.post(f"{BASE_URL}/api/admin/shock-games/flip-cutout/{PLAYER_ID}", timeout=15)
    assert r.status_code in (401, 403), f"expected 401/403 got {r.status_code}: {r.text[:200]}"
    # Most FastAPI HTTPBearer setups return 403 on missing creds; either is acceptable per security playbook.


def test_flip_non_admin_returns_403(user_token):
    r = requests.post(
        f"{BASE_URL}/api/admin/shock-games/flip-cutout/{PLAYER_ID}",
        headers={"Authorization": f"Bearer {user_token}"},
        timeout=15,
    )
    assert r.status_code == 403, f"expected 403 got {r.status_code}: {r.text[:200]}"


def test_flip_missing_cutout_returns_404(admin_token):
    r = requests.post(
        f"{BASE_URL}/api/admin/shock-games/flip-cutout/{MISSING_PLAYER_ID}",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=15,
    )
    assert r.status_code == 404, f"expected 404 got {r.status_code}: {r.text[:200]}"
    detail = (r.json().get("detail") or "").lower()
    assert "cutout" in detail and ("not generated" in detail or "not" in detail), f"unexpected detail: {detail}"


# --- FILE MUTATION INVARIANT ----------------------------------------------

def _fetch_cutout_bytes_and_headers():
    r = requests.get(f"{BASE_URL}/api/shock-games/player-cutout/{PLAYER_ID}.png", timeout=20)
    assert r.status_code == 200, f"cutout GET failed: {r.status_code}"
    assert r.headers.get("content-type", "").startswith("image/png")
    return r.content, r.headers


def _fetch_cutout_origin_headers():
    """Hit the uvicorn origin directly to bypass Cloudflare edge cache rewrites."""
    r = requests.get(f"http://localhost:8001/api/shock-games/player-cutout/{PLAYER_ID}.png", timeout=20)
    assert r.status_code == 200
    return r.headers


def test_flip_mutates_then_restores_file(admin_token):
    # baseline
    orig_bytes, orig_headers = _fetch_cutout_bytes_and_headers()
    orig_md5 = hashlib.md5(orig_bytes).hexdigest()
    orig_size = len(orig_bytes)

    # cache-control must be present on origin (Cloudflare edge rewrites it
    # to 'no-store' at preview.emergentagent.com — that's an edge artifact,
    # not a backend bug, so we assert against the uvicorn origin).
    origin_cc = _fetch_cutout_origin_headers().get("cache-control", "")
    assert "max-age" in origin_cc.lower(), f"missing max-age on origin Cache-Control: {origin_cc!r}"

    # first flip
    r1 = requests.post(
        f"{BASE_URL}/api/admin/shock-games/flip-cutout/{PLAYER_ID}",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=30,
    )
    assert r1.status_code == 200, f"flip#1 failed {r1.status_code}: {r1.text[:200]}"
    body1 = r1.json()
    assert body1.get("ok") is True
    assert body1.get("player_id") == PLAYER_ID
    assert isinstance(body1.get("size"), int) and body1["size"] > 0

    after1_bytes, after1_headers = _fetch_cutout_bytes_and_headers()
    after1_md5 = hashlib.md5(after1_bytes).hexdigest()
    # again assert against origin
    assert "max-age" in _fetch_cutout_origin_headers().get("cache-control", "").lower()
    assert after1_md5 != orig_md5, "bytes did not change after flip"

    # second flip restores
    r2 = requests.post(
        f"{BASE_URL}/api/admin/shock-games/flip-cutout/{PLAYER_ID}",
        headers={"Authorization": f"Bearer {admin_token}"},
        timeout=30,
    )
    assert r2.status_code == 200, f"flip#2 failed {r2.status_code}: {r2.text[:200]}"

    after2_bytes, _ = _fetch_cutout_bytes_and_headers()
    after2_md5 = hashlib.md5(after2_bytes).hexdigest()
    assert after2_md5 == orig_md5, (
        f"two flips did not restore file: orig={orig_md5} after2={after2_md5} "
        f"orig_size={orig_size} after2_size={len(after2_bytes)}"
    )


# --- PROMPT HARDENING (static code assertion) -----------------------------

def test_prompt_hardening_contains_anti_mirror_phrases():
    p = Path("/app/backend/player_cutout_generator.py")
    assert p.exists(), "player_cutout_generator.py missing"
    src = p.read_text()
    # locate _prompt_for body
    m = re.search(r"def _prompt_for\([^)]*\)[^:]*:(.+?)(?:\ndef |\Z)", src, re.S)
    assert m, "_prompt_for function not found"
    body = m.group(1).lower()
    assert "do not horizontally flip or mirror" in body or "do not flip or mirror" in body, (
        "missing anti-mirror instruction"
    )
    assert "left-to-right" in body or "left to right" in body, "missing LEFT-TO-RIGHT instruction"


# --- REGRESSION ------------------------------------------------------------

def test_regenerate_cutout_admin_only(user_token):
    r = requests.post(
        f"{BASE_URL}/api/admin/shock-games/regenerate-cutout/{PLAYER_ID}",
        headers={"Authorization": f"Bearer {user_token}"},
        timeout=15,
    )
    assert r.status_code == 403, f"expected 403 got {r.status_code}: {r.text[:200]}"


def test_shock_games_today_carousel():
    r = requests.get(f"{BASE_URL}/api/shock-games/today", timeout=20)
    assert r.status_code == 200, f"{r.status_code}: {r.text[:200]}"
    data = r.json()
    # accept either {games:[...]} or list
    games = data.get("games") if isinstance(data, dict) else data
    assert isinstance(games, list) and len(games) >= 1, f"no games returned: {str(data)[:300]}"
    sample = games[0]
    # at least one player entry should carry cutout_url
    players = sample.get("players") or sample.get("player_cards") or []
    if players:
        assert any("cutout_url" in p for p in players), f"no cutout_url in players: {players[:1]}"


def test_halftime_betslip_today_responds():
    r = requests.get(f"{BASE_URL}/api/halftime-betslip/today", timeout=20)
    assert r.status_code == 200, f"{r.status_code}: {r.text[:200]}"


def test_history_day_2026_05_20_responds():
    r = requests.get(f"{BASE_URL}/api/history/day?date=2026-05-20", timeout=60)
    assert r.status_code == 200, f"{r.status_code}: {r.text[:200]}"
    data = r.json()
    # iter-145ad fixed-value check: 277 fixtures
    fixtures = data.get("fixtures") or data.get("total_fixtures") or data.get("count")
    if isinstance(fixtures, int):
        assert fixtures == 277, f"expected 277 fixtures, got {fixtures}"
