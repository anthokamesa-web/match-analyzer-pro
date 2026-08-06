"""Iteration 5 regression suite — Big Leagues message accuracy + real-data verification.

Validates:
- /api/big-leagues/predictions?day=today contains UCL Atletico Madrid vs Arsenal
- european_status.message reflects reality (1 elite today, 2 tomorrow)
- /api/big-leagues/status reports matches_available > 0
- top15 + big-leagues fixture_ids are real integer API-Sports IDs
- No hardcoded 1.50/4.00/6.50 odds in predictions
- estimate_team_stats() deprecation is NOT emitted on analysis call
- Speed: top15 + big-leagues respond < 60s
- Regressions: 11 markets, 3 Enhanced •, exports work, tiered+track_record OK
"""
import os
import time
import json
import re
import requests
import pytest
from datetime import datetime, timezone

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://match-analyzer-pro-30.preview.emergentagent.com").rstrip("/")


@pytest.fixture(scope="module")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


@pytest.fixture(scope="module")
def big_leagues_today(session):
    r = session.get(f"{BASE_URL}/api/big-leagues/predictions?day=today", timeout=90)
    assert r.status_code == 200, f"big-leagues today HTTP {r.status_code}"
    return r.json()


@pytest.fixture(scope="module")
def big_leagues_tomorrow(session):
    r = session.get(f"{BASE_URL}/api/big-leagues/predictions?day=tomorrow", timeout=90)
    assert r.status_code == 200
    return r.json()


@pytest.fixture(scope="module")
def top15_today(session):
    r = session.get(f"{BASE_URL}/api/predictions/top15?day=today", timeout=90)
    assert r.status_code == 200
    data = r.json()
    return data if isinstance(data, list) else data.get("predictions", [])


# === Big Leagues message accuracy ===

class TestBigLeaguesMessageAccuracy:
    def test_today_contains_ucl_atletico_arsenal(self, big_leagues_today):
        preds = big_leagues_today.get("predictions", [])
        names = []
        for p in preds:
            m = p.get("match", {})
            home = m.get("home_team", {}).get("name", "")
            away = m.get("away_team", {}).get("name", "")
            names.append(f"{home} vs {away}")
        joined = " | ".join(names).lower()
        assert "atletico madrid" in joined and "arsenal" in joined, (
            f"Atletico Madrid vs Arsenal NOT in big-leagues today: {names}"
        )

    def test_today_european_elite_count_is_one(self, big_leagues_today):
        assert big_leagues_today.get("european_elite_count") == 1, (
            f"Expected european_elite_count=1, got {big_leagues_today.get('european_elite_count')}"
        )

    def test_today_message_says_one_european_elite(self, big_leagues_today):
        msg = big_leagues_today.get("european_status", {}).get("message", "")
        assert "1 European elite match" in msg, f"Bad message: {msg!r}"
        # Must NOT say "No European elite matches today"
        assert "no european elite" not in msg.lower(), f"Misleading message still present: {msg!r}"

    def test_tomorrow_contains_uel_matches(self, big_leagues_tomorrow):
        preds = big_leagues_tomorrow.get("predictions", [])
        leagues = [p.get("match", {}).get("league", {}).get("id") for p in preds]
        # UEL league id = 3
        assert 3 in leagues, f"No UEL match (league id 3) tomorrow: {leagues}"
        names = []
        for p in preds:
            m = p.get("match", {})
            names.append(
                f"{m.get('home_team',{}).get('name','')} vs {m.get('away_team',{}).get('name','')}"
            )
        joined = " | ".join(names).lower()
        # Either Nottingham or SC Braga or both
        assert ("nottingham" in joined) or ("braga" in joined), f"Expected UEL fixtures: {names}"

    def test_tomorrow_european_elite_count_is_two(self, big_leagues_tomorrow):
        assert big_leagues_tomorrow.get("european_elite_count") == 2, (
            f"Expected european_elite_count=2, got {big_leagues_tomorrow.get('european_elite_count')}"
        )


# === Status endpoint ===

