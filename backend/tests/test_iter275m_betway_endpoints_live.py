"""Iter 275m — live-endpoint verification that the Betway league filter
is applied to the three remaining surfaces:

  1. GET /api/predictions/top15  (day = today / tomorrow / today-1)
  2. GET /api/weekend/big-slate
  3. GET /api/halftime-betslip/week-best

Zero non-Betway leaks are tolerated in any returned pick list.
"""
from __future__ import annotations

import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL")
if not BASE_URL:
    # Fallback to reading frontend/.env
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL"):
                    BASE_URL = line.split("=", 1)[1].strip()
                    break
    except Exception:
        pass
BASE_URL = (BASE_URL or "").rstrip("/")

from betway_league_filter import is_league_betway_eligible  # noqa: E402
import betway_league_filter as _blf  # noqa: E402


def _prime_extension_cache_once():
    """The endpoints use the DB-attached filter which honours the
    `betway_league_extensions` collection.  Mirror that state in this
    test process so `is_league_betway_eligible` calls match reality.
    """
    import asyncio
    from dotenv import load_dotenv
    load_dotenv("/app/backend/.env")
    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    if not mongo_url or not db_name:
        return
    from motor.motor_asyncio import AsyncIOMotorClient
    async def _load():
        client = AsyncIOMotorClient(mongo_url)
        _blf.attach_db(client[db_name])
        await _blf.refresh_extensions(force=True)
    asyncio.new_event_loop().run_until_complete(_load())


_prime_extension_cache_once()


def _extract_league(pick_or_pred):
    """Return (name, country) tuple, handling multiple response shapes."""
    m = pick_or_pred.get("match") or {}
    lg = m.get("league") or pick_or_pred.get("league") or {}
    if isinstance(lg, dict):
        return lg.get("name"), lg.get("country")
    # Flat shape (league / country at pick root)
    return pick_or_pred.get("league") or pick_or_pred.get("league_name"), \
           pick_or_pred.get("country") or pick_or_pred.get("league_country")


@pytest.fixture(scope="module")
def session():
    s = requests.Session()
    s.headers.update({"Content-Type": "application/json"})
    return s


# ─── /api/predictions/top15 ────────────────────────────────────────────

@pytest.mark.parametrize("day", ["today", "tomorrow", "today-1"])
def test_top15_predictions_all_betway_eligible(session, day):
    r = session.get(f"{BASE_URL}/api/predictions/top15", params={"day": day}, timeout=60)
    assert r.status_code == 200, f"status={r.status_code} body={r.text[:400]}"
    data = r.json()
    # response is likely {"predictions": [...]}  or the list itself
    preds = data.get("predictions") if isinstance(data, dict) else data
    assert preds is not None, f"no predictions key in response: keys={list(data.keys()) if isinstance(data, dict) else type(data)}"
    print(f"[top15 day={day}] returned {len(preds)} predictions")

    leaks = []
    for p in preds:
        name, country = _extract_league(p)
        if not is_league_betway_eligible(name, country):
            leaks.append((name, country))
    assert not leaks, f"Non-Betway leaks in top15 day={day}: {leaks[:10]}"


# ─── /api/weekend/big-slate ────────────────────────────────────────────

def test_weekend_big_slate_all_betway_eligible(session):
    r = session.get(f"{BASE_URL}/api/weekend/big-slate", timeout=60)
    assert r.status_code == 200, f"status={r.status_code} body={r.text[:400]}"
    data = r.json()
    picks = data.get("picks") or []
    fixtures_in_window = data.get("fixtures_in_window")
    print(f"[weekend/big-slate] picks={len(picks)} fixtures_in_window={fixtures_in_window}")

    leaks = []
    for p in picks:
        name, country = _extract_league(p)
        if not is_league_betway_eligible(name, country):
            leaks.append((name, country))
    assert not leaks, f"Non-Betway leaks in weekend/big-slate picks: {leaks[:10]}"

    # fixtures_in_window should be an integer (post-filter). Non-negative and >= len(picks).
    if fixtures_in_window is not None:
        assert isinstance(fixtures_in_window, int)
        assert fixtures_in_window >= 0


# ─── /api/halftime-betslip/week-best ───────────────────────────────────

def test_halftime_week_best_all_betway_eligible(session):
    r = session.get(f"{BASE_URL}/api/halftime-betslip/week-best", timeout=90)
    assert r.status_code == 200, f"status={r.status_code} body={r.text[:400]}"
    data = r.json()

    # Possible shapes: {"days":[{"date":..,"picks":[...]}]} or {"week":[...]}
    days = data.get("days") or data.get("week") or data.get("results") or []
    if not days and isinstance(data, dict) and "picks" in data:
        days = [data]

    print(f"[halftime/week-best] day-buckets={len(days)}; top-keys={list(data.keys()) if isinstance(data, dict) else type(data)}")

    leaks = []
    total_picks = 0
    for d in days:
        picks = (d.get("picks") if isinstance(d, dict) else None) or []
        total_picks += len(picks)
        for p in picks:
            name, country = _extract_league(p)
            if not is_league_betway_eligible(name, country):
                leaks.append((d.get("date"), name, country))

    print(f"[halftime/week-best] total picks scanned = {total_picks}")
    assert not leaks, f"Non-Betway leaks in halftime week-best: {leaks[:10]}"
