"""
Iteration 8: HT predictions + Betway share-card pipeline tests.

Covers:
  - GET /api/elite-leagues  (UCL must be FIRST)
  - GET /api/predictions/top15?day=today (HT markets present + varied confidence)
  - GET /api/big-leagues/predictions?day=today (HT markets present)
  - db.halftime_predictions persisted after compile
  - accuracy_tracker._evaluate_prediction handles HT markets (synthetic)
  - parlay_card.render_parlay_card returns bytes / raises on lost
  - GET /api/betway/parlay/{id}/card.png  (200/409/410)
  - GET /api/betway/parlay/{id}/share    (links + headline)
  - GET /api/betway/public/card/{id}.png (no auth, 404 for non-shareable)
  - BETWAY_MARKET_LABELS contains HT O/U 0.5 and HT O/U 1.5
  - Regression: /api/, /api/predictions/top15 shape, /api/accuracy/summary,
    /api/betway/account
"""
import os
import sys
import time
import uuid
import asyncio
import pytest
import requests
from datetime import datetime, timezone

# Allow imports from /app/backend
sys.path.insert(0, "/app/backend")

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")
API = f"{BASE_URL}/api"

TEST_EMAIL = f"TEST_iter8_{uuid.uuid4().hex[:8]}@ndakubet.com"
TEST_PASSWORD = "strongpass123"


# ---------- shared session + auth -------------------------------------------

@pytest.fixture(scope="session")
def http():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="session")
def auth_token(http):
    # Register a fresh test user
    r = http.post(f"{API}/auth/register", json={"email": TEST_EMAIL, "password": TEST_PASSWORD}, timeout=30)
    if r.status_code not in (200, 201, 400):
        pytest.skip(f"register failed: {r.status_code} {r.text[:200]}")
    if r.status_code == 400:
        # Already exists -> login
        r = http.post(f"{API}/auth/login", json={"email": TEST_EMAIL, "password": TEST_PASSWORD}, timeout=30)
    data = r.json()
    token = data.get("access_token") or data.get("token")
    if not token:
        pytest.skip(f"no token in auth response: {data}")
    return token


@pytest.fixture(scope="session")
def auth_http(http, auth_token):
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json", "Authorization": f"Bearer {auth_token}"})
    return s


@pytest.fixture(scope="session")
def me(auth_http):
    r = auth_http.get(f"{API}/auth/me", timeout=15)
    assert r.status_code == 200, r.text
    return r.json()


# ---------- Elite leagues ----------------------------------------------------

class TestEliteLeagues:
    def test_ucl_first(self, http):
        r = http.get(f"{API}/elite-leagues", timeout=20)
        assert r.status_code == 200, r.text
        data = r.json()
        leagues = data.get("leagues") if isinstance(data, dict) else data
        assert isinstance(leagues, list) and len(leagues) > 0
        first = leagues[0]
        # Identify UCL
        assert (
            first.get("slug") == "champions-league"
            or first.get("id") == 2
            or "Champions League" in (first.get("name") or "")
        ), f"first league is not UCL: {first}"
        # Flag check (if present)
        if "flag" in first:
            assert first["flag"] in ("🏆", "⭐") or first["flag"]


# ---------- Predictions top15 + HT pipeline ----------------------------------

