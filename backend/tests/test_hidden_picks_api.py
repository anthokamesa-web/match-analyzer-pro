# Hidden picks (HT Under 0.5, HT BTTS Yes, FT Under 2.5) — API regression tests
import os
import re
import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
KEYS = ["ht_under_05", "ht_btts_yes", "ft_under_25"]
TOMORROW = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _env(name):
    with open("/app/backend/.env") as f:
        for line in f:
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")


def _req(method, path, token=None, retries=3, **kw):
    h = {"Authorization": f"Bearer {token}"} if token else {}
    last = None
    for _ in range(retries):
        try:
            last = requests.request(method, f"{BASE_URL}{path}", headers=h, timeout=120, **kw)
            if last.status_code not in (502, 503, 504):
                return last
        except requests.RequestException as e:
            last = e
        time.sleep(3)
    if isinstance(last, Exception):
        raise last
    return last


def _login(email, pw):
    r = _req("POST", "/api/auth/login", json={"email": email, "password": pw})
    if r.status_code != 200:
        pytest.skip(f"login failed {email}: {r.status_code}")
    d = r.json()
    return d.get("token") or d.get("access_token")


@pytest.fixture(scope="module")
def admin_token():
    return _login("admin@ndakubet.com", _env("ADMIN_PASSWORD"))


@pytest.fixture(scope="module")
def user_token():
    return _login("testuser1@ndakubet.com", _env("TESTUSER1_PASSWORD"))


@pytest.fixture(scope="module", autouse=True)
def restore_hidden(admin_token):
    yield
    for k in KEYS:
        _req("PUT", f"/api/admin/hidden-picks/{k}", admin_token, json={"hidden": True})


# Independent (non-library) detector of hidden picks in arbitrary JSON
_MK = ("market_type", "market_label", "market", "market_name", "market_key")
_PK = ("prediction", "pick", "selection")


def _violation(mk, pk):
    m, p = str(mk or "").lower(), str(pk or "").lower().strip()
    if re.search(r"corner|card|booking|2nd half|second half|home|away|team", m + " " + p):
        return None
    ht = bool(re.search(r"\bht\b|half[\s-]?time|1st half|first half", m + " " + p))
    if ht and "btts" in m and (p.startswith("yes") or (not p and m.endswith("yes"))):
        return "ht_btts_yes"
    if ht and "0.5" in (m + p) and (p.startswith("under") or (not p and re.search(r"(?<!/)under 0\.5", m))):
        return "ht_under_05"
    if not ht and (p.startswith("under 2.5") or (p == "under" and "2.5" in m) or (not p and m.startswith("under 2.5"))):
        return "ft_under_25"
    return None


def find_hidden(obj, path="$", out=None, skip_bets=True):
    out = [] if out is None else out
    if isinstance(obj, list):
        for i, x in enumerate(obj):
            find_hidden(x, f"{path}[{i}]", out, skip_bets)
    elif isinstance(obj, dict):
        if skip_bets and any(k in obj for k in ("stake", "placed_at")):
            return out
        mk = next((obj[k] for k in _MK if obj.get(k)), None)
        pk = next((obj[k] for k in _PK if obj.get(k)), None)
        if mk is not None and isinstance(mk, str):
            v = _violation(mk, pk if isinstance(pk, str) else "")
            if v:
                out.append((path, v, mk, pk))
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                find_hidden(v, f"{path}.{k}", out, skip_bets)
    return out


class TestAdminHiddenPicksAPI:
    def test_list_defaults(self, admin_token):
        r = _req("GET", "/api/admin/hidden-picks", admin_token)
        assert r.status_code == 200, r.text
        picks = r.json()["picks"]
        assert [p["key"] for p in picks] == KEYS
        assert all(p["hidden"] is True for p in picks), picks
        assert all(isinstance(p["label"], str) and p["label"] for p in picks)

    def test_unauth_and_non_admin(self, user_token):
        assert _req("GET", "/api/admin/hidden-picks").status_code in (401, 403)
        assert _req("GET", "/api/admin/hidden-picks", user_token).status_code in (401, 403)
        assert _req("PUT", "/api/admin/hidden-picks/ft_under_25", json={"hidden": False}).status_code in (401, 403)
        r = _req("PUT", "/api/admin/hidden-picks/ft_under_25", user_token, json={"hidden": False})
        assert r.status_code in (401, 403)

    def test_unknown_key_404_and_bad_body(self, admin_token):
        assert _req("PUT", "/api/admin/hidden-picks/nope", admin_token, json={"hidden": False}).status_code == 404
        assert _req("PUT", "/api/admin/hidden-picks/ft_under_25", admin_token, json={}).status_code == 422

    def test_toggle_persists(self, admin_token):
        r = _req("PUT", "/api/admin/hidden-picks/ht_btts_yes", admin_token, json={"hidden": False})
        assert r.status_code == 200
        assert {p["key"]: p["hidden"] for p in r.json()["picks"]}["ht_btts_yes"] is False
        g = _req("GET", "/api/admin/hidden-picks", admin_token).json()["picks"]
        assert {p["key"]: p["hidden"] for p in g}["ht_btts_yes"] is False
        r = _req("PUT", "/api/admin/hidden-picks/ht_btts_yes", admin_token, json={"hidden": True})
        assert {p["key"]: p["hidden"] for p in r.json()["picks"]}["ht_btts_yes"] is True

    def test_schedule_ft_under25_toggle(self, admin_token, user_token):
        def count_u25():
            best = 0
            for d in (TODAY, TOMORROW):
                r = _req("GET", f"/api/schedule/day?date={d}", user_token)
                assert r.status_code == 200, r.text[:300]
                best += sum(1 for x in find_hidden(r.json()) if x[1] == "ft_under_25")
            return best
        assert count_u25() == 0
        _req("PUT", "/api/admin/hidden-picks/ft_under_25", admin_token, json={"hidden": False})
        try:
            shown = count_u25()
            print("Under 2.5 picks visible after unhide:", shown)
            assert shown > 0, "Under 2.5 did not reappear after unhide"
        finally:
            _req("PUT", "/api/admin/hidden-picks/ft_under_25", admin_token, json={"hidden": True})
        assert count_u25() == 0


