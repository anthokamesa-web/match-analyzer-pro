# Target Payout Builder — Phase 7 HTTP integration tests (public URL).
# Covers: auth, market catalog, preferences CRUD (PUT/GET/DELETE),
# build stages contract (200 + 422 all-disabled), and /betway/parlay
# eligibility regression (no real bet is placed: dummy selection only).
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
EMAIL = "testuser1@ndakubet.com"
PASSWORD = "strongpass123"
STAGE_IDS = [
    "discover_fixtures", "retrieve_markets", "apply_market_preferences",
    "analyze_statistics", "evaluate_probabilities", "optimize_combinations",
    "validate_target_payout",
]


@pytest.fixture(scope="module")
def client():
    s = requests.Session()
    r = s.post(f"{BASE_URL}/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, timeout=30)
    if r.status_code != 200:
        pytest.skip(f"login failed {r.status_code}")
    tok = r.json().get("token") or r.json().get("access_token")
    if tok:
        s.headers.update({"Authorization": f"Bearer {tok}"})
    yield s
    # always restore defaults
    s.delete(f"{BASE_URL}/api/target-payout/preferences", timeout=30)


# --- auth guard
def test_build_requires_auth():
    r = requests.post(f"{BASE_URL}/api/target-payout/build", json={"stake": 20, "target": 500}, timeout=30)
    assert r.status_code in (401, 403)


# --- market catalog
def test_market_catalog_19(client):
    r = client.get(f"{BASE_URL}/api/target-payout/market-catalog", timeout=30)
    assert r.status_code == 200
    data = r.json()
    print("catalog keys", list(data.keys()))
    markets = data.get("markets") or [m for c in data.get("categories", []) for m in c.get("markets", [])]
    assert len([m for m in markets if m.get("supported")]) == 19


# --- preferences persistence
def test_prefs_put_get_delete(client):
    r = client.put(f"{BASE_URL}/api/target-payout/preferences",
                   json={"enabled_market_ids": ["match_winner_1x2", "BOGUS_X"]}, timeout=30)
    assert r.status_code == 200, r.text
    saved = r.json()["enabled_market_ids"]
    assert "BOGUS_X" not in saved
    g = client.get(f"{BASE_URL}/api/target-payout/preferences", timeout=30).json()
    assert g["source"] == "saved"
    assert g["enabled_market_ids"] == saved
    d = client.delete(f"{BASE_URL}/api/target-payout/preferences", timeout=30)
    assert d.status_code == 200
    g2 = client.get(f"{BASE_URL}/api/target-payout/preferences", timeout=30).json()
    assert len(g2["enabled_market_ids"]) == 19


# --- build stages (target likely unreachable)
def test_build_stages_unreachable(client):
    client.delete(f"{BASE_URL}/api/target-payout/preferences", timeout=30)
    r = client.post(f"{BASE_URL}/api/target-payout/build", json={
        "stake": 20, "target": 500, "target_type": "total_payout", "max_legs": 8,
        "risk_profile": "balanced"}, timeout=90)
    assert r.status_code == 200, r.text
    d = r.json()
    print("alts", len(d.get("alternatives") or []), "skipped", d.get("skipped_strategies"), "pool", d.get("candidate_pool_size"))
    assert [s["id"] for s in d["stages"]] == STAGE_IDS
    for s in d["stages"]:
        assert s["status"] == "completed", s
        assert isinstance(s["elapsed_ms"], (int, float))
    assert isinstance(d["total_elapsed_ms"], (int, float))


# --- build reachable
def test_build_reachable(client):
    r = client.post(f"{BASE_URL}/api/target-payout/build", json={
        "stake": 20, "target": 120, "target_type": "total_payout", "max_legs": 8,
        "risk_profile": "aggressive"}, timeout=90)
    assert r.status_code == 200, r.text
    d = r.json()
    alts = d.get("alternatives") or []
    print("reachable alts", [(a.get("strategy"), a.get("combined_odds"), len(a.get("legs", []))) for a in alts])
    for a in alts:
        assert a["combined_odds"] * 20 >= 120 - 0.01


# --- 422 all disabled
def test_build_422_all_disabled(client):
    r = client.put(f"{BASE_URL}/api/target-payout/preferences", json={"enabled_market_ids": []}, timeout=30)
    assert r.status_code == 200
    try:
        b = client.post(f"{BASE_URL}/api/target-payout/build", json={
            "stake": 20, "target": 500, "max_legs": 8, "target_type": "total_payout",
            "risk_profile": "balanced"}, timeout=60)
        assert b.status_code == 422, b.text
        det = b.json()["detail"]
        st = {s["id"]: s["status"] for s in det["stages"]}
        assert st["apply_market_preferences"] == "failed"
        for sid in ("analyze_statistics", "evaluate_probabilities", "optimize_combinations", "validate_target_payout"):
            assert st[sid] == "pending"
    finally:
        client.delete(f"{BASE_URL}/api/target-payout/preferences", timeout=30)


# --- invalid payload validation
def test_build_invalid_stake(client):
    r = client.post(f"{BASE_URL}/api/target-payout/build", json={"stake": -5, "target": 100}, timeout=30)
    assert r.status_code in (400, 422)


# --- /betway/parlay contract regression — SAFE: disclaimer=False is rejected
# synchronously (400) before any background Betway session is launched.
# NOTE: a fake-fixture payload with accepted_disclaimer=True returns 200 pending
# and launches a REAL Betway login — never send that from tests.
def test_parlay_disclaimer_gate(client):
    r = client.post(f"{BASE_URL}/api/betway/parlay", json={
        "action": "place", "stake": 1, "accepted_disclaimer": False,
        "selections": [{"home_team": "TEST_Home FC", "away_team": "TEST_Away FC",
                        "market_label": "Match Winner", "pick": "Home", "odds": 1.5}]}, timeout=30)
    assert r.status_code == 400
    assert "disclaimer" in r.text.lower()


def test_parlay_schema_validation(client):
    r = client.post(f"{BASE_URL}/api/betway/parlay", json={"action": "place", "stake": 1,
                    "accepted_disclaimer": True, "selections": []}, timeout=30)
    assert r.status_code == 422