class TestTop15HTMarkets:
    @pytest.fixture(scope="class")
    def top15(self, http):
        # Allow up to ~75s for first compile
        last = None
        for attempt in range(8):
            r = http.get(f"{API}/predictions/top15?day=today", timeout=60)
            last = r
            if r.status_code == 200:
                payload = r.json()
                preds = payload.get("predictions") if isinstance(payload, dict) else payload
                if preds and len(preds) > 0:
                    return payload
            time.sleep(10)
        pytest.skip(f"top15 never returned data: {last.status_code if last else 'no response'}")

    def test_top15_status_and_shape(self, top15):
        preds = top15.get("predictions") if isinstance(top15, dict) else top15
        assert isinstance(preds, list) and len(preds) > 0
        item = preds[0]
        assert "match" in item
        assert "top_predictions" in item
        assert isinstance(item["top_predictions"], list)

    def test_ht_markets_present(self, top15):
        preds = top15.get("predictions") if isinstance(top15, dict) else top15
        ht_market_names = {"HT Result", "HT O/U 0.5", "HT BTTS"}
        # At least one match should expose all 3 HT markets
        any_full = False
        for item in preds[:5]:
            markets = {m.get("market") for m in item["top_predictions"]}
            if ht_market_names.issubset(markets):
                any_full = True
                break
        assert any_full, f"No match exposes all HT markets in top_predictions; saw: " \
                        f"{[m.get('market') for m in preds[0]['top_predictions']]}"

    def test_ht_confidence_varies(self, top15):
        """Confidence values for HT markets should NOT all be uniform 55/68/70."""
        preds = top15.get("predictions") if isinstance(top15, dict) else top15
        ht_result_confs = []
        ht_ou_confs = []
        ht_btts_confs = []
        for item in preds[:10]:
            for m in item["top_predictions"]:
                if m.get("market") == "HT Result":
                    ht_result_confs.append(m.get("confidence"))
                elif m.get("market") == "HT O/U 0.5":
                    ht_ou_confs.append(m.get("confidence"))
                elif m.get("market") == "HT BTTS":
                    ht_btts_confs.append(m.get("confidence"))
        # Need at least 3 samples per market
        if len(ht_result_confs) < 3:
            pytest.skip("not enough HT Result samples to assert variance")
        for label, vals in [("HT Result", ht_result_confs),
                            ("HT O/U 0.5", ht_ou_confs),
                            ("HT BTTS", ht_btts_confs)]:
            if len(set(vals)) <= 1:
                pytest.fail(f"{label} confidence is uniform across matches: {vals}")

    def test_db_halftime_predictions_populated(self, top15):
        """After top15 compile, db.halftime_predictions should have rows."""
        from motor.motor_asyncio import AsyncIOMotorClient
        mongo_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
        db_name = os.environ.get("DB_NAME", "test_database")

        async def _check():
            client = AsyncIOMotorClient(mongo_url)
            try:
                db = client[db_name]
                cnt = await db.halftime_predictions.count_documents({})
                if cnt == 0:
                    return None, 0
                doc = await db.halftime_predictions.find_one({}, {"_id": 0})
                return doc, cnt
            finally:
                client.close()

        doc, cnt = asyncio.run(_check())
        assert cnt > 0, "db.halftime_predictions is empty after top15 compile"
        assert doc is not None
        # Required keys
        for key in ("ht_result", "ht_over_under", "ht_btts", "generated_at"):
            assert key in doc, f"halftime_predictions missing key {key}; doc keys: {list(doc.keys())}"
        # Match identifier — accept either match_id or fixture_id
        assert "match_id" in doc or "fixture_id" in doc, f"missing fixture/match id: {list(doc.keys())}"


# ---------- Big leagues HT inclusion ----------------------------------------

class TestBigLeaguesHT:
    def test_big_leagues_predictions(self, http):
        r = http.get(f"{API}/big-leagues/predictions?day=today", timeout=60)
        if r.status_code != 200:
            pytest.skip(f"big-leagues endpoint returned {r.status_code}")
        data = r.json()
        preds = data.get("predictions") if isinstance(data, dict) else data
        if not preds:
            pytest.skip("big-leagues returned 0 predictions today")
        ht_markets = {"HT Result", "HT O/U 0.5", "HT BTTS"}
        any_ht = False
        for item in preds[:10]:
            tops = item.get("top_predictions") or []
            seen = {m.get("market") for m in tops}
            if ht_markets.issubset(seen):
                any_ht = True
                break
        assert any_ht, "No big-leagues match exposes all 3 HT markets"


# ---------- Accuracy tracker — HT evaluation --------------------------------

class TestAccuracyHT:
    def test_evaluate_ht_result_home(self):
        from accuracy_tracker import _evaluate_prediction
        m = {"market": "HT Result", "prediction": "Home"}
        assert _evaluate_prediction(m, 2, 1, ht_home=1, ht_away=0) is True
        assert _evaluate_prediction(m, 2, 1, ht_home=0, ht_away=1) is False
        assert _evaluate_prediction(m, 2, 1, ht_home=None, ht_away=None) is None

    def test_evaluate_ht_ou_05(self):
        from accuracy_tracker import _evaluate_prediction
        m = {"market": "HT O/U 0.5", "prediction": "Over 0.5"}
        assert _evaluate_prediction(m, 0, 0, ht_home=1, ht_away=0) is True
        assert _evaluate_prediction(m, 0, 0, ht_home=0, ht_away=0) is False

    def test_evaluate_ht_btts(self):
        from accuracy_tracker import _evaluate_prediction
        m = {"market": "HT BTTS", "prediction": "Yes"}
        assert _evaluate_prediction(m, 0, 0, ht_home=1, ht_away=1) is True
        assert _evaluate_prediction(m, 0, 0, ht_home=1, ht_away=0) is False


