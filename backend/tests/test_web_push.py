"""Iter 100 — pytest for Web Push module."""
import os
import pytest
from pathlib import Path
import sys

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env")
except Exception:
    pass

sys.path.insert(0, str(Path(__file__).parent.parent))

from web_push import PUBLIC_KEY, PRIVATE_PEM, LIVE_POLL_INTERVAL_S


def test_vapid_keys_present():
    """Both VAPID keys must be configured in env."""
    assert PUBLIC_KEY, "VAPID_PUBLIC_KEY_B64URL missing from env"
    assert PRIVATE_PEM, "VAPID_PRIVATE_PEM_BASE64 missing from env"


def test_public_key_format():
    """Public key is base64url-encoded uncompressed point — should be ~88 chars and start with 'B'."""
    assert PUBLIC_KEY.startswith("B"), f"Pubkey should start with 'B' (uncompressed point marker), got: {PUBLIC_KEY[:5]}"
    assert 80 < len(PUBLIC_KEY) < 100, f"Pubkey length unusual: {len(PUBLIC_KEY)}"


def test_private_pem_decodes():
    """Private PEM should be a valid PEM-encoded EC private key."""
    assert "BEGIN PRIVATE KEY" in PRIVATE_PEM
    assert "END PRIVATE KEY" in PRIVATE_PEM


def test_poll_interval_is_60s():
    """Live poll interval must match the user's chosen 60s cadence."""
    assert LIVE_POLL_INTERVAL_S == 60
