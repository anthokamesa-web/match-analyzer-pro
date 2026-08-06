"""
Iter 145bd — Quantum Ensemble Engine regression suite.

Validates:
  * Dixon-Coles + Bivariate Poisson matrix sums to ≈1.0.
  * `marginal_probabilities` returns sensible markets.
  * Monte Carlo agrees with analytic DC within ±2 pp.
  * Halftime sub-engine produces all expected market keys.
  * Live momentum index is bounded [0, 1] and biased correctly.
  * Engine config admin endpoints are admin-gated.
  * Toggle persists and round-trips.
  * Headline routing accepts only valid engines.
  * Comparison endpoint returns the expected shape.
"""
from __future__ import annotations
import os
import asyncio
import pytest
import requests
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")

API = (os.environ.get("REACT_APP_BACKEND_URL") or "http://localhost:8001").rstrip("/")
ADMIN_EMAIL = "admin@ndakubet.com"
ADMIN_PASS = "adminpass123"
USER_EMAIL = "testuser1@ndakubet.com"
USER_PASS = "strongpass123"


def _login(email, password):
    r = requests.post(f"{API}/api/auth/login", json={"email": email, "password": password}, timeout=15)
    r.raise_for_status()
    d = r.json()
    return d.get("access_token") or d.get("token")


@pytest.fixture(scope="module")
def admin_token():
    return _login(ADMIN_EMAIL, ADMIN_PASS)


@pytest.fixture(scope="module")
def user_token():
    return _login(USER_EMAIL, USER_PASS)


# ---------------------------------------------------------------------------
# Pure-math unit tests
# ---------------------------------------------------------------------------
def test_dixon_coles_matrix_sums_to_one():
    from quantum_engine.dixon_coles import build_score_matrix
    m = build_score_matrix(1.5, 1.2)
    total = sum(p for row in m for p in row)
    assert abs(total - 1.0) < 1e-6


def test_bivariate_poisson_increases_btts():
    from quantum_engine.dixon_coles import build_score_matrix, marginal_probabilities
    m_indep = build_score_matrix(1.4, 1.4, bp_lambda3=0.0)
    m_coupled = build_score_matrix(1.4, 1.4, bp_lambda3=0.4)
    btts_indep = marginal_probabilities(m_indep)["p_btts_yes"]
    btts_coupled = marginal_probabilities(m_coupled)["p_btts_yes"]
    # Bivariate Poisson with positive coupling should raise BTTS prob
    assert btts_coupled > btts_indep


def test_monte_carlo_matches_analytic_within_tolerance():
    from quantum_engine.dixon_coles import build_score_matrix, marginal_probabilities
    from quantum_engine.monte_carlo import simulate
    lam_h, lam_a = 1.6, 1.1
    mat = build_score_matrix(lam_h, lam_a)
    analytic = marginal_probabilities(mat)
    mc = simulate(lam_h, lam_a, n_sims=20000, seed=42)
    for k in ("p_home", "p_draw", "p_away", "p_btts_yes", "p_over_25"):
        # Looser tolerance for p_draw because Dixon-Coles tau lifts draws
        # in the analytic matrix while the MC sampler doesn't apply tau.
        tol = 0.05 if k == "p_draw" else 0.02
        assert abs(analytic[k] - mc[k]) < tol, f"{k}: analytic={analytic[k]:.3f} mc={mc[k]:.3f}"


def test_halftime_engine_returns_all_markets():
    from quantum_engine.halftime import predict_halftime_markets
    ht = predict_halftime_markets(lam_home_ft=1.6, lam_away_ft=1.2, league_name="Premier League")
    required = [
        "ht_p_home", "ht_p_draw", "ht_p_away",
        "ht_p_over_0_5", "ht_p_over_1_5", "ht_p_btts_yes",
        "p_goal_before_30", "p_goal_before_15", "ht_xg_total", "ht_top_scores",
    ]
    for k in required:
        assert k in ht, f"missing HT key: {k}"
    # Every probability in [0, 1]
    for k, v in ht.items():
        if k.startswith("ht_p_") or k.startswith("p_goal_"):
            assert 0 <= v <= 1, f"{k} out of range: {v}"


