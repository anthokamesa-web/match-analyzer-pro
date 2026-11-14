"""Iter 288 — Bet Slip idempotency, duplicate protection and queue-aware
progress persistence.

These tests hit the live FastAPI instance at ``REACT_APP_BACKEND_URL``
(same pattern as ``test_auth_betway.py``).  They avoid waiting for the
placement worker to reach a terminal status — Betway credentials are
fake — so the assertions focus on request/response shape plus the
new persisted fields on ``betway_bets``.
"""
import os
import uuid
import time
import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://match-analyzer-pro-30.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE_URL}/api"


def _auth_headers(token):
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _make_linked_user():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    email = f"TEST_iter288_{uuid.uuid4().hex[:10]}@ndakubet.com"
    r = s.post(
        f"{API}/auth/register",
        json={"email": email, "password": "strongpass123"},
        timeout=30,
    )
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    # Link a Betway account so parlay POSTs get past the pre-check.
    r2 = s.post(
        f"{API}/betway/account",
        headers=_auth_headers(token),
        json={"username": "iter288_user", "password": "iter288_pw"},
        timeout=20,
    )
    assert r2.status_code == 200
    return s, token


def _sel(home, away, pick="Home", market="Match Winner"):
    return {
        "home_team": home,
        "away_team": away,
        "market_label": market,
        "pick": pick,
        "odds": 1.8,
        "confidence": 70.0,
    }


class TestIter288Idempotency:
    @pytest.fixture(scope="class")
    def user(self):
        s, tok = _make_linked_user()
        return {"session": s, "token": tok}

    def _parlay(self, user, submission_id=None, **overrides):
        payload = {
            "stake": 1.0,
            "bet_type": "accumulator",
            "accepted_disclaimer": True,
            "selections": [_sel("Arsenal", "Chelsea"), _sel("Liverpool", "Man United")],
        }
        if submission_id is not None:
            payload["submission_id"] = submission_id
        payload.update(overrides)
        return user["session"].post(
            f"{API}/betway/parlay",
            headers=_auth_headers(user["token"]),
            json=payload,
            timeout=30,
        )

    # 1) First POST with a submission_id returns a brand-new bet_id
    #    and idempotent=False.  The GET then shows the new fields.
    def test_first_post_with_submission_id(self, user):
        sid = f"iter288-{uuid.uuid4().hex}"
        r = self._parlay(user, submission_id=sid)
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "pending"
        assert data["idempotent"] is False
        assert data["submission_id"] == sid
        bet_id = data["bet_id"]

        gr = user["session"].get(
            f"{API}/betway/parlay/{bet_id}",
            headers=_auth_headers(user["token"]),
            timeout=15,
        )
        assert gr.status_code == 200
        doc = gr.json()
        assert doc["submission_id"] == sid
        assert doc["require_all_legs"] is True  # default for Bet Slip
        assert "payload_hash" in doc and len(doc["payload_hash"]) == 64
        assert "progress" in doc and "phase" in doc["progress"]
        assert doc["stage"] in (
            "queued", "waiting_for_slot", "acquiring_slot", "starting",
        ) or doc["status"] in ("running", "placed", "failed", "uncertain")

    # 2) Second POST with the SAME submission_id and payload returns
    #    the original bet_id and idempotent=True — no new bet row.
    def test_retry_same_submission_returns_original(self, user):
        sid = f"iter288-{uuid.uuid4().hex}"
        r1 = self._parlay(user, submission_id=sid)
        assert r1.status_code == 200
        original_bet_id = r1.json()["bet_id"]

        r2 = self._parlay(user, submission_id=sid)
        assert r2.status_code == 200
        data2 = r2.json()
        assert data2["idempotent"] is True
        assert data2["bet_id"] == original_bet_id

        # Third hit → still the same original bet_id.
        r3 = self._parlay(user, submission_id=sid)
        assert r3.status_code == 200
        assert r3.json()["bet_id"] == original_bet_id
        assert r3.json()["idempotent"] is True

    # 3) Reusing the same submission_id with DIFFERENT selections
    #    must be rejected 409 (duplicate protection).
    def test_reuse_submission_with_different_payload_409(self, user):
        sid = f"iter288-{uuid.uuid4().hex}"
        r1 = self._parlay(user, submission_id=sid)
        assert r1.status_code == 200

        # Different selections → 409
        r2 = user["session"].post(
            f"{API}/betway/parlay",
            headers=_auth_headers(user["token"]),
            json={
                "stake": 1.0,
                "bet_type": "accumulator",
                "accepted_disclaimer": True,
                "submission_id": sid,
                "selections": [_sel("Totally", "Different")],
            },
            timeout=20,
        )
        assert r2.status_code == 409, r2.text
        assert "different" in r2.text.lower()

        # Different stake with same selections → 409
        r3 = user["session"].post(
            f"{API}/betway/parlay",
            headers=_auth_headers(user["token"]),
            json={
                "stake": 99.0,
                "bet_type": "accumulator",
                "accepted_disclaimer": True,
                "submission_id": sid,
                "selections": [
                    _sel("Arsenal", "Chelsea"),
                    _sel("Liverpool", "Man United"),
                ],
            },
            timeout=20,
        )
        assert r3.status_code == 409

    # 4) Without a submission_id → each POST creates a fresh bet_id
    #    (backward compatibility with older clients).
    def test_no_submission_id_creates_distinct_bets(self, user):
        r1 = self._parlay(user)
        r2 = self._parlay(user)
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json()["bet_id"] != r2.json()["bet_id"]
        assert r1.json()["idempotent"] is False
        assert r2.json()["idempotent"] is False

    # 4b) Concurrent POSTs with the SAME submission_id must resolve
    #     to a SINGLE bet_id — proves the unique index on
    #     (user_id, submission_id) is active.  Races the two POSTs
    #     from two sessions (same user) and asserts that both
    #     responses point at the same bet.
    def test_concurrent_retries_deduped_by_index(self, user):
        import concurrent.futures as _cf
        sid = f"iter288-race-{uuid.uuid4().hex}"
        payload = {
            "stake": 1.0,
            "bet_type": "accumulator",
            "accepted_disclaimer": True,
            "submission_id": sid,
            "selections": [_sel("Arsenal", "Chelsea")],
        }

        def _hit():
            s = requests.Session()
            s.headers.update({"Content-Type": "application/json"})
            r = s.post(
                f"{API}/betway/parlay",
                headers=_auth_headers(user["token"]),
                json=payload,
                timeout=30,
            )
            return r.status_code, r.json() if r.ok else r.text

        with _cf.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(lambda _: _hit(), range(4)))

        statuses = {r[0] for r in results}
        assert statuses.issubset({200}), f"unexpected statuses: {results}"
        bet_ids = {r[1]["bet_id"] for r in results if r[0] == 200}
        assert len(bet_ids) == 1, (
            f"concurrent retries created {len(bet_ids)} distinct bets: {bet_ids}"
        )

    # 5) The persisted bet doc exposes progress shape.
    def test_progress_field_shape(self, user):
        sid = f"iter288-{uuid.uuid4().hex}"
        r = self._parlay(user, submission_id=sid)
        bet_id = r.json()["bet_id"]
        # Give the background pinger ~1-2 s to flip stage out of "queued".
        time.sleep(2)
        gr = user["session"].get(
            f"{API}/betway/parlay/{bet_id}",
            headers=_auth_headers(user["token"]),
            timeout=15,
        )
        doc = gr.json()
        prog = doc.get("progress") or {}
        assert isinstance(prog, dict)
        assert "phase" in prog
        assert "detail" in prog
        # The phase must be a known value from the new queue-aware
        # worker (queue → slot → run) or already terminal.
        assert prog["phase"] in {
            "queued", "waiting_for_slot", "acquiring_slot", "starting",
            "login", "placing", "timeout", "worker_crash",
            "incomplete_slip", "placed", "failed", "unknown",
        } or doc.get("status") in {"placed", "failed", "uncertain"}


