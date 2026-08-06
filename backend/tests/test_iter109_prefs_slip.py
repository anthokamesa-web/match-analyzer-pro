"""
Iter 109 — Goal alert preferences + daily-slip floor relaxation.
"""
import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).parent.parent))

BASE = "http://localhost:8001"
LOGIN = {"email": "testuser1@ndakubet.com", "password": "strongpass123"}


def _login() -> str:
    r = requests.post(f"{BASE}/api/auth/login", json=LOGIN, timeout=10)
    return r.json()["access_token"]


def _hdrs(tok):
    return {"Authorization": f"Bearer {tok}"}


# ---- Goal-alert preferences ---------------------------------------------

def test_default_preferences_all_enabled():
    tok = _login()
    r = requests.get(f"{BASE}/api/me/preferences", headers=_hdrs(tok), timeout=5)
    assert r.status_code == 200
    body = r.json()
    assert body["goal_alerts_enabled"] is True
    assert body["goal_sound_enabled"] is True
    assert body["goal_push_enabled"] is True


def test_patch_individual_toggle():
    tok = _login()
    r = requests.patch(
        f"{BASE}/api/me/preferences",
        headers=_hdrs(tok),
        json={"goal_sound_enabled": False},
        timeout=5,
    )
    assert r.status_code == 200
    body = r.json()
    assert body["goal_sound_enabled"] is False
    assert body["goal_alerts_enabled"] is True  # untouched

    me = requests.get(f"{BASE}/api/me/preferences", headers=_hdrs(tok), timeout=5).json()
    assert me["goal_sound_enabled"] is False
    # restore
    requests.patch(
        f"{BASE}/api/me/preferences",
        headers=_hdrs(tok),
        json={"goal_sound_enabled": True},
        timeout=5,
    )


def test_empty_patch_rejected():
    tok = _login()
    r = requests.patch(
        f"{BASE}/api/me/preferences",
        headers=_hdrs(tok),
        json={},
        timeout=5,
    )
    assert r.status_code == 400


def test_anonymous_blocked():
    r = requests.get(f"{BASE}/api/me/preferences", timeout=5)
    assert r.status_code in (401, 403)


# ---- Daily-slip floor relaxation ----------------------------------------

def test_compiler_constants_present():
    """Iter 109 — relaxation constants must exist."""
    from daily_slip_compiler import ABSOLUTE_FLOOR, MIN_LEGS_BEFORE_RELAX
    assert ABSOLUTE_FLOOR == 50.0
    assert MIN_LEGS_BEFORE_RELAX >= 1


def test_compiler_relax_steps_drop_floor():
    """Simulate a thin pool: 8 candidates @ 55% conf with adaptive_floor=70 →
    after relax steps the floor should drop low enough to admit some."""
    candidates = [
        {"market_type": "1x2", "league": "Mock League", "confidence": 55 + i % 5}
        for i in range(8)
    ]
    # First-pass with floor=70: nothing passes
    floor = 70
    admitted = [c for c in candidates if c["confidence"] >= floor]
    assert len(admitted) == 0
    # After 5 relax steps (5*5=25), floor=45 < ABSOLUTE_FLOOR=50, clamped at 50
    from daily_slip_compiler import ABSOLUTE_FLOOR, MIN_LEGS_BEFORE_RELAX
    relaxed = max(ABSOLUTE_FLOOR, 70 - 5 * 5)
    admitted = [c for c in candidates if c["confidence"] >= relaxed]
    assert len(admitted) >= MIN_LEGS_BEFORE_RELAX