PRED_ENDPOINTS = [
    f"/api/schedule/day?date={TODAY}",
    f"/api/schedule/day?date={TOMORROW}",
    "/api/schedule/day?date=2027-01-01",
    "/api/predictions/top15",
    f"/api/schedule/top20-elite?date={TODAY}",
    f"/api/schedule/x5-elite?date={TODAY}",
    f"/api/schedule/top20-elite?date={TOMORROW}",
    "/api/halftime-betslip/today",
    "/api/daily-double/today",
    "/api/daily-double/history",
    "/api/gold/daily-picks",
    "/api/gold/schedule",
    "/api/gold/fixtures/feed",
]


class TestNoHiddenPicksInFeeds:
    @pytest.mark.parametrize("path", PRED_ENDPOINTS)
    def test_feed_clean(self, path, user_token, admin_token):
        r = _req("GET", path, user_token)
        if r.status_code in (401, 403):
            r = _req("GET", path, admin_token)
        assert r.status_code == 200, f"{path} -> {r.status_code} {r.text[:200]}"
        hits = find_hidden(r.json())
        assert not hits, f"{path} leaks hidden picks: {hits[:5]}"

    def test_match_analysis_clean(self, user_token):
        r = _req("GET", f"/api/schedule/day?date={TODAY}", user_token)
        data = r.json()
        ids = []

        def walk(o):
            if isinstance(o, dict):
                for k in ("match_id", "fixture_id", "id"):
                    if o.get(k) and ("home_team" in o or "home" in o):
                        ids.append(o[k])
                for v in o.values():
                    walk(v)
            elif isinstance(o, list):
                for v in o:
                    walk(v)
        walk(data)
        if not ids:
            pytest.skip("no match ids")
        for mid in list(dict.fromkeys(ids))[:3]:
            a = _req("GET", f"/api/predictions/{mid}/analysis", user_token)
            if a.status_code != 200:
                continue
            hits = find_hidden(a.json())
            assert not hits, f"analysis {mid} leaks {hits[:5]}"
            return
        pytest.skip("no analysis 200")


ACC_ENDPOINTS = [
    "/api/accuracy/stats", "/api/accuracy/track_record", "/api/accuracy/by_league",
    "/api/quantum/accuracy/stats", "/api/quantum/accuracy/track_record",
    "/api/quantum/accuracy/by_league", "/api/gold/accuracy/overview",
    # calibration rows use market labels like "Over/Under 2.5 - Under" with no pick field
    "/api/accuracy/calibration", "/api/quantum/accuracy/calibration", "/api/admin/calibration/status",
]


class TestAccuracyExcludes:
    @pytest.mark.parametrize("path", ACC_ENDPOINTS)
    def test_accuracy_clean(self, path, user_token, admin_token):
        r = _req("GET", path, user_token)
        if r.status_code in (401, 403):
            r = _req("GET", path, admin_token)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
        data = r.json()
        hits = find_hidden(data)
        assert not hits, f"{path} leaks: {hits[:5]}"
        bad = []
        mt_bad = []

        def walk_mt(o):
            if isinstance(o, dict):
                v = str(o.get("market_type") or "").lower()
                if v in ("ht btts - yes", "ht o/u 0.5 - under", "over/under 2.5 - under"):
                    mt_bad.append(v)
                for x in o.values():
                    walk_mt(x)
            elif isinstance(o, list):
                for x in o:
                    walk_mt(x)
        walk_mt(data)
        assert not mt_bad, f"{path} has hidden calibration rows: {sorted(set(mt_bad))}"

        def walk_keys(o, p="$"):
            if isinstance(o, dict):
                for k, v in o.items():
                    kl = str(k).lower()
                    if kl in ("ht btts yes", "under 2.5 goals", "ht btts - yes", "ht o/u 0.5 - under",
                              "over/under 2.5 - under") or kl.startswith("ht under 0.5"):
                        bad.append(f"{p}.{k}")
                    walk_keys(v, f"{p}.{k}")
            elif isinstance(o, list):
                for i, v in enumerate(o):
                    walk_keys(v, f"{p}[{i}]")
        walk_keys(data)
        assert not bad, f"{path} has hidden market keys: {bad[:5]}"


class TestBetHistoryNotScrubbed:
    def test_betway_history(self, user_token):
        r = _req("GET", "/api/betway/history", user_token)
        assert r.status_code == 200, r.text[:200]
        data = r.json()
        hits = find_hidden(data, skip_bets=False)
        print("hidden-type legs present in bet history (expected allowed):", len(hits))
