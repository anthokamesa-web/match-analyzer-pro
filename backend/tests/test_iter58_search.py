"""
Iter 58 — On-demand prediction search backend tests.

Endpoints tested:
  - GET /api/search/predictions
  - GET /api/search/teams (autocomplete)
"""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "").rstrip("/")
if not BASE_URL:
    # Fallback to the value baked into frontend/.env at test-discovery time
    with open("/app/frontend/.env") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                BASE_URL = line.split("=", 1)[1].strip().strip('"').rstrip("/")
                break

assert BASE_URL, "REACT_APP_BACKEND_URL not set"
SEARCH = f"{BASE_URL}/api/search"


@pytest.fixture(scope="session")
def client():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


# ---------- /api/search/predictions ----------

class TestSearchPredictions:
    def test_arsenal_returns_arsenal_vs_atletico_with_forebet_markets(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Arsenal"}, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["counts"]["total"] > 0, f"no results for Arsenal: {data}"

        # Search across all sections — fixture may end up in either bucket
        all_matches = (data.get("upcoming") or []) + (data.get("live") or []) + (data.get("recent") or [])
        target = None
        for m in all_matches:
            home = (m.get("home_team") or {}).get("name", "").lower()
            away = (m.get("away_team") or {}).get("name", "").lower()
            if "arsenal" in home and ("atletico" in away or "atlético" in away):
                target = m
                break
        assert target is not None, (
            f"Arsenal vs Atletico Madrid not found in results. "
            f"Sample home/away: "
            f"{[(m.get('home_team',{}).get('name'), m.get('away_team',{}).get('name')) for m in all_matches[:10]]}"
        )

        pred = target.get("prediction")
        assert pred is not None, f"no prediction attached to Arsenal vs Atletico: {target}"
        markets = [tp.get("market_type", "") for tp in (pred.get("top_predictions") or [])]
        assert any("Forebet" in m and "Match Result" in m for m in markets), (
            f"missing Forebet • Match Result in {markets}"
        )
        assert any("Forebet" in m and "Goals Total" in m for m in markets), (
            f"missing Forebet • Goals Total in {markets}"
        )

    def test_premier_league_multiple_fixtures(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Premier League"}, timeout=30)
        assert r.status_code == 200
        data = r.json()
        all_matches = (data.get("upcoming") or []) + (data.get("live") or []) + (data.get("recent") or [])
        assert len(all_matches) >= 2, f"expected multi-fixture PL search result, got {len(all_matches)}"
        # different team names
        team_pairs = {(m.get("home_team",{}).get("name"), m.get("away_team",{}).get("name")) for m in all_matches}
        assert len(team_pairs) >= 2

    def test_brazil_returns_brazilian_fixtures(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Brazil"}, timeout=30)
        assert r.status_code == 200
        data = r.json()
        all_matches = (data.get("upcoming") or []) + (data.get("live") or []) + (data.get("recent") or [])
        assert len(all_matches) >= 1, "expected at least 1 Brazil fixture"
        # at least one match should have Brazil/Brasileir/Copa do Brasil identifier
        hits = 0
        for m in all_matches:
            league = (m.get("league") or {})
            blob = f"{league.get('name','')} {league.get('country','')}".lower()
            if "brazil" in blob or "brasil" in blob:
                hits += 1
        assert hits >= 1, f"no BR-tagged fixtures: {[(m.get('league') or {}).get('name') for m in all_matches[:5]]}"

    def test_accent_insensitive_atletico(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Atletico"}, timeout=30)
        assert r.status_code == 200
        data = r.json()
        all_matches = (data.get("upcoming") or []) + (data.get("live") or []) + (data.get("recent") or [])
        assert len(all_matches) > 0, "Atletico (no accent) search returned 0"
        # Make sure at least one Atletico fixture (with or without accent) is present
        found = False
        for m in all_matches:
            home = (m.get("home_team") or {}).get("name", "").lower()
            away = (m.get("away_team") or {}).get("name", "").lower()
            if "atletico" in home or "atletico" in away or "atlético" in home or "atlético" in away:
                found = True
                break
        assert found, "no Atletico fixture in accent-insensitive search"

    def test_missing_q_returns_422(self, client):
        r = client.get(f"{SEARCH}/predictions", timeout=10)
        assert r.status_code == 422, f"expected 422 got {r.status_code}"

    def test_empty_q_returns_422(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": ""}, timeout=10)
        assert r.status_code == 422

    def test_whitespace_only_q(self, client):
        # FastAPI Query min_length checks raw len(); a single space passes min_length=1.
        # Backend should still respond 200 (even if empty results), but if it strips and fails, 422 is acceptable.
        r = client.get(f"{SEARCH}/predictions", params={"q": "   "}, timeout=10)
        assert r.status_code in (200, 422), f"unexpected status {r.status_code}"

    def test_days_back_out_of_range(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Arsenal", "days_back": 99}, timeout=10)
        assert r.status_code == 422

    def test_days_ahead_out_of_range_low(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Arsenal", "days_ahead": 0}, timeout=10)
        assert r.status_code == 422

    def test_days_ahead_out_of_range_high(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Arsenal", "days_ahead": 99}, timeout=10)
        assert r.status_code == 422

    def test_response_shape(self, client):
        r = client.get(f"{SEARCH}/predictions", params={"q": "Arsenal"}, timeout=30)
        assert r.status_code == 200
        d = r.json()
        for k in ("query", "now", "counts", "live", "upcoming", "recent"):
            assert k in d, f"missing key {k}"
        for k in ("live", "upcoming", "recent", "total"):
            assert k in d["counts"]


# ---------- /api/search/teams ----------

class TestAutocompleteTeams:
    def test_arsen_autocomplete_returns_arsenal(self, client):
        r = client.get(f"{SEARCH}/teams", params={"q": "arsen", "limit": 25}, timeout=15)
        assert r.status_code == 200, r.text
        data = r.json()
        results = data.get("results") or []
        assert len(results) >= 1, f"no autocomplete suggestions for 'arsen': {data}"
        joined = " | ".join(results).lower()
        assert "arsenal" in joined, f"'Arsenal' missing in suggestions: {results}"
        # prefix match should be ranked first
        first = results[0].lower()
        assert first.startswith("arsen"), f"first suggestion '{results[0]}' is not a prefix match"

    def test_autocomplete_empty_q_422(self, client):
        r = client.get(f"{SEARCH}/teams", timeout=10)
        assert r.status_code == 422

    def test_autocomplete_limit_bounds(self, client):
        r = client.get(f"{SEARCH}/teams", params={"q": "a", "limit": 99}, timeout=10)
        assert r.status_code == 422
