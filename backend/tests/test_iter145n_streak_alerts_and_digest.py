"""Iter 145n + 145o — Streak alerts + Slack/Discord digest API tests.

Hits the live API so we exercise:
- POST /api/admin/streak-alerts/run  (auth + alert pass)
- POST /api/admin/streak-alerts/reset (dedup ledger clear)
- POST /api/admin/digest/run  (graceful no-webhook short-circuit)
"""
import os
import requests

API_URL = os.environ.get("BACKEND_BASE_URL", "http://localhost:8001").rstrip("/")
API = f"{API_URL}/api"

ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASSWORD = "adminpass123"

USER_EMAIL = "testuser1@ndakubet.com"
USER_PASSWORD = "strongpass123"


def _login(email: str, password: str) -> str:
    r = requests.post(
        f"{API}/auth/login",
        json={"email": email, "password": password},
        timeout=15,
    )
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _admin_token() -> str:
    return _login(ADMIN_EMAIL, ADMIN_PASSWORD)


def _user_token() -> str:
    return _login(USER_EMAIL, USER_PASSWORD)


def test_streak_alerts_non_admin_blocked():
    """Regular user must NOT be able to trigger the streak alerts pass."""
    t = _user_token()
    r = requests.post(
        f"{API}/admin/streak-alerts/run",
        headers={"Authorization": f"Bearer {t}"},
        timeout=15,
    )
    assert r.status_code in (401, 403), r.text


def test_streak_alerts_reset_and_run():
    """Reset the ledger then trigger — verify the response shape."""
    t = _admin_token()
    h = {"Authorization": f"Bearer {t}"}

    r = requests.post(f"{API}/admin/streak-alerts/reset", headers=h, timeout=15)
    assert r.status_code == 200, r.text
    assert "deleted" in r.json()

    r = requests.post(f"{API}/admin/streak-alerts/run", headers=h, timeout=60)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["threshold_pp"] == 20.0
    assert "drifted_leagues" in body
    assert "alerts_dispatched" in body
    assert isinstance(body.get("alerts"), list)


def test_streak_alerts_dedup_idempotent():
    """Running twice in a row should produce 0 new alerts on the second pass."""
    t = _admin_token()
    h = {"Authorization": f"Bearer {t}"}

    # First reset + run to seed the ledger.
    requests.post(f"{API}/admin/streak-alerts/reset", headers=h, timeout=15)
    r1 = requests.post(f"{API}/admin/streak-alerts/run", headers=h, timeout=60)
    assert r1.status_code == 200

    # Second run — every prior alert is in the dedup ledger now.
    r2 = requests.post(f"{API}/admin/streak-alerts/run", headers=h, timeout=60)
    assert r2.status_code == 200
    assert r2.json()["drifted_leagues"] == 0
    assert r2.json()["alerts_dispatched"] == 0


def test_digest_run_returns_clean_no_webhook_payload():
    """With no SLACK/DISCORD URL configured the call returns a friendly status."""
    t = _admin_token()
    h = {"Authorization": f"Bearer {t}"}
    r = requests.post(f"{API}/admin/digest/run", headers=h, timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    # Either no webhooks (default in dev) or a successful POST.
    assert "sent" in body
    if body["sent"] is False:
        assert "no webhook URLs configured" in body.get("reason", "")
    else:
        # If a webhook is configured the response carries the upstream status.
        assert "date" in body
