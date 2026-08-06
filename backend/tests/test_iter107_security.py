"""
Iter 107 — Security hardening: rate limit, lockout, password policy,
                 security headers, and the new stream envelope.

Hits the running supervisor-managed backend at localhost:8001.
"""
import os
import sys
import time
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


# ---------- Password policy (register) ------------------------------------

def test_register_rejects_short_password():
    r = requests.post(
        f"{BASE}/api/auth/register",
        json={"email": f"sec1_{int(time.time())}@example.com", "password": "abc12"},
        timeout=5,
    )
    assert r.status_code in (400, 422)


def test_register_rejects_password_without_digit():
    r = requests.post(
        f"{BASE}/api/auth/register",
        json={"email": f"sec2_{int(time.time())}@example.com", "password": "longenoughtext"},
        timeout=5,
    )
    assert r.status_code in (400, 422)
    body = r.text.lower()
    assert "letter" in body or "digit" in body


def test_register_accepts_strong_password():
    suffix = int(time.time())
    email = f"sec3_{suffix}@example.com"
    r = requests.post(
        f"{BASE}/api/auth/register",
        json={"email": email, "password": "HardP4ssw0rd"},
        timeout=10,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["user"]["email"] == email


# ---------- Brute-force lockout ------------------------------------------

def test_brute_force_lockout_triggers_after_5_fails():
    # Re-use the previously-created sec3 account (has a valid password)
    # to drive the failed counter to 5 → lockout.
    suffix = int(time.time())
    email = f"sec_lockout_{suffix}@example.com"
    requests.post(
        f"{BASE}/api/auth/register",
        json={"email": email, "password": "RealP4ssw0rd"},
        timeout=10,
    )
    bad = {"email": email, "password": "WrongP4ssw0rd"}
    statuses = []
    for _ in range(6):
        r = requests.post(f"{BASE}/api/auth/login", json=bad, timeout=5)
        statuses.append(r.status_code)
    # After 5 wrong attempts, the 6th must be locked out (429).
    assert 429 in statuses, f"expected lockout in {statuses}"
    # Even the correct password should now be rejected with 429.
    correct = {"email": email, "password": "RealP4ssw0rd"}
    r = requests.post(f"{BASE}/api/auth/login", json=correct, timeout=5)
    assert r.status_code == 429, r.text


# ---------- Security headers ---------------------------------------------

def test_security_headers_present():
    r = requests.get(f"{BASE}/api/auth/me", timeout=5)
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert r.headers.get("x-frame-options") == "DENY"
    assert "max-age=31536000" in r.headers.get("strict-transport-security", "")
    assert "strict-origin" in r.headers.get("referrer-policy", "")
    assert "geolocation=()" in r.headers.get("permissions-policy", "")


# ---------- Stream envelope (new shape) ----------------------------------

def test_stream_envelope_has_animation_3d_and_live_video_fields():
    r = requests.get(f"{BASE}/api/streams/9999999", timeout=20)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "animation_3d" in body
    assert "live_video" in body
    # Either an animation 3D widget URL OR not available at all
    if body.get("available"):
        assert body["animation_3d"] is not None
        # live_video may be None — most aiscore matches don't expose HLS
        if body["live_video"] is not None:
            assert "url" in body["live_video"]
            assert body["live_video"]["kind"] in ("hls", "mp4")


def test_no_betway_endpoint_remains():
    """Iter 107 — the explicit /api/streams/{fid}/betway endpoint
    must be gone.  Hitting it should now 404 (no route)."""
    r = requests.get(
        f"{BASE}/api/streams/123/betway",
        headers={"Authorization": "Bearer none"},
        timeout=5,
    )
    assert r.status_code == 404