# ---------- parlay_card ------------------------------------------------------

class TestParlayCard:
    def test_render_pending(self):
        from parlay_card import render_parlay_card
        bet = {
            "id": "b1",
            "status": "placed",
            "stake": 10,
            "selections": [
                {"home_team": "Real Madrid", "away_team": "Barcelona",
                 "market_label": "1X2", "pick": "Home", "odds": 1.85, "confidence": 67},
                {"home_team": "Arsenal", "away_team": "Chelsea",
                 "market_label": "BTTS", "pick": "Yes", "odds": 1.7, "confidence": 70},
            ],
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        png = render_parlay_card(bet, user_handle="tester@x.com")
        assert isinstance(png, (bytes, bytearray))
        assert len(png) > 1000
        assert png[:8] == b"\x89PNG\r\n\x1a\n"

    def test_render_lost_raises(self):
        from parlay_card import render_parlay_card
        bet = {
            "id": "b2",
            "status": "placed",
            "stake": 10,
            "selections": [{"home_team": "A", "away_team": "B",
                            "market_label": "1X2", "pick": "Home", "odds": 1.5, "confidence": 60}],
            "settlement": {"verdict": "lost"},
        }
        with pytest.raises(ValueError):
            render_parlay_card(bet, user_handle="x")

    def test_render_lost_with_include_losses(self):
        from parlay_card import render_parlay_card
        bet = {
            "id": "b3",
            "status": "placed",
            "stake": 10,
            "selections": [{"home_team": "A", "away_team": "B",
                            "market_label": "1X2", "pick": "Home", "odds": 1.5, "confidence": 60}],
            "settlement": {"verdict": "lost"},
        }
        png = render_parlay_card(bet, user_handle="x", include_losses=True)
        assert png[:8] == b"\x89PNG\r\n\x1a\n"


# ---------- Betway market labels --------------------------------------------

class TestBetwayMarketLabels:
    def test_ht_keys_present(self):
        from betway_automation import BETWAY_MARKET_LABELS
        assert "HT O/U 0.5" in BETWAY_MARKET_LABELS
        assert "HT O/U 1.5" in BETWAY_MARKET_LABELS
        assert "HT Result" in BETWAY_MARKET_LABELS
        # Must include "Half Time Total Goals" alias
        assert any("Half Time Total Goals" in v for v in BETWAY_MARKET_LABELS["HT O/U 0.5"])


# ---------- Card / share / public endpoints (seed a bet directly in mongo) --

@pytest.fixture(scope="module")
def seeded_bet(me):
    """Seed a placed bet (and a lost bet) directly in MongoDB for the test user."""
    from motor.motor_asyncio import AsyncIOMotorClient
    mongo_url = os.environ.get("MONGO_URL", "mongodb://localhost:27017")
    db_name = os.environ.get("DB_NAME", "test_database")

    placed_id = str(uuid.uuid4())
    lost_id = str(uuid.uuid4())
    failed_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).isoformat()

    base_selections = [
        {"home_team": "Real Madrid", "away_team": "Barcelona",
         "market_label": "1X2", "pick": "Home", "odds": 1.85, "confidence": 67},
        {"home_team": "Arsenal", "away_team": "Chelsea",
         "market_label": "BTTS", "pick": "Yes", "odds": 1.7, "confidence": 70},
        {"home_team": "PSG", "away_team": "Lyon",
         "market_label": "HT Result", "pick": "Home", "odds": 2.1, "confidence": 58},
    ]

    docs = [
        {"id": placed_id, "user_id": me["id"], "status": "placed", "stake": 10.0,
         "bet_type": "accumulator", "selections": base_selections,
         "stage": "done", "message": "ok", "screenshot_b64": "",
         "created_at": now, "updated_at": now},
        {"id": lost_id, "user_id": me["id"], "status": "placed", "stake": 5.0,
         "bet_type": "accumulator", "selections": base_selections,
         "settlement": {"verdict": "lost", "payout": 0},
         "stage": "done", "message": "ok", "screenshot_b64": "",
         "created_at": now, "updated_at": now},
        {"id": failed_id, "user_id": me["id"], "status": "failed", "stake": 5.0,
         "bet_type": "accumulator", "selections": base_selections,
         "stage": "open_login", "message": "geo-fenced", "screenshot_b64": "",
         "created_at": now, "updated_at": now},
    ]

    async def _seed():
        c = AsyncIOMotorClient(mongo_url)
        try:
            await c[db_name].betway_bets.insert_many(docs)
        finally:
            c.close()

    async def _cleanup():
        c = AsyncIOMotorClient(mongo_url)
        try:
            await c[db_name].betway_bets.delete_many(
                {"id": {"$in": [placed_id, lost_id, failed_id]}}
            )
        finally:
            c.close()

    asyncio.run(_seed())
    yield {"placed": placed_id, "lost": lost_id, "failed": failed_id}
    asyncio.run(_cleanup())


