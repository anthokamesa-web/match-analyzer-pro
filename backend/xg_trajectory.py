"""
xG Trajectory — "Due / Lucky" signal (Iter 72)

For each team, look at the last N finished fixtures and compute
`xg_diff = goals_scored - expected_goals`.

* `xg_diff <= -1.5` → team is **DUE** (under-scoring their chances —
  positive regression incoming → boost Over/BTTS).
* `xg_diff >= +1.5` → team is **LUCKY** (over-scoring their chances —
  negative regression incoming → fade Win-side picks).

Sharp-bettor-grade signal that retail bettors rarely see.

API-Sports cost:
- 1 call to `/fixtures?team=ID&last=N` (gets recent fixture ids).
- N calls to `/fixtures/statistics?fixture=ID` (gets xG per side).
We cache the team-level result for 24h so a fixture compile that touches
40 teams costs 40 + 200 = 240 calls once a day.

Public API:
- `get_team_trajectory(db, api_key, team_id) -> dict|None`
- `get_match_trajectory_signals(db, api_key, home_id, away_id) -> dict`
- `apply_xg_signal_to_markets(pred, signals, home_name, away_name)`
"""

import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"
LOOKBACK_FIXTURES = 5
DUE_THRESHOLD = -1.5
LUCKY_THRESHOLD = 1.5
CACHE_TTL_HOURS = 24

# In-memory cache to avoid hitting API-Sports more than once per day per team
# even if the DB cache misses.
_MEM_CACHE: Dict[int, tuple] = {}
_MEM_TTL_S = CACHE_TTL_HOURS * 3600


def _fetch_recent_fixtures(api_key: str, team_id: int, last: int = LOOKBACK_FIXTURES):
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"team": team_id, "last": last},
            timeout=15,
        )
        if r.status_code != 200:
            return []
        body = r.json()
        if body.get("errors"):
            logger.debug(f"xg_trajectory recent fixtures errors: {body['errors']}")
            return []
        return body.get("response") or []
    except Exception as e:
        logger.warning(f"xg_trajectory recent fixtures fetch failed: {e}")
        return []


def _fetch_xg_for_fixture(api_key: str, fixture_id: int):
    """Returns {team_id: xg_value} for the two teams of a fixture."""
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/statistics",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return {}
        body = r.json()
        out: Dict[int, float] = {}
        for tb in body.get("response") or []:
            tid = (tb.get("team") or {}).get("id")
            if tid is None:
                continue
            for s in tb.get("statistics") or []:
                t = (s.get("type") or "").lower()
                if t == "expected_goals" or t == "expected goals":
                    v = s.get("value")
                    try:
                        out[int(tid)] = float(v) if v is not None else 0.0
                    except Exception:
                        out[int(tid)] = 0.0
                    break
        return out
    except Exception as e:
        logger.debug(f"xg_trajectory stats fetch failed: {e}")
        return {}


async def get_team_trajectory(db, api_key: str, team_id: int) -> Optional[Dict]:
    """Return {team_id, samples, goals, xg, xg_diff, signal: DUE|LUCKY|NEUTRAL,
    fixtures: [{id, date, goals, xg}]} for the team, or None on failure."""
    if not team_id or not api_key:
        return None

    # In-mem cache
    hit = _MEM_CACHE.get(int(team_id))
    if hit and (time.monotonic() - hit[0]) < _MEM_TTL_S:
        return hit[1]

    # DB cache
    cached = await db.team_xg_trajectory.find_one({"team_id": int(team_id)}, {"_id": 0})
    if cached:
        try:
            ts = datetime.fromisoformat(str(cached.get("computed_at", "")))
            if datetime.now(timezone.utc) - ts < timedelta(hours=CACHE_TTL_HOURS):
                _MEM_CACHE[int(team_id)] = (time.monotonic(), cached)
                return cached
        except Exception:
            pass

    fixtures = _fetch_recent_fixtures(api_key, team_id, LOOKBACK_FIXTURES)
    if not fixtures:
        return None

    samples = 0
    total_goals = 0.0
    total_xg = 0.0
    rows = []
    for fx in fixtures:
        try:
            status = (fx.get("fixture", {}).get("status") or {}).get("short")
            if status not in ("FT", "AET", "PEN"):
                continue
            fid = fx["fixture"]["id"]
            home_id = (fx.get("teams", {}).get("home") or {}).get("id")
            home_g = (fx.get("goals") or {}).get("home") or 0
            away_g = (fx.get("goals") or {}).get("away") or 0
            is_home = (home_id == team_id)
            goals_for = home_g if is_home else away_g

            xg_map = _fetch_xg_for_fixture(api_key, fid)
            if int(team_id) not in xg_map:
                continue
            xg = xg_map[int(team_id)]
            total_goals += float(goals_for)
            total_xg += float(xg)
            samples += 1
            rows.append({
                "fixture_id": fid,
                "date": fx.get("fixture", {}).get("date"),
                "goals_for": float(goals_for),
                "xg": float(xg),
                "xg_diff": round(float(goals_for) - float(xg), 2),
                "is_home": is_home,
            })
        except Exception as e:
            logger.debug(f"xg_trajectory row skipped: {e}")
            continue

    if samples < 3:
        # Not enough finished fixtures with xG data — don't emit a signal.
        signal = "NEUTRAL"
    else:
        diff = total_goals - total_xg
        if diff <= DUE_THRESHOLD * (samples / LOOKBACK_FIXTURES):
            signal = "DUE"
        elif diff >= LUCKY_THRESHOLD * (samples / LOOKBACK_FIXTURES):
            signal = "LUCKY"
        else:
            signal = "NEUTRAL"

    payload = {
        "team_id": int(team_id),
        "samples": samples,
        "goals": round(total_goals, 2),
        "xg": round(total_xg, 2),
        "xg_diff": round(total_goals - total_xg, 2),
        "signal": signal,
        "fixtures": rows,
        "computed_at": datetime.now(timezone.utc).isoformat(),
    }

    await db.team_xg_trajectory.update_one(
        {"team_id": int(team_id)},
        {"$set": payload},
        upsert=True,
    )
    _MEM_CACHE[int(team_id)] = (time.monotonic(), payload)
    return payload


