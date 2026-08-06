"""
Lineup Change Monitor — "Star Player Out" alert (Iter 72)

API-Sports publishes the starting XI roughly 60 minutes before kickoff.
For each matched team we compare the starting XI to the team's
**top scorer** (and **top assister**) from the season-stats table.
If the star is missing, we:

* Fade the team's Win-side picks by −5pp.
* Fade Over 2.5 by −3pp (one of the two attackers is gone).
* Boost the opponent's Double Chance by +2pp.

Returns a list of `lineup_alerts` so the UI can show a 🚨 badge.

API-Sports cost: 1 call per fixture for the lineup, plus the cached
season top-scorer table (already maintained by the daily team-stats
sync).  We cache the lineup result for 5 min — enough to cover repeated
prediction reads in the run-up to kickoff.
"""

import logging
import time
from typing import Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"
_CACHE: Dict[int, tuple] = {}
_CACHE_TTL_S = 300  # 5 minutes — lineups rarely change after publish

# Iter 110 — Hard cap so the per-fixture cache can't grow unbounded
# across days/months of running fixtures.  When we exceed this, the
# next cache write also runs a TTL sweep that drops anything older
# than `_CACHE_TTL_S`.  Cheap O(N) walk only fires every few hundred
# misses, and bounds memory at a few MB regardless of uptime.
_CACHE_MAX_ENTRIES = 500


def _evict_expired() -> None:
    now = time.monotonic()
    cutoff = now - _CACHE_TTL_S
    for k in [k for k, v in _CACHE.items() if v[0] < cutoff]:
        _CACHE.pop(k, None)
    # If we're still above the cap (everything still fresh), drop the
    # oldest entries until we're back under it.
    if len(_CACHE) > _CACHE_MAX_ENTRIES:
        for k, _ in sorted(_CACHE.items(), key=lambda kv: kv[1][0])[
            : len(_CACHE) - _CACHE_MAX_ENTRIES
        ]:
            _CACHE.pop(k, None)


def _cache_set(fixture_id: int, alerts: List[Dict]) -> None:
    if len(_CACHE) >= _CACHE_MAX_ENTRIES:
        _evict_expired()
    _CACHE[int(fixture_id)] = (time.monotonic(), alerts)


def _fetch_lineups(api_key: str, fixture_id: int) -> List[Dict]:
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/lineups",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return []
        body = r.json()
        if body.get("errors"):
            logger.debug(f"lineups errors: {body['errors']}")
            return []
        return body.get("response") or []
    except Exception as e:
        logger.debug(f"lineups fetch failed: {e}")
        return []


def _names_in_lineup(lineup_block: Dict) -> set:
    """Return the set of player names in starting XI + substitutes (we
    care about who STARTED — but a benched-out star is also a flag)."""
    starters: set = set()
    for entry in lineup_block.get("startXI") or []:
        p = entry.get("player") or {}
        name = (p.get("name") or "").strip()
        if name:
            starters.add(name.lower())
    return starters


def _fetch_team_top_players(api_key: str, team_id: int, season: int) -> Dict[str, Optional[Dict]]:
    """Fetch the team's top scorer + top assister via API-Sports `/players`.

    The endpoint is paginated (~20/page); we walk pages and reduce to the
    max-goals + max-assists player.  Costs ≤5 API calls per team and is
    invoked only when the lineup_alerts cache miss happens, so we don't
    burn quota on teams nobody is looking at.
    """
    if not (api_key and team_id and season):
        return {"top_scorer": None, "top_assister": None}
    try:
        best_scorer = None
        best_assister = None
        page = 1
        while page <= 5:
            r = requests.get(
                f"{API_BASE_URL}/players",
                headers={"x-apisports-key": api_key},
                params={"team": team_id, "season": season, "page": page},
                timeout=15,
            )
            if r.status_code != 200:
                break
            body = r.json()
            if body.get("errors"):
                break
            for entry in body.get("response") or []:
                player = entry.get("player") or {}
                # Sum stats across all `statistics` rows (a player may have
                # rows per competition the team played in).
                goals = 0
                assists = 0
                for st in entry.get("statistics") or []:
                    g = (st.get("goals") or {}).get("total") or 0
                    a = (st.get("goals") or {}).get("assists") or 0
                    try:
                        goals += int(g or 0)
                    except Exception:
                        pass
                    try:
                        assists += int(a or 0)
                    except Exception:
                        pass
                if goals > 0:
                    if best_scorer is None or goals > best_scorer["goals"]:
                        best_scorer = {"name": player.get("name"), "goals": goals}
                if assists > 0:
                    if best_assister is None or assists > best_assister["assists"]:
                        best_assister = {"name": player.get("name"), "assists": assists}
            paging = body.get("paging") or {}
            if page >= int(paging.get("total") or 1):
                break
            page += 1
        return {"top_scorer": best_scorer, "top_assister": best_assister}
    except Exception as e:
        logger.debug(f"top-players fetch failed for team {team_id}: {e}")
        return {"top_scorer": None, "top_assister": None}


