"""
match_enrichment.py — Iter 108

Single place to source REAL head-to-head + recent-form payloads for the
match details page.  Replaces the stub `analyze_h2h_deep` and the
zero-init `analyze_deep_team_form` blocks in `server.py`.

Data source: API-Sports (RapidAPI) — already linked via
`team_statistics.TeamStatisticsAnalyzer`.

All fetches are wrapped in `db.match_enrichment_cache` with a 6-hour
TTL so we don't bombard RapidAPI on every page load.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

CACHE_TTL_HOURS = 6


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _form_letters(matches: List[Dict], team_id: int) -> str:
    """Convert a list of fixtures (most-recent-first) into a 'WLDWW'-style
    string from this team's perspective."""
    out = []
    for m in matches:
        fx = m.get("fixture", {}) or {}
        teams = m.get("teams", {}) or {}
        goals = m.get("goals", {}) or {}
        if fx.get("status", {}).get("short") not in ("FT", "AET", "PEN"):
            continue
        is_home = teams.get("home", {}).get("id") == team_id
        h, a = goals.get("home"), goals.get("away")
        if h is None or a is None:
            continue
        if h == a:
            out.append("D")
        elif (is_home and h > a) or (not is_home and a > h):
            out.append("W")
        else:
            out.append("L")
        if len(out) >= 5:
            break
    return "".join(out)


def _summarise_form(matches: List[Dict], team_id: int) -> Dict[str, Any]:
    wins = draws = losses = 0
    gs = gc = clean = 0
    last5 = []
    for m in matches:
        fx = m.get("fixture", {}) or {}
        teams = m.get("teams", {}) or {}
        goals = m.get("goals", {}) or {}
        if fx.get("status", {}).get("short") not in ("FT", "AET", "PEN"):
            continue
        is_home = teams.get("home", {}).get("id") == team_id
        h = goals.get("home") or 0
        a = goals.get("away") or 0
        my, opp = (h, a) if is_home else (a, h)
        gs += my
        gc += opp
        if opp == 0:
            clean += 1
        if my == opp:
            draws += 1
            res = "D"
        elif my > opp:
            wins += 1
            res = "W"
        else:
            losses += 1
            res = "L"
        if len(last5) < 5:
            opp_team = (teams.get("away") if is_home else teams.get("home")) or {}
            last5.append(
                {
                    "result": res,
                    "score": f"{my}-{opp}",
                    "opponent": opp_team.get("name", ""),
                    "is_home": is_home,
                    "date": fx.get("date", "")[:10],
                }
            )
        if len(last5) >= 5 and (wins + draws + losses) >= 10:
            break
    played = wins + draws + losses
    return {
        "form_string": _form_letters(matches, team_id),
        "last5": last5,
        "wins": wins,
        "draws": draws,
        "losses": losses,
        "played": played,
        # Iter 110 — Frontend MatchDetailsPage reads these as
        # `goals_scored` / `goals_conceded` (without the `_total` suffix).
        # Keep both keys so legacy consumers don't break.
        "goals_scored": gs,
        "goals_conceded": gc,
        "goals_scored_total": gs,
        "goals_conceded_total": gc,
        "avg_goals_scored": round(gs / played, 2) if played else 0.0,
        "avg_goals_conceded": round(gc / played, 2) if played else 0.0,
        "clean_sheets": clean,
        "points": wins * 3 + draws,
    }


async def _cached_lookup(db, key: str) -> Optional[Dict[str, Any]]:
    doc = await db.match_enrichment_cache.find_one({"key": key}, {"_id": 0})
    if not doc:
        return None
    try:
        cached_at = datetime.fromisoformat(doc.get("cached_at", ""))
    except Exception:
        return None
    if _now() - cached_at > timedelta(hours=CACHE_TTL_HOURS):
        return None
    return doc.get("payload")


async def _cached_store(db, key: str, payload: Dict[str, Any]) -> None:
    await db.match_enrichment_cache.update_one(
        {"key": key},
        {"$set": {"key": key, "payload": payload, "cached_at": _now().isoformat()}},
        upsert=True,
    )