class TestShareCardEndpoints:
    def test_card_png_placed_returns_image(self, auth_http, seeded_bet):
        r = auth_http.get(f"{API}/betway/parlay/{seeded_bet['placed']}/card.png", timeout=30)
        assert r.status_code == 200, r.text[:300]
        assert r.headers.get("content-type", "").startswith("image/png")
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert len(r.content) > 1000

    def test_card_png_lost_returns_410(self, auth_http, seeded_bet):
        r = auth_http.get(f"{API}/betway/parlay/{seeded_bet['lost']}/card.png", timeout=30)
        assert r.status_code == 410, f"expected 410, got {r.status_code}: {r.text[:200]}"

    def test_card_png_failed_returns_409(self, auth_http, seeded_bet):
        r = auth_http.get(f"{API}/betway/parlay/{seeded_bet['failed']}/card.png", timeout=30)
        assert r.status_code == 409

    def test_card_png_requires_auth(self, http, seeded_bet):
        r = http.get(f"{API}/betway/parlay/{seeded_bet['placed']}/card.png", timeout=30)
        assert r.status_code in (401, 403)

    def test_share_links(self, auth_http, seeded_bet):
        r = auth_http.get(f"{API}/betway/parlay/{seeded_bet['placed']}/share", timeout=30)
        assert r.status_code == 200, r.text[:300]
        data = r.json()
        assert "headline" in data
        assert "links" in data
        for k in ("whatsapp", "telegram", "twitter", "facebook"):
            assert k in data["links"], f"missing share link {k}"
            url = data["links"][k]
            assert url.startswith("http"), f"{k} not URL: {url}"
        # Verify URL-encoding (must not contain raw spaces or unencoded emoji raw bytes is fine)
        wa = data["links"]["whatsapp"]
        assert " " not in wa.split("text=", 1)[1] if "text=" in wa else True

    def test_share_lost_returns_410(self, auth_http, seeded_bet):
        r = auth_http.get(f"{API}/betway/parlay/{seeded_bet['lost']}/share", timeout=30)
        assert r.status_code == 410

    def test_public_card_no_auth(self, http, seeded_bet):
        r = http.get(f"{API}/betway/public/card/{seeded_bet['placed']}.png", timeout=30)
        assert r.status_code == 200, r.text[:300]
        assert r.headers.get("content-type", "").startswith("image/png")
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"

    def test_public_card_lost_404(self, http, seeded_bet):
        r = http.get(f"{API}/betway/public/card/{seeded_bet['lost']}.png", timeout=30)
        assert r.status_code == 404

    def test_public_card_failed_404(self, http, seeded_bet):
        r = http.get(f"{API}/betway/public/card/{seeded_bet['failed']}.png", timeout=30)
        assert r.status_code == 404

    def test_public_card_unknown_404(self, http):
        r = http.get(f"{API}/betway/public/card/{uuid.uuid4()}.png", timeout=30)
        assert r.status_code == 404


# ---------- Regression -------------------------------------------------------

class TestRegression:
    def test_root(self, http):
        r = http.get(f"{API}/", timeout=15)
        assert r.status_code == 200

    def test_top15_shape(self, http):
        r = http.get(f"{API}/predictions/top15?day=today", timeout=60)
        assert r.status_code == 200
        data = r.json()
        preds = data.get("predictions") if isinstance(data, dict) else data
        if preds:
            assert "match" in preds[0]
            assert "top_predictions" in preds[0]

    def test_accuracy_summary(self, http):
        r = http.get(f"{API}/accuracy/summary", timeout=30)
        assert r.status_code == 200, r.text[:300]
        # Should not crash, returns JSON
        r.json()

    def test_betway_account_unlinked(self, auth_http):
        r = auth_http.get(f"{API}/betway/account", timeout=15)
        assert r.status_code == 200
        data = r.json()
        assert "linked" in data
        assert isinstance(data["linked"], bool)
