"""
Iter 128 backend tests:
- GET /api/auth/me — UserPublic.currency field (default USD)
- PATCH /api/me/currency — supported codes, case-insensitive, invalid → 400, no auth → 401
- POST /api/me/earnings — currency persistence
- Regressions: /api/me/language, /api/account/daily-slip/history, /api/account/daily-slip/roi
"""
import os
import time
import pytest
import requests
from datetime import datetime, timezone

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
TEST_EMAIL = "testuser1@ndakubet.com"
TEST_PASSWORD = "strongpass123"

SUPPORTED = ["USD", "EUR", "GBP", "CAD", "ZAR", "KES", "NGN", "GHS", "XOF"]


@pytest.fixture(scope="module")
def token():
    r = requests.post(
        f"{BASE_URL}/api/auth/login",
        json={"email": TEST_EMAIL, "password": TEST_PASSWORD},
        timeout=15,
    )
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
    data = r.json()
    tok = data.get("token") or data.get("access_token")
    assert tok, f"no token in response: {data}"
    return tok


@pytest.fixture(scope="module")
def auth_headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


@pytest.fixture(scope="module", autouse=True)
def reset_currency_after(auth_headers):
    """Reset back to USD after all tests run (agent-to-agent context note)."""
    yield
    try:
        requests.patch(
            f"{BASE_URL}/api/me/currency",
            json={"currency": "USD"},
            headers=auth_headers,
            timeout=10,
        )
    except Exception as e:
        print(f"cleanup failed: {e}")


class TestAuthMeCurrency:
    def test_auth_me_has_currency_field(self, auth_headers):
        r = requests.get(f"{BASE_URL}/api/auth/me", headers=auth_headers, timeout=10)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "currency" in data, f"currency field missing in /auth/me response: {data}"
        assert isinstance(data["currency"], str)
        assert data["currency"] in SUPPORTED + ["USD"]


class TestPatchCurrency:
    @pytest.mark.parametrize("code", SUPPORTED)
    def test_patch_currency_supported_codes(self, auth_headers, code):
        r = requests.patch(
            f"{BASE_URL}/api/me/currency",
            json={"currency": code},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, f"{code} → {r.status_code} {r.text}"
        body = r.json()
        assert body.get("ok") is True
        assert body.get("currency") == code

        # Verify /auth/me reflects new currency
        me = requests.get(f"{BASE_URL}/api/auth/me", headers=auth_headers, timeout=10)
        assert me.status_code == 200
        assert me.json().get("currency") == code, f"/auth/me did not reflect {code}: {me.json()}"

    def test_patch_currency_lowercase_uppercased(self, auth_headers):
        r = requests.patch(
            f"{BASE_URL}/api/me/currency",
            json={"currency": "eur"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("ok") is True
        assert body.get("currency") == "EUR"

        me = requests.get(f"{BASE_URL}/api/auth/me", headers=auth_headers, timeout=10)
        assert me.json().get("currency") == "EUR"

    def test_patch_currency_invalid_code(self, auth_headers):
        r = requests.patch(
            f"{BASE_URL}/api/me/currency",
            json={"currency": "XYZ"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text}"
        detail = r.json().get("detail", "")
        # Detail should list supported currencies
        assert "USD" in str(detail) and "EUR" in str(detail), f"detail missing supported list: {detail}"

    def test_patch_currency_no_auth(self):
        r = requests.patch(
            f"{BASE_URL}/api/me/currency",
            json={"currency": "USD"},
            timeout=10,
        )
        assert r.status_code in (401, 403), f"expected 401/403, got {r.status_code}: {r.text}"


class TestEarningsCurrency:
    def test_post_earning_with_kes_currency(self, auth_headers):
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        payload = {
            "date": today,
            "stake": 100.0,
            "return_amount": 250.0,
            "currency": "KES",
        }
        r = requests.post(
            f"{BASE_URL}/api/me/earnings",
            json=payload,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code in (200, 201), f"earnings POST failed: {r.status_code} {r.text}"
        created = r.json()
        # Optional check on returned object
        if isinstance(created, dict) and "currency" in created:
            assert created["currency"] == "KES"

        # GET monthly and confirm entry with KES exists
        year = int(today[:4])
        month = int(today[5:7])
        g = requests.get(
            f"{BASE_URL}/api/me/earnings/monthly",
            params={"year": year, "month": month},
            headers=auth_headers,
            timeout=10,
        )
        assert g.status_code == 200, f"monthly fetch failed: {g.status_code} {g.text}"
        data = g.json()
        entries = data.get("entries") if isinstance(data, dict) else []
        assert isinstance(entries, list), f"entries not a list: {data}"
        kes_match = [e for e in entries if e.get("date") == today and e.get("currency") == "KES"]
        assert kes_match, f"KES entry for {today} not found in monthly entries: {entries}"
        # Cleanup TEST entry
        try:
            requests.delete(f"{BASE_URL}/api/me/earnings/{today}", headers=auth_headers, timeout=10)
        except Exception:
            pass


class TestRegressions:
    def test_patch_language_fr(self, auth_headers):
        r = requests.patch(
            f"{BASE_URL}/api/me/language",
            json={"language": "fr"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, f"language patch failed: {r.status_code} {r.text}"

    def test_daily_slip_history_fast(self, auth_headers):
        start = time.time()
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/history",
            headers=auth_headers,
            timeout=10,
        )
        elapsed = time.time() - start
        assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"
        assert elapsed < 2.5, f"daily-slip/history too slow: {elapsed:.2f}s"

    def test_daily_slip_roi_fast(self, auth_headers):
        start = time.time()
        r = requests.get(
            f"{BASE_URL}/api/account/daily-slip/roi",
            headers=auth_headers,
            timeout=10,
        )
        elapsed = time.time() - start
        assert r.status_code == 200, f"{r.status_code} {r.text[:200]}"
        assert elapsed < 2.5, f"daily-slip/roi too slow: {elapsed:.2f}s"