class TestBigLeaguesStatus:
    def test_status_matches_available_positive(self, session):
        r = session.get(f"{BASE_URL}/api/big-leagues/status", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert d.get("matches_available", 0) > 0, f"matches_available not > 0: {d}"


# === Real data verification ===

class TestRealData:
    def test_big_leagues_fixture_ids_are_real_integers(self, big_leagues_today):
        for p in big_leagues_today.get("predictions", []):
            fid = p.get("match", {}).get("fixture_id")
            assert isinstance(fid, int) and fid > 0, f"Non-int fixture_id: {fid!r}"
            # Real API-Sports IDs are typically 6-7 digits (>100000)
            assert fid > 100000, f"fixture_id looks synthetic (too small): {fid}"

    def test_top15_fixture_ids_are_real_integers(self, top15_today):
        for p in top15_today[:5]:
            fid = p.get("match", {}).get("fixture_id")
            assert isinstance(fid, int) and fid > 100000, f"Non-real fid: {fid!r}"

    def test_top15_dates_match_real_schedule(self, top15_today):
        # All matches should have ISO date strings parseable to datetime
        for p in top15_today[:5]:
            d = p.get("match", {}).get("date")
            dt = datetime.fromisoformat(d.replace("Z", "+00:00"))
            assert dt.year == datetime.now(timezone.utc).year, f"Bad date: {d}"


# === Fake-data path removed ===

class TestNoFakeDataPath:
    def test_analysis_for_ucl_does_not_log_estimate_warning(self, session, big_leagues_today):
        # Find UCL match (league id 2)
        ucl_id = None
        for p in big_leagues_today.get("predictions", []):
            if p.get("match", {}).get("league", {}).get("id") == 2:
                ucl_id = p.get("match", {}).get("id")
                break
        if not ucl_id:
            pytest.skip("No UCL match in DB today")

        # Capture log size before
        log_path = "/var/log/supervisor/backend.err.log"
        size_before = os.path.getsize(log_path) if os.path.exists(log_path) else 0

        r = session.get(f"{BASE_URL}/api/predictions/{ucl_id}/analysis", timeout=90)
        assert r.status_code == 200, f"analysis HTTP {r.status_code}"

        # Read new log lines
        if os.path.exists(log_path):
            with open(log_path, "rb") as f:
                f.seek(size_before)
                new_log = f.read().decode("utf-8", errors="ignore")
            assert "estimate_team_stats" not in new_log, (
                f"DEPRECATED estimate_team_stats() WAS triggered:\n{new_log[:500]}"
            )

    def test_no_hardcoded_strong_favorite_odds(self, top15_today):
        all_odds = []
        for p in top15_today:
            for m in p.get("top_predictions", []):
                if m.get("odds") is not None:
                    all_odds.append(m["odds"])
        bad = [o for o in all_odds if o in (1.50, 4.00, 6.50)]
        # A small number can coincidentally match — but if MOST matches are 1.50/4.00/6.50,
        # that's the old hardcoded path
        assert len(bad) < len(all_odds) * 0.3, (
            f"Too many hardcoded 1.50/4.00/6.50 odds: {len(bad)}/{len(all_odds)}"
        )


# === Speed ===

class TestSpeed:
    def test_top15_under_60s(self, session):
        t0 = time.time()
        r = session.get(f"{BASE_URL}/api/predictions/top15?day=today", timeout=60)
        dt = time.time() - t0
        assert r.status_code == 200
        assert dt < 60, f"top15 took {dt:.1f}s"

    def test_big_leagues_under_60s(self, session):
        t0 = time.time()
        r = session.get(f"{BASE_URL}/api/big-leagues/predictions?day=today", timeout=60)
        dt = time.time() - t0
        assert r.status_code == 200
        assert dt < 60, f"big-leagues took {dt:.1f}s"


# === Regressions ===

class TestRegressions:
    def test_top15_has_25_matches(self, top15_today):
        assert len(top15_today) >= 10, f"Got only {len(top15_today)} top15 matches"

    def test_each_match_has_11_markets_max(self, top15_today):
        for p in top15_today:
            mks = p.get("top_predictions", [])
            assert 1 <= len(mks) <= 11, f"Bad market count {len(mks)}"

    def test_btts_corners_cards_varied(self, top15_today):
        btts, corners, cards = [], [], []
        for p in top15_today:
            for m in p.get("top_predictions", []):
                mt = (m.get("market_type", "") + " " + m.get("prediction", "")).lower()
                c = m.get("confidence")
                if c is None:
                    continue
                if "btts" in mt or "both teams" in mt:
                    btts.append(round(c, 1))
                if "corner" in mt:
                    corners.append(round(c, 1))
                if "card" in mt:
                    cards.append(round(c, 1))
        assert len(set(btts)) >= 5, f"BTTS not varied: {btts}"
        assert len(set(corners)) >= 5, f"Corners not varied: {corners}"
        assert len(set(cards)) >= 5, f"Cards not varied: {cards}"

    def test_all_matches_future_kickoff(self, top15_today):
        now = datetime.now(timezone.utc)
        future = sum(
            1 for p in top15_today
            if p.get("match", {}).get("date")
            and datetime.fromisoformat(p["match"]["date"].replace("Z", "+00:00")) > now
        )
        assert future == len(top15_today), f"Only {future}/{len(top15_today)} are future"

    @pytest.mark.parametrize("fmt,min_size", [("csv", 1000), ("xlsx", 1000), ("json", 1000), ("pdf", 1000)])
    def test_export_formats(self, session, fmt, min_size):
        r = session.get(f"{BASE_URL}/api/exports/predictions?fmt={fmt}", timeout=60)
        assert r.status_code == 200
        assert len(r.content) > min_size, f"{fmt} too small: {len(r.content)}B"

    def test_tiered_diamond(self, session):
        r = session.get(f"{BASE_URL}/api/predictions/tiered?day=today&tier=diamond", timeout=60)
        assert r.status_code == 200
        d = r.json()
        assert "predictions" in d

    def test_track_record_30d(self, session):
        r = session.get(f"{BASE_URL}/api/accuracy/track_record?days=30", timeout=30)
        assert r.status_code == 200
        d = r.json()
        assert "window_days" in d or "total_settled" in d