# ---------- Hash helper (pure) ---------------------------------------------

def test_canonical_hash_is_stable_and_order_sensitive():
    # Make sure FERNET_KEY is available when routes.betway_routes imports
    # security_utils (which validates it at module-load time).
    import os as _os
    from pathlib import Path as _Path
    if not _os.environ.get("FERNET_KEY"):
        env_path = _Path(__file__).resolve().parents[1] / ".env"
        if env_path.exists():
            for line in env_path.read_text().splitlines():
                line = line.strip()
                if "=" not in line or line.startswith("#"):
                    continue
                k, v = line.split("=", 1)
                _os.environ.setdefault(k.strip(), v.strip())
    from routes.betway_routes import _canonical_selection_hash

    sels = [
        type("S", (), {"model_dump": lambda self: {
            "match_id": "m1", "home_team": "A", "away_team": "B",
            "market_label": "Match Winner", "pick": "Home", "is_live": False,
        }})(),
        type("S", (), {"model_dump": lambda self: {
            "match_id": "m2", "home_team": "C", "away_team": "D",
            "market_label": "BTTS", "pick": "Yes", "is_live": False,
        }})(),
    ]
    h1 = _canonical_selection_hash(1.0, sels, "place", False)
    h2 = _canonical_selection_hash(1.0, sels, "place", False)
    assert h1 == h2 and len(h1) == 64

    # Swapping leg order changes the hash — order matters.
    h3 = _canonical_selection_hash(1.0, list(reversed(sels)), "place", False)
    assert h3 != h1

    # Different stake → different hash.
    h4 = _canonical_selection_hash(2.0, sels, "place", False)
    assert h4 != h1

    # Different action → different hash.
    h5 = _canonical_selection_hash(1.0, sels, "booking_code", False)
    assert h5 != h1
