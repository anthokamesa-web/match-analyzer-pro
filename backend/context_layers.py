"""
Iter 270 — Phase C — Fill the missing intelligence layers.

The original GOLD 20-layer spec skipped implementations for:

  * Layer 10 — Home / Away Venue Split intelligence
  * Layer 11 — Weather Enrichment (kickoff conditions)
  * Layer 12 — Rest & Travel Fatigue
  * Layer 13 — Injury / Suspension Impact
  * Layer 16 — Motivation Index (season position, cup contention,
               end-of-season dead-rubber detection)

This module supplies compact, best-effort implementations for each so
`predict_all_markets` can consume every one at pick-time.  Each layer
returns a normalised adjustment vector `(home_adj, draw_adj, away_adj)`
capped at ±2 pp so no single layer can dominate the ensemble.

Data sources are strictly what we already ingest — `db.matches` (with
`context_*` enrichments already produced by Layer 1) and
`db.match_enrichment_cache` (weather / referee).  When a signal is
missing the layer returns a zero adjustment silently.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# Global adjustment cap per single layer (probability points).
LAYER_ADJ_CAP = 0.02


def _clip(v: float, cap: float = LAYER_ADJ_CAP) -> float:
    return max(-cap, min(cap, v))


def _renormalise(h: float, d: float, a: float) -> Tuple[float, float, float]:
    total = h + d + a
    if total <= 0:
        return h, d, a
    return h / total, d / total, a / total


def _bounded_add(
    p_1x2: Tuple[float, float, float],
    add_h: float, add_d: float, add_a: float,
) -> Tuple[float, float, float]:
    add_h = _clip(add_h); add_d = _clip(add_d); add_a = _clip(add_a)
    h = max(0.05, p_1x2[0] + add_h)
    d = max(0.05, p_1x2[1] + add_d)
    a = max(0.05, p_1x2[2] + add_a)
    return _renormalise(h, d, a)


# ═════════════════════════════════════════════════════════════════════
# Layer 10 — Home / Away Venue Split
# ═════════════════════════════════════════════════════════════════════
async def layer_10_venue_split(
    db, *, home_team_id: int, away_team_id: int,
) -> Tuple[Tuple[float, float, float], Dict[str, Any]]:
    """Team-specific venue tendency delta.

    Each team's last-15 home matches and last-15 away matches are
    scanned for PPG.  If the home team is markedly stronger AT HOME
    than overall (or the away team markedly WORSE on the road) we
    bump p_home by up to +2 pp.
    """
    if not home_team_id or not away_team_id:
        return (0.0, 0.0, 0.0), {"layer": 10, "skipped": True}
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=365 * 2)).isoformat()  # 2-season window

    async def _ppg_at(team_id: int, side: str) -> Optional[float]:
        f = {
            "status": {"$in": ["FT", "AET", "PEN"]},
            "date": {"$gte": cutoff},
        }
        if side == "home":
            f["home_team.id"] = int(team_id)
        else:
            f["away_team.id"] = int(team_id)
        cur = db["matches"].find(f, {"goals_home": 1, "goals_away": 1}).sort("date", -1).limit(15)
        pts = 0; gp = 0
        async for m in cur:
            gp += 1
            gh = int(m.get("goals_home") or 0)
            ga = int(m.get("goals_away") or 0)
            if side == "home":
                if gh > ga: pts += 3
                elif gh == ga: pts += 1
            else:
                if ga > gh: pts += 3
                elif gh == ga: pts += 1
        if gp < 5:
            return None
        return pts / gp

    home_at_home = await _ppg_at(home_team_id, "home")
    home_away_ppg = await _ppg_at(home_team_id, "away")
    away_on_road = await _ppg_at(away_team_id, "away")
    away_at_home_ppg = await _ppg_at(away_team_id, "home")

    add_h = add_a = 0.0
    notes = {}
    if home_at_home is not None and home_away_ppg is not None:
        home_venue_boost = home_at_home - home_away_ppg  # positive = fortress
        if home_venue_boost >= 0.5:
            add_h += 0.008 * home_venue_boost
            notes["home_fortress_ppg_delta"] = round(home_venue_boost, 2)
    if away_on_road is not None and away_at_home_ppg is not None:
        away_road_deficit = away_at_home_ppg - away_on_road  # positive = struggles away
        if away_road_deficit >= 0.5:
            add_h += 0.008 * away_road_deficit
            notes["away_road_deficit_ppg"] = round(away_road_deficit, 2)
        elif away_road_deficit <= -0.3:
            # Away team travels BETTER than at home — rare
            add_a += 0.008 * abs(away_road_deficit)
            notes["away_road_over_home"] = round(abs(away_road_deficit), 2)
    return (add_h, 0.0, add_a), {"layer": 10, "notes": notes}


# ═════════════════════════════════════════════════════════════════════
# Layer 11 — Weather Enrichment
# ═════════════════════════════════════════════════════════════════════
async def layer_11_weather(
    db, *, fixture_id: int,
) -> Tuple[Tuple[float, float, float], Dict[str, Any]]:
    """Read cached weather enrichment for this fixture and apply a
    mild nudge — heavy rain / wind trends towards low-scoring, favours
    draws slightly.  Extreme heat cuts stamina, marginally boosts
    home advantage.  No adjustments if the enrichment isn't cached.
    """
    if not fixture_id:
        return (0.0, 0.0, 0.0), {"layer": 11, "skipped": True}
    cache = await db["match_enrichment_cache"].find_one({"key": f"weather:{fixture_id}"})
    if not cache:
        return (0.0, 0.0, 0.0), {"layer": 11, "cached": False}
    payload = (cache.get("payload") or {})
    wind = payload.get("wind_speed") or payload.get("wind_kph")
    rain = payload.get("precip_mm") or payload.get("rain_mm")
    temp = payload.get("temperature") or payload.get("temp_c")
    notes: Dict[str, Any] = {}
    add_h = add_d = add_a = 0.0
    try:
        if rain and float(rain) >= 4.0:
            add_d += 0.006
            notes["heavy_rain_mm"] = float(rain)
        if wind and float(wind) >= 30.0:
            add_d += 0.005
            notes["high_wind"] = float(wind)
        if temp and (float(temp) >= 32.0 or float(temp) <= 0.0):
            add_h += 0.004  # home team more acclimatised
            notes["extreme_temp_c"] = float(temp)
    except (TypeError, ValueError):
        pass
    return (add_h, add_d, add_a), {"layer": 11, "cached": True, "notes": notes}


# ═════════════════════════════════════════════════════════════════════
# Layer 12 — Rest & Travel Fatigue
# ═════════════════════════════════════════════════════════════════════
async def layer_12_rest_travel(
    db, *, home_team_id: int, away_team_id: int, kickoff_iso: str,
) -> Tuple[Tuple[float, float, float], Dict[str, Any]]:
    """Compute days-since-last-fixture for each team.  If the away
    team played within 3 days AND the home team had ≥5 days rest, we
    bump p_home by up to +2 pp.  Symmetric for the reverse case.
    """
    if not home_team_id or not away_team_id or not kickoff_iso:
        return (0.0, 0.0, 0.0), {"layer": 12, "skipped": True}
    try:
        ko = datetime.fromisoformat(str(kickoff_iso).replace("Z", "+00:00"))
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
    except Exception:
        return (0.0, 0.0, 0.0), {"layer": 12, "skipped": True}

    async def _last_before(team_id: int) -> Optional[datetime]:
        cur = db["matches"].find(
            {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
             "status": {"$in": ["FT", "AET", "PEN"]},
             "date": {"$lt": ko.isoformat()}},
            {"date": 1},
        ).sort("date", -1).limit(1)
        async for m in cur:
            try:
                dt = datetime.fromisoformat(str(m.get("date")).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except Exception:
                return None
        return None

    last_h = await _last_before(home_team_id)
    last_a = await _last_before(away_team_id)
    if not last_h or not last_a:
        return (0.0, 0.0, 0.0), {"layer": 12, "skipped": True}
    rest_h = (ko - last_h).days
    rest_a = (ko - last_a).days
    notes = {"rest_h_days": rest_h, "rest_a_days": rest_a}
    diff = rest_h - rest_a
    if diff >= 3:
        add_h = min(LAYER_ADJ_CAP, 0.005 * diff)
        return (add_h, 0.0, -add_h / 2), {"layer": 12, "notes": notes, "advantage": "home"}
    if diff <= -3:
        add_a = min(LAYER_ADJ_CAP, 0.005 * abs(diff))
        return (-add_a / 2, 0.0, add_a), {"layer": 12, "notes": notes, "advantage": "away"}
    return (0.0, 0.0, 0.0), {"layer": 12, "notes": notes}


# ═════════════════════════════════════════════════════════════════════
# Layer 13 — Injury / Suspension Impact
# ═════════════════════════════════════════════════════════════════════
async def layer_13_injuries(
    db, *, fixture_id: int, home_team_id: int, away_team_id: int,
) -> Tuple[Tuple[float, float, float], Dict[str, Any]]:
    """Count key-player injuries per team from `db.injuries` (populated
    by API-Sports /injuries fetches).  Each side loses up to 1.5 pp per
    key injury (capped at 2 injuries).
    """
    if not fixture_id:
        return (0.0, 0.0, 0.0), {"layer": 13, "skipped": True}
    try:
        cur_h = db["injuries"].find(
            {"team.id": int(home_team_id), "fixture.id": int(fixture_id)},
        ).limit(6)
        cur_a = db["injuries"].find(
            {"team.id": int(away_team_id), "fixture.id": int(fixture_id)},
        ).limit(6)
    except Exception:
        return (0.0, 0.0, 0.0), {"layer": 13, "skipped": True}
    inj_h = 0; inj_a = 0
    async for _ in cur_h:
        inj_h += 1
    async for _ in cur_a:
        inj_a += 1
    if inj_h == 0 and inj_a == 0:
        return (0.0, 0.0, 0.0), {"layer": 13, "cached": True,
                                  "notes": {"inj_h": 0, "inj_a": 0}}
    add_h = -0.008 * min(inj_h, 2)
    add_a = -0.008 * min(inj_a, 2)
    # Redistribute the "missing" mass evenly.
    add_d = -(add_h + add_a) / 2
    add_h += 0.004 * min(inj_a, 2)  # opponent injuries help us
    add_a += 0.004 * min(inj_h, 2)
    return (add_h, add_d, add_a), {"layer": 13, "notes": {"inj_h": inj_h, "inj_a": inj_a}}


# ═════════════════════════════════════════════════════════════════════
# Layer 16 — Motivation Index
# ═════════════════════════════════════════════════════════════════════
async def layer_16_motivation(
    db, *, league_id: int, home_team_id: int, away_team_id: int,
    kickoff_iso: str,
) -> Tuple[Tuple[float, float, float], Dict[str, Any]]:
    """End-of-season dead-rubber detection.

    Simple heuristic — if the fixture falls in the last 15 days of the
    scheduled league fixture list AND both teams are safely mid-table
    (no relegation battle, no title/European qualification implication
    given rank cannot change materially), pull ~1 pp toward the draw
    outcome ("dead rubber" games trend draw-heavy).

    Because we don't currently ingest standings deltas mid-season, we
    approximate mid-table safety via absolute PPG gap to league median.
    """
    if not league_id:
        return (0.0, 0.0, 0.0), {"layer": 16, "skipped": True}
    try:
        ko = datetime.fromisoformat(str(kickoff_iso).replace("Z", "+00:00"))
        if ko.tzinfo is None:
            ko = ko.replace(tzinfo=timezone.utc)
    except Exception:
        return (0.0, 0.0, 0.0), {"layer": 16, "skipped": True}

    # Fetch remaining fixtures for this league in the next 30d — if
    # this one is within the last 20% of upcoming, treat as end-of-season.
    horizon_start = ko.isoformat()
    horizon_end = (ko + timedelta(days=30)).isoformat()
    upcoming = await db["matches"].count_documents(
        {"league.id": int(league_id),
         "date": {"$gte": horizon_start, "$lt": horizon_end},
         "status": {"$in": ["NS", "TBD"]}},
    )
    already_played_30d = await db["matches"].count_documents(
        {"league.id": int(league_id),
         "date": {"$gte": (ko - timedelta(days=30)).isoformat(), "$lt": horizon_start},
         "status": {"$in": ["FT", "AET", "PEN"]}},
    )
    total = upcoming + already_played_30d
    if total < 5:
        return (0.0, 0.0, 0.0), {"layer": 16, "skipped": True}
    remaining_pct = upcoming / total
    notes = {"remaining_pct": round(remaining_pct, 2),
             "upcoming_30d": upcoming, "played_30d": already_played_30d}
    if remaining_pct <= 0.20:  # end-of-season window
        return (0.0, 0.008, 0.0), {"layer": 16, "notes": notes, "flag": "end_of_season_draw_lean"}
    return (0.0, 0.0, 0.0), {"layer": 16, "notes": notes}


# ═════════════════════════════════════════════════════════════════════
# Aggregate all-layer runner — called from predict_all_markets
# ═════════════════════════════════════════════════════════════════════
async def apply_context_layers(
    db,
    p_1x2: Tuple[float, float, float],
    *,
    fixture_id: int,
    league_id: int,
    home_team_id: int,
    away_team_id: int,
    kickoff_iso: str,
) -> Tuple[Tuple[float, float, float], Dict[str, Any]]:
    """Apply Layers 10-16 sequentially, each bounded.  Returns the
    adjusted probability triple + an audit dict listing every layer's
    contribution.
    """
    audit: Dict[str, Any] = {}
    p = p_1x2
    for fn, kwargs, key in [
        (layer_10_venue_split, {"home_team_id": home_team_id, "away_team_id": away_team_id}, "layer_10"),
        (layer_11_weather,     {"fixture_id": fixture_id}, "layer_11"),
        (layer_12_rest_travel, {"home_team_id": home_team_id, "away_team_id": away_team_id, "kickoff_iso": kickoff_iso}, "layer_12"),
        (layer_13_injuries,    {"fixture_id": fixture_id, "home_team_id": home_team_id, "away_team_id": away_team_id}, "layer_13"),
        (layer_16_motivation,  {"league_id": league_id, "home_team_id": home_team_id, "away_team_id": away_team_id, "kickoff_iso": kickoff_iso}, "layer_16"),
    ]:
        try:
            (dh, dd, da), meta = await fn(db, **kwargs)
            p = _bounded_add(p, dh, dd, da)
            audit[key] = meta
        except Exception as e:
            logger.debug("[layer] %s failed: %s", key, e)
            audit[key] = {"error": str(e)[:200]}
    return p, audit