async def get_match_trajectory_signals(
    db, api_key: str, home_id: int, away_id: int
) -> Dict[str, Optional[Dict]]:
    """Convenience wrapper — fetch trajectories for both teams of a match."""
    home = await get_team_trajectory(db, api_key, home_id) if home_id else None
    away = await get_team_trajectory(db, api_key, away_id) if away_id else None
    return {"home": home, "away": away}


def apply_xg_signal_to_markets(
    pred: Dict, signals: Dict, home_name: str = "", away_name: str = ""
) -> None:
    """In-place adjust a prediction's market confidences based on the
    Due/Lucky signal of each team.

    Adjustments (conservative — these signals add edge but also noise):
    * **DUE** team's Over/BTTS → +4pp confidence (regression to xG = more goals).
    * **LUCKY** team's Win/DC/DNB → −4pp confidence (likely to underperform).
    * Append rationale tag so the user understands the lever.
    """
    home_sig = (signals.get("home") or {}).get("signal")
    away_sig = (signals.get("away") or {}).get("signal")
    # Always expose the trajectory metadata for transparency, even when
    # both signals are NEUTRAL (or unavailable).
    pred["xg_trajectory"] = {
        "home": home_sig,
        "away": away_sig,
        "home_xg_diff": (signals.get("home") or {}).get("xg_diff"),
        "away_xg_diff": (signals.get("away") or {}).get("xg_diff"),
        "home_samples": (signals.get("home") or {}).get("samples"),
        "away_samples": (signals.get("away") or {}).get("samples"),
    }
    if home_sig in (None, "NEUTRAL") and away_sig in (None, "NEUTRAL"):
        return

    any_due = home_sig == "DUE" or away_sig == "DUE"
    any_lucky_home = home_sig == "LUCKY"
    any_lucky_away = away_sig == "LUCKY"

    markets = pred.get("markets") or []
    for m in markets:
        mt = (m.get("market_type") or "")
        ptxt = (m.get("prediction") or "")
        ptxt_l = ptxt.lower()
        old = float(m.get("confidence") or 50)
        delta = 0.0
        tag = ""

        # 1. Goals-side boost when either team is DUE.
        is_goals_market = (
            ("Over/Under" in mt or "BTTS" in mt or "Both Teams to Score" in mt or "HT O/U" in mt)
        )
        if any_due and is_goals_market:
            # Boost only the "Yes/Over" leg, fade the "No/Under" leg.
            if "over" in ptxt_l or "yes" in ptxt_l:
                delta += 4.0
                tag = "🎯 Due"
            elif "under" in ptxt_l or "no" in ptxt_l:
                delta -= 2.0
                tag = "🎯 Due (against)"

        # 2. Win-side fade when the favored team is LUCKY.
        is_result_market = any(k in mt for k in ("1X2", "Result", "Double Chance", "Draw No Bet", "DNB", "Asian Handicap"))
        if is_result_market:
            favours_home = (home_name and home_name in ptxt) or "home win" in ptxt_l or "home or" in ptxt_l or ptxt_l.startswith("home ")
            favours_away = (away_name and away_name in ptxt) or "away win" in ptxt_l or "away or" in ptxt_l or ptxt_l.startswith("away ")
            if any_lucky_home and favours_home:
                delta -= 4.0
                tag = "🎲 Lucky"
            elif any_lucky_away and favours_away:
                delta -= 4.0
                tag = "🎲 Lucky"

        if delta == 0:
            continue
        new = max(20.0, min(98.0, old + delta))
        if abs(new - old) < 0.5:
            continue
        m["confidence"] = round(new, 1)
        sign = "↑" if delta > 0 else "↓"
        note = f" · {tag} {sign}{abs(round(delta, 1))}pp"
        r = m.get("rationale") or ""
        if "Due" not in r and "Lucky" not in r:
            m["rationale"] = (r + note).strip(" ·")

    pred["xg_trajectory"] = {
        "home": home_sig,
        "away": away_sig,
        "home_xg_diff": (signals.get("home") or {}).get("xg_diff"),
        "away_xg_diff": (signals.get("away") or {}).get("xg_diff"),
        "home_samples": (signals.get("home") or {}).get("samples"),
        "away_samples": (signals.get("away") or {}).get("samples"),
        "applied": True,
    }