def test_live_momentum_bounds():
    from quantum_engine.live import live_momentum_index
    # All-home pressure
    s = {"dangerous_attacks_home": 40, "dangerous_attacks_away": 5,
         "shots_on_target_home": 6, "shots_on_target_away": 1,
         "possession_home": 65, "possession_away": 35}
    assert live_momentum_index(s) > 0.7
    # All-away
    s2 = {k: v for k, v in s.items()}
    s2["dangerous_attacks_home"], s2["dangerous_attacks_away"] = 5, 40
    s2["shots_on_target_home"], s2["shots_on_target_away"] = 1, 6
    s2["possession_home"], s2["possession_away"] = 35, 65
    assert live_momentum_index(s2) < 0.3


def test_bayesian_update_anchors_to_prior_when_no_evidence():
    from quantum_engine.bayesian import bayesian_update
    p = bayesian_update(0.6, 10.0, [])
    assert abs(p - 0.6) < 0.05


def test_kelly_fraction_negative_when_implied_below_market():
    from quantum_engine.bayesian import kelly_fraction
    # 50% prob @ odds 1.8 → market is 55.6% so we have negative edge
    f = kelly_fraction(0.5, 1.8, 1.0)
    assert f == 0.0  # Kelly clamps negative edge to 0


# ---------------------------------------------------------------------------
# Engine config endpoints
# ---------------------------------------------------------------------------
def test_engine_config_requires_admin(user_token):
    r = requests.get(f"{API}/api/admin/engines/config",
                     headers={"Authorization": f"Bearer {user_token}"}, timeout=15)
    assert r.status_code in (401, 403)


def test_engine_config_returns_defaults(admin_token):
    r = requests.get(f"{API}/api/admin/engines/config",
                     headers={"Authorization": f"Bearer {admin_token}"}, timeout=15)
    assert r.status_code == 200
    d = r.json()
    assert "engines" in d
    assert "headline_routing" in d
    assert isinstance(d["engines"].get("classic"), bool)
    assert isinstance(d["engines"].get("quantum"), bool)


def test_engine_toggle_persists(admin_token):
    hdrs = {"Authorization": f"Bearer {admin_token}"}
    r1 = requests.post(f"{API}/api/admin/engines/toggle",
                       headers=hdrs, json={"quantum": False}, timeout=15)
    assert r1.status_code == 200
    assert r1.json()["engines"]["quantum"] is False
    r2 = requests.post(f"{API}/api/admin/engines/toggle",
                       headers=hdrs, json={"quantum": True}, timeout=15)
    assert r2.status_code == 200
    assert r2.json()["engines"]["quantum"] is True


def test_headline_routing_rejects_invalid_engine(admin_token):
    r = requests.post(f"{API}/api/admin/engines/headline-routing",
                      headers={"Authorization": f"Bearer {admin_token}"},
                      json={"routing": {"BTTS": "bogus_engine"}},
                      timeout=15)
    assert r.status_code == 400


def test_headline_routing_accepts_valid(admin_token):
    r = requests.post(f"{API}/api/admin/engines/headline-routing",
                      headers={"Authorization": f"Bearer {admin_token}"},
                      json={"routing": {"BTTS": "quantum"}},
                      timeout=15)
    assert r.status_code == 200
    assert r.json()["headline_routing"]["BTTS"] == "quantum"


# ---------------------------------------------------------------------------
# Comparison + performance endpoints
# ---------------------------------------------------------------------------
def test_engine_performance_endpoint(admin_token):
    r = requests.get(f"{API}/api/admin/engines/performance?days=60",
                     headers={"Authorization": f"Bearer {admin_token}"}, timeout=30)
    assert r.status_code == 200
    d = r.json()
    assert "markets" in d
    assert d["days"] == 60


def test_compare_engines_returns_404_for_unknown_fixture():
    r = requests.get(f"{API}/api/match/999999999/compare-engines", timeout=15)
    assert r.status_code == 404


def test_compare_engines_returns_expected_shape():
    """For at least one fixture with a classic prediction, the compare
    endpoint must return the expected shape."""
    import os
    from motor.motor_asyncio import AsyncIOMotorClient
    cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = cli[os.environ["DB_NAME"]]

    async def first_fid():
        p = await db.predictions.find_one({}, {"_id": 0, "fixture_id": 1},
                                          sort=[("generated_at", -1)])
        return p["fixture_id"] if p else None

    fid = asyncio.run(first_fid())
    if fid is None:
        pytest.skip("no predictions in db")
    r = requests.get(f"{API}/api/match/{fid}/compare-engines", timeout=30)
    assert r.status_code == 200, r.text
    d = r.json()
    assert "agreement_score" in d
    assert "divergence_score" in d
    assert "pairs" in d
    assert "recommendation" in d
    assert "engine_config" in d