async def fetch_real_h2h(db, home_id: int, away_id: int) -> Dict[str, Any]:
    """REAL head-to-head from API-Sports `/fixtures/headtohead`.
    Falls back to a clearly-labelled empty payload (no fake numbers)
    when the upstream returns nothing.  Cached 6 h."""
    if not home_id or not away_id:
        return {"available": False, "reason": "missing-team-ids"}
    # v2: enriched H2H shape (avg_total_goals, btts_pct, over_2_5_pct,
    # last_meetings) — Iter 110 fix.
    key = f"h2h:{home_id}:{away_id}:v2"
    cached = await _cached_lookup(db, key)
    if cached is not None:
        return cached

    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    if not api_key:
        return {"available": False, "reason": "no-api-key"}

    try:
        from team_statistics import TeamStatisticsAnalyzer
        tsa = TeamStatisticsAnalyzer(api_key)
        stats = await asyncio.to_thread(tsa.get_head_to_head, home_id, away_id, 10)
        # Re-shape to match what MatchDetailsPage expects.
        payload = {
            "available": True,
            "matches_played": stats.get("matches_played", 0),
            "home_wins": stats.get("home_wins", 0),
            "draws": stats.get("draws", 0),
            "away_wins": stats.get("away_wins", 0),
            "avg_goals": stats.get("avg_total_goals", 0.0),
            "btts_rate": stats.get("btts_pct", 0.0) / 100.0 if stats.get("btts_pct") else 0.0,
            "over_2_5_rate": stats.get("over_2_5_pct", 0.0) / 100.0 if stats.get("over_2_5_pct") else 0.0,
            "last_meetings": stats.get("last_meetings", [])[:5],
        }
        await _cached_store(db, key, payload)
        return payload
    except Exception as e:
        logger.warning(f"H2H fetch failed: {e}")
        return {"available": False, "reason": "fetch-error"}


async def fetch_real_form(db, team_id: int, team_name: str) -> Dict[str, Any]:
    """REAL last-N form from API-Sports `/fixtures?team=&last=10`.
    Cached 6 h."""
    if not team_id:
        return {"available": False, "reason": "missing-team-id"}
    # Iter 144b — Read EITHER v2 or v3 form cache (both schemas include
    # all the fields `_compute_real_form_from_db` needs).  Total cache
    # corpus is ~3,678 entries split across the two versions; the
    # earlier mistake of pinning to a single version caused 50%
    # cache-miss → API timeout → "available=False".  We try v3 first
    # (most recently written), fall back to v2.  Writes always go to v3
    # so the corpus converges to the new key over time.
    cached = await _cached_lookup(db, f"form:{team_id}:v3")
    if cached is None:
        cached = await _cached_lookup(db, f"form:{team_id}:v2")
    if cached is not None:
        return cached
    write_key = f"form:{team_id}:v3"

    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    if not api_key:
        return {"available": False, "reason": "no-api-key"}

    try:
        from team_statistics import TeamStatisticsAnalyzer
        tsa = TeamStatisticsAnalyzer(api_key)
        # `team_statistics._make_request` is synchronous + cached.
        raw = await asyncio.to_thread(
            tsa._make_request, "fixtures", {"team": team_id, "last": 10}
        )
        matches = raw or []
        summary = _summarise_form(matches, team_id)
        summary["team_name"] = team_name
        summary["available"] = True
        await _cached_store(db, write_key, summary)
        return summary
    except Exception as e:
        logger.warning(f"Form fetch failed for team={team_id}: {e}")
        return {"available": False, "reason": "fetch-error"}


async def enrich_match_predictions(db, match: Dict[str, Any], pred: Dict[str, Any]) -> Dict[str, Any]:
    """Augment the prediction payload with REAL `h2h_analysis` and
    `form_analysis` when missing or stale.  Mutates + returns `pred`."""
    home = (match.get("home_team") or {})
    away = (match.get("away_team") or {})
    h_id, a_id = home.get("id"), away.get("id")

    # Iter 110 — Re-run enrichment unless we already have a v2-shaped
    # payload.  Older docs have `available=true` but the wrong field
    # names (goals_scored_total instead of goals_scored, team1_wins
    # instead of home_wins).  We detect the new shape by the presence
    # of `goals_scored` on the form payload and `matches_played` on the
    # h2h payload.
    h2h_existing = pred.get("h2h_analysis") or {}
    form_existing = pred.get("form_analysis") or {}
    h2h_v2_ok = h2h_existing.get("available") and "matches_played" in h2h_existing
    form_v2_ok = (
        (form_existing.get("home") or {}).get("available")
        and "goals_scored" in (form_existing.get("home") or {})
    )
    needs_h2h = not h2h_v2_ok
    needs_form = not form_v2_ok

    if not (needs_h2h or needs_form):
        return pred

    h2h_task = fetch_real_h2h(db, h_id, a_id) if needs_h2h else asyncio.sleep(0, result=None)
    h_form_task = fetch_real_form(db, h_id, home.get("name", "")) if needs_form else asyncio.sleep(0, result=None)
    a_form_task = fetch_real_form(db, a_id, away.get("name", "")) if needs_form else asyncio.sleep(0, result=None)

    h2h, h_form, a_form = await asyncio.gather(h2h_task, h_form_task, a_form_task)

    if h2h is not None:
        pred["h2h_analysis"] = h2h
    if h_form is not None and a_form is not None:
        pred["form_analysis"] = {"home": h_form, "away": a_form}
    return pred
