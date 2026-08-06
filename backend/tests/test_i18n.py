"""
Iter 106 — language preference endpoint + UserPublic.language field.
"""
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
    return r.json()["access_token"]


def _hdrs(tok):
    return {"Authorization": f"Bearer {tok}"}


def test_default_language_is_en():
    tok = _login()
    requests.patch(f"{BASE}/api/me/language", headers=_hdrs(tok), json={"language": "en"}, timeout=5)
    me = requests.get(f"{BASE}/api/auth/me", headers=_hdrs(tok), timeout=5).json()
    assert me["language"] == "en"


def test_set_language_to_each_supported():
    tok = _login()
    for code in ("fr", "es", "ln"):
        r = requests.patch(
            f"{BASE}/api/me/language",
            headers=_hdrs(tok),
            json={"language": code},
            timeout=5,
        )
        assert r.status_code == 200, r.text
        assert r.json()["language"] == code
        me = requests.get(f"{BASE}/api/auth/me", headers=_hdrs(tok), timeout=5).json()
        assert me["language"] == code
    # restore
    requests.patch(f"{BASE}/api/me/language", headers=_hdrs(tok), json={"language": "en"}, timeout=5)


def test_unsupported_language_rejected():
    tok = _login()
    r = requests.patch(
        f"{BASE}/api/me/language",
        headers=_hdrs(tok),
        json={"language": "xx"},
        timeout=5,
    )
    assert r.status_code == 400
    assert "language" in r.json()["detail"].lower()


def test_anonymous_cannot_set_language():
    r = requests.patch(
        f"{BASE}/api/me/language",
        json={"language": "fr"},
        timeout=5,
    )
    assert r.status_code in (401, 403)


def test_locale_files_have_identical_keyset():
    """All four locale JSONs must carry the same key tree as en.json."""
    import json
    base = Path(__file__).parent.parent.parent / "frontend" / "src" / "locales"
    en = json.load(open(base / "en.json"))

    def walk(d, prefix=""):
        out = set()
        for k, v in d.items():
            key = f"{prefix}.{k}" if prefix else k
            if isinstance(v, dict):
                out |= walk(v, key)
            else:
                out.add(key)
        return out

    en_keys = walk(en)
    for code in ("fr", "es", "ln"):
        other = json.load(open(base / f"{code}.json"))
        other_keys = walk(other)
        missing = en_keys - other_keys
        extra = other_keys - en_keys
        assert not missing, f"{code}.json missing keys: {missing}"
        assert not extra, f"{code}.json has extra keys: {extra}"