async def _top_players_for_team(db, team_id: int, api_key: str = "") -> Dict[str, Optional[Dict]]:
    """DB-cached lookup → API fetch → DB cache write.  Cache key includes
    the season so a new season auto-refreshes."""
    if not team_id:
        return {"top_scorer": None, "top_assister": None}
    from datetime import datetime, timezone
    season = datetime.now(timezone.utc).year
    doc = await db.team_top_players.find_one(
        {"team_id": int(team_id), "season": season}, {"_id": 0}
    )
    if doc and (doc.get("top_scorer") or doc.get("top_assister")):
        return {"top_scorer": doc.get("top_scorer"), "top_assister": doc.get("top_assister")}
    if not api_key:
        return {"top_scorer": None, "top_assister": None}
    fetched = _fetch_team_top_players(api_key, team_id, season)
    if fetched.get("top_scorer") or fetched.get("top_assister"):
        await db.team_top_players.update_one(
            {"team_id": int(team_id), "season": season},
            {"$set": {
                "team_id": int(team_id),
                "season": season,
                "top_scorer": fetched.get("top_scorer"),
                "top_assister": fetched.get("top_assister"),
                "computed_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )
    return fetched


async def get_lineup_alerts(
    db, api_key: str, fixture_id: int, home_id: int, away_id: int
) -> List[Dict]:
    """Return list of `{team_id, team_side, missing_players: [{name,role}]}`.

    Empty list when:
      - lineups not yet published (typical >2h before kickoff),
      - no top-player data cached for the team.
    """
    if not api_key or not fixture_id:
        return []
    hit = _CACHE.get(int(fixture_id))
    if hit and (time.monotonic() - hit[0]) < _CACHE_TTL_S:
        return hit[1]

    lineups = _fetch_lineups(api_key, fixture_id)
    alerts: List[Dict] = []
    if not lineups:
        _cache_set(fixture_id, alerts)
        return alerts

    for lb in lineups:
        team = lb.get("team") or {}
        tid = team.get("id")
        side = "home" if tid == home_id else ("away" if tid == away_id else None)
        if side is None:
            continue
        starters = _names_in_lineup(lb)
        if not starters:
            continue
        tops = await _top_players_for_team(db, tid, api_key=api_key)
        missing: List[Dict] = []
        ts = tops.get("top_scorer") or {}
        ta = tops.get("top_assister") or {}
        if ts and ts.get("name"):
            if ts["name"].strip().lower() not in starters:
                missing.append({"name": ts["name"], "role": "top_scorer", "stat": ts.get("goals")})
        if ta and ta.get("name") and (not ts or ts.get("name") != ta.get("name")):
            if ta["name"].strip().lower() not in starters:
                missing.append({"name": ta["name"], "role": "top_assister", "stat": ta.get("assists")})
        if missing:
            alerts.append({
                "team_id": int(tid),
                "team_side": side,
                "team_name": team.get("name"),
                "missing_players": missing,
            })

    _cache_set(fixture_id, alerts)
    return alerts


def apply_lineup_alerts_to_markets(
    pred: Dict,
    alerts: List[Dict],
    home_name: str = "",
    away_name: str = "",
) -> None:
    """In-place fade picks based on which side has a star player out.

    Iter 94 — tiered injury weighting (was binary -5pp / -3pp / +2pp).
    Magnitude now scales with the missing player's stat tier:
      - Top scorer with ≥20 goals  → -7pp on Win-side picks (massive)
      - Top scorer with 10-19 goals → -5pp (moderate, was the only tier)
      - Top scorer with <10 goals   → -3pp (modest)
      - Top assister with ≥10 assists → -4pp
      - Top assister with 5-9 assists → -3pp
      - Top assister with <5 assists  → -2pp
    Multiple missing stars compound (capped at -10pp/side total).
    Opponent's Double Chance gets +50% of the magnitude (max +4pp).
    Over 2.5 fades by 60% of the magnitude (max -5pp).
    """
    if not alerts:
        return

    def _impact_for_player(missing: Dict) -> float:
        role = missing.get("role") or ""
        stat = missing.get("stat") or 0
        try:
            s = int(stat or 0)
        except Exception:
            s = 0
        if role == "top_scorer":
            if s >= 20:
                return 7.0
            if s >= 10:
                return 5.0
            return 3.0 if s > 0 else 2.0
        if role == "top_assister":
            if s >= 10:
                return 4.0
            if s >= 5:
                return 3.0
            return 2.0 if s > 0 else 1.5
        return 2.0

    # Compute per-side total impact (capped at 10pp).
    side_impact: Dict[str, float] = {"home": 0.0, "away": 0.0}
    side_top_player: Dict[str, str] = {"home": "", "away": ""}
    for a in alerts:
        side = a.get("team_side")
        if side not in side_impact:
            continue
        for mp in a.get("missing_players") or []:
            side_impact[side] = min(10.0, side_impact[side] + _impact_for_player(mp))
            if not side_top_player[side]:
                side_top_player[side] = mp.get("name") or ""

    home_imp = side_impact["home"]
    away_imp = side_impact["away"]

    markets = pred.get("markets") or []
    for m in markets:
        mt = (m.get("market_type") or "")
        ptxt = (m.get("prediction") or "")
        ptxt_l = ptxt.lower()
        old = float(m.get("confidence") or 50)
        delta = 0.0
        tag = ""

        favours_home = (home_name and home_name in ptxt) or "home win" in ptxt_l or "home or" in ptxt_l or ptxt_l.startswith("home ")
        favours_away = (away_name and away_name in ptxt) or "away win" in ptxt_l or "away or" in ptxt_l or ptxt_l.startswith("away ")
        is_result = any(k in mt for k in ("1X2", "Result", "Double Chance", "Draw No Bet", "DNB", "Asian Handicap"))
        is_over_25 = "Over/Under 2.5" in mt and "over" in ptxt_l
        is_dc = "Double Chance" in mt

        if is_result:
            if home_imp > 0 and favours_home:
                delta -= home_imp
                tag = "🚨 Lineup"
            elif away_imp > 0 and favours_away:
                delta -= away_imp
                tag = "🚨 Lineup"
            elif is_dc and home_imp > 0 and favours_away:
                # Opponent of injured side gets a smaller boost on DC
                delta += min(4.0, home_imp * 0.5)
                tag = "🚨 Opp lineup"
            elif is_dc and away_imp > 0 and favours_home:
                delta += min(4.0, away_imp * 0.5)
                tag = "🚨 Opp lineup"
        if is_over_25 and (home_imp > 0 or away_imp > 0):
            # Over 2.5 fades when key attackers are out (regardless of side)
            total_imp = max(home_imp, away_imp)
            delta -= min(5.0, total_imp * 0.6)
            tag = "🚨 Lineup"

        if delta == 0:
            continue
        new = max(20.0, min(98.0, old + delta))
        if abs(new - old) < 0.5:
            continue
        m["confidence"] = round(new, 1)
        sign = "↑" if delta > 0 else "↓"
        note = f" · {tag} {sign}{abs(round(delta, 1))}pp"
        r = m.get("rationale") or ""
        if "Lineup" not in r:
            m["rationale"] = (r + note).strip(" ·")

    pred["lineup_alerts"] = alerts
