"""
Live Match Impact (LMI) and halftime triggers.

Uses API-Sports `/fixtures/statistics` and live `/fixtures?id=` endpoints
to compute LMI when a match is at HT or in 2H. Returns 1.5/over goals,
DNB, BTTS-2H, and team-to-score-next style triggers.
"""

import logging
from typing import Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"


def _fetch_live_fixture(api_key: str, fixture_id: int) -> Optional[Dict]:
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"id": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        resp = r.json().get("response", [])
        return resp[0] if resp else None
    except Exception as e:
        logger.error(f"Live fixture fetch failed for {fixture_id}: {e}")
        return None


def _fetch_fixture_statistics(api_key: str, fixture_id: int) -> Dict[int, Dict]:
    """Returns {team_id: {dangerous_attacks, shots_on_target, possession, attacks, ...}}"""
    if not api_key:
        return {}
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/statistics",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return {}
        resp = r.json().get("response", []) or []
        out: Dict[int, Dict] = {}
        for entry in resp:
            tid = entry.get("team", {}).get("id")
            if not tid:
                continue
            stats = {}
            for s in entry.get("statistics", []) or []:
                key = (s.get("type") or "").lower().replace(" ", "_")
                val = s.get("value")
                if isinstance(val, str) and val.endswith("%"):
                    try:
                        val = int(val.rstrip("%"))
                    except ValueError:
                        val = 0
                if val is None:
                    val = 0
                stats[key] = val
            out[tid] = stats
        return out
    except Exception as e:
        logger.error(f"Fixture stats fetch failed for {fixture_id}: {e}")
        return {}


def _calc_lmi(team_stats: Dict) -> float:
    """
    Live Match Impact in [0, 1].
    Uses dangerous_attacks, shots_on_target, possession, attacks, total_shots.

    NOTE: a missing ball_possession value contributes ZERO (not 50 %).  The
    previous default of 50 made both teams produce LMI 0.075 when the
    provider shipped no stats — visually a fake 50/50 dominance bar.
    """
    da = min((team_stats.get("dangerous_attacks", 0) or 0) / 100.0, 1.0)
    sot = min((team_stats.get("shots_on_goal", 0) or team_stats.get("shots_on_target", 0) or 0) / 10.0, 1.0)
    poss_raw = team_stats.get("ball_possession", 0)
    if poss_raw in (None, "", 0, "0"):
        poss = 0.0
    else:
        try:
            poss = min(float(poss_raw) / 100.0, 1.0)
        except (TypeError, ValueError):
            poss = 0.0
    attacks = min((team_stats.get("attacks", 0) or 0) / 150.0, 1.0)
    total_shots = min((team_stats.get("total_shots", 0) or 0) / 20.0, 1.0)

    return round(0.30 * da + 0.25 * sot + 0.15 * poss + 0.15 * attacks + 0.15 * total_shots, 3)


def build_halftime_triggers(api_key: str, fixture_id: int) -> Dict:
    """
    Pull live state and compute halftime triggers.
    Returns:
        {
            'fixture_id', 'status', 'minute', 'score',
            'lmi': {'home': float, 'away': float},
            'triggers': [...],
        }
    """
    fx = _fetch_live_fixture(api_key, fixture_id)
    if not fx:
        return {
            "fixture_id": fixture_id,
            "status": "unknown",
            "minute": None,
            "minute_extra": None,
            "score": None,
            "lmi": {"home": None, "away": None},
            "triggers": [],
            "note": "Could not fetch live fixture state — match may not have started yet.",
        }

    status = fx.get("fixture", {}).get("status", {}).get("short", "")
    minute = fx.get("fixture", {}).get("status", {}).get("elapsed")
    # Iter 245 — surface referee-added stoppage time so the LiveMatchPage
    # status pill renders "45+2'" / "90+5'" via the shared formatLiveMinute
    # helper.  API-Sports exposes this as fixture.status.extra; defaults
    # to None when the match is in normal time.
    minute_extra = fx.get("fixture", {}).get("status", {}).get("extra")
    home_team = fx.get("teams", {}).get("home", {})
    away_team = fx.get("teams", {}).get("away", {})
    home_id = home_team.get("id")
    away_id = away_team.get("id")
    home_g = (fx.get("goals") or {}).get("home", 0) or 0
    away_g = (fx.get("goals") or {}).get("away", 0) or 0
    # Iter 145s — Halftime score split (essential for grading HT-specific
    # markets without flipping their verdict in the 2nd half).  API-Sports
    # exposes this on the `score.halftime` block once the first half ends.
    ht_block = (fx.get("score") or {}).get("halftime") or {}
    ht_home_raw = ht_block.get("home") if isinstance(ht_block, dict) else None
    ht_away_raw = ht_block.get("away") if isinstance(ht_block, dict) else None
    # If we're still in 1H (before half time), `score.halftime` is null and
    # the running goal count IS the HT-so-far tally.
    if status == "1H":
        ht_home: Optional[int] = home_g
        ht_away: Optional[int] = away_g
    else:
        ht_home = int(ht_home_raw) if ht_home_raw is not None else None
        ht_away = int(ht_away_raw) if ht_away_raw is not None else None

    # Iter 247 — Penalty shootout extraction.
    # API-Sports stores the running shootout score on `score.penalty`
    # (`{home, away}`) and lists each individual kick in the `events[]`
    # array with `comments == "Penalty Shootout"`.  Scored kicks have
    # `type=="Goal"` & `detail=="Penalty"`; missed kicks have
    # `type=="Missed Penalty"`.  We thread an ordered `kicks[]` list
    # through the live payload so the frontend can render the
    # round-by-round dot matrix.
    pen_block = (fx.get("score") or {}).get("penalty") or {}
    pen_home = pen_block.get("home") if isinstance(pen_block, dict) else None
    pen_away = pen_block.get("away") if isinstance(pen_block, dict) else None
    pen_kicks: List[Dict] = []
    for ev in fx.get("events") or []:
        if (ev.get("comments") or "") != "Penalty Shootout":
            continue
        team_id = (ev.get("team") or {}).get("id")
        side = "home" if team_id == home_id else ("away" if team_id == away_id else None)
        if side is None:
            continue
        # API-Sports tags BOTH scored and missed shoot-out kicks with
        # `type == "Goal"`.  The `detail` field is what differentiates:
        #   "Penalty"        → scored
        #   "Missed Penalty" → missed
        detail = (ev.get("detail") or "").lower()
        scored = ("missed" not in detail)
        pen_kicks.append({
            "team_side": side,
            "team_name": (ev.get("team") or {}).get("name"),
            "player": (ev.get("player") or {}).get("name"),
            "scored": scored,
        })
    # Per-team kick counters establish each kick's round number — the
    # frontend uses these to position kicks on the standard 5-slot
    # shoot-out grid (and beyond, into sudden-death rounds).
    home_round = 0
    away_round = 0
    for k in pen_kicks:
        if k["team_side"] == "home":
            home_round += 1
            k["round"] = home_round
        else:
            away_round += 1
            k["round"] = away_round
    penalty_payload: Optional[Dict] = None
    if status == "P" or pen_kicks or pen_home is not None or pen_away is not None:
        penalty_payload = {
            "home_score": int(pen_home) if pen_home is not None else sum(
                1 for k in pen_kicks if k["team_side"] == "home" and k["scored"]
            ),
            "away_score": int(pen_away) if pen_away is not None else sum(
                1 for k in pen_kicks if k["team_side"] == "away" and k["scored"]
            ),
            "kicks": pen_kicks,
        }

    triggers: List[Dict] = []

    # Treat any "in-play-ish" status as live. API-Sports uses a handful of
    # short codes ("1H", "2H", "HT", "ET", "P", "BT", "LIVE") plus sometimes
    # raw "LIVE" on stat feeds. We always try to fetch stats when the match
    # is not already "NS", "FT", "AET", "PEN", "PST", "CANC", "ABD", "AWD",
    # "WO", "TBD".
    pregame_or_done = {
        "NS", "TBD", "FT", "AET", "PEN", "PST", "CANC", "ABD", "AWD", "WO"
    }
    is_in_play = status not in pregame_or_done

    if is_in_play:
        stats = _fetch_fixture_statistics(api_key, fixture_id)
        home_stats = stats.get(home_id, {}) or {}
        away_stats = stats.get(away_id, {}) or {}
        data_source = "api_sports"

        # Iter 205g — BetsAPI parallel/fallback live stats so the
        # dominance panel never renders a fake 50/50 when API-Sports
        # ships no stats (common for lower-tier / Finnish / U21 matches).
        # We merge metric-by-metric, keeping whichever provider has the
        # higher signal — protects against either provider's nulls.
        def _signal_sum(d: Dict) -> float:
            return (
                float(d.get("dangerous_attacks") or 0) +
                float(d.get("shots_on_target") or 0) * 10 +
                float(d.get("total_shots") or 0) * 3 +
                float(d.get("attacks") or 0) * 0.5
            )
        as_signal = _signal_sum(home_stats) + _signal_sum(away_stats)
        bets_home: Dict = {}
        bets_away: Dict = {}
        try:
            from betsapi_live_stats import fetch_live_stats_for
            bets = fetch_live_stats_for(
                home_team.get("name") or "", away_team.get("name") or "",
            )
            if bets:
                bets_home = bets.get(0, {}) or {}
                bets_away = bets.get(1, {}) or {}
        except Exception as _e:
            logger.debug(f"BetsAPI fallback skipped for {fixture_id}: {_e}")
        bets_signal = _signal_sum(bets_home) + _signal_sum(bets_away)

        if as_signal < 1.0 and bets_signal > 0:
            # API-Sports shipped nothing real — use BetsAPI exclusively.
            home_stats = bets_home
            away_stats = bets_away
            data_source = "betsapi"
        elif bets_signal > 0:
            # Both providers have something — merge per-metric (max wins).
            def _merge(a: Dict, b: Dict) -> Dict:
                keys = set(a.keys()) | set(b.keys())
                out = {}
                for k in keys:
                    av = a.get(k)
                    bv = b.get(k)
                    # Numeric → max; non-numeric → prefer non-null.
                    if isinstance(av, (int, float)) or isinstance(bv, (int, float)):
                        out[k] = max(float(av or 0), float(bv or 0))
                    else:
                        out[k] = av if av not in (None, "", 0) else bv
                return out
            home_stats = _merge(home_stats, bets_home)
            away_stats = _merge(away_stats, bets_away)
            data_source = "api_sports+betsapi"

        home_lmi = _calc_lmi(home_stats)
        away_lmi = _calc_lmi(away_stats)

        # Trigger 1: 0-0 at HT with one-side dominance → over 1.5 FT or DNB favourite
        if status == "HT" and home_g == 0 and away_g == 0:
            if home_lmi >= 0.55:
                triggers.append({
                    "trigger": f"{home_team.get('name')} Over 1.5 FT (DNB)",
                    "condition": f"0-0 at HT + Home LMI {home_lmi:.2f} ≥ 0.55",
                    "entry_odds": "1.70-2.30",
                    "risk": "Medium",
                    "confidence": round(50 + home_lmi * 40, 1),
                })
            if away_lmi >= 0.55:
                triggers.append({
                    "trigger": f"{away_team.get('name')} Over 1.5 FT (DNB)",
                    "condition": f"0-0 at HT + Away LMI {away_lmi:.2f} ≥ 0.55",
                    "entry_odds": "1.70-2.30",
                    "risk": "Medium",
                    "confidence": round(50 + away_lmi * 40, 1),
                })

        # Trigger 2: high combined LMI in 2H → Over total goals
        if (home_lmi + away_lmi) >= 0.95 and minute and minute >= 45:
            triggers.append({
                "trigger": f"Over {home_g + away_g + 0.5} Goals (live)",
                "condition": f"Combined LMI {home_lmi+away_lmi:.2f} ≥ 0.95 in 2H",
                "entry_odds": "1.60-2.20",
                "risk": "Medium",
                "confidence": round(50 + (home_lmi + away_lmi) * 25, 1),
            })

        # Trigger 3: BTTS 2H — both sides scoring activity but no goal yet from one side
        if home_g == 0 and home_lmi >= 0.55 and away_g >= 1:
            triggers.append({
                "trigger": "BTTS Yes (live)",
                "condition": f"Home 0 goals + LMI {home_lmi:.2f} ≥ 0.55, Away already scored",
                "entry_odds": "1.50-2.00",
                "risk": "Medium",
                "confidence": round(50 + home_lmi * 35, 1),
            })
        if away_g == 0 and away_lmi >= 0.55 and home_g >= 1:
            triggers.append({
                "trigger": "BTTS Yes (live)",
                "condition": f"Away 0 goals + LMI {away_lmi:.2f} ≥ 0.55, Home already scored",
                "entry_odds": "1.50-2.00",
                "risk": "Medium",
                "confidence": round(50 + away_lmi * 35, 1),
            })

        return {
            "fixture_id": fixture_id,
            "status": status,
            "minute": minute,
            "minute_extra": minute_extra,
            "score": {
                "home": home_g, "away": away_g,
                "ht_home": ht_home, "ht_away": ht_away,
            },
            "home_team": home_team.get("name"),
            "away_team": away_team.get("name"),
            "lmi": {"home": home_lmi, "away": away_lmi},
            "stats": {"home": home_stats, "away": away_stats},
            "stats_available": bool(home_stats or away_stats),
            "data_source": data_source,
            "triggers": triggers,
            "penalty": penalty_payload,
        }

    # Pre-match — return basic info, no live triggers
    return {
        "fixture_id": fixture_id,
        "status": status,
        "minute": minute,
        "minute_extra": minute_extra,
        "score": {
            "home": home_g, "away": away_g,
            "ht_home": ht_home, "ht_away": ht_away,
        },
        "home_team": home_team.get("name"),
        "away_team": away_team.get("name"),
        "lmi": {"home": None, "away": None},
        "stats": {"home": {}, "away": {}},
        "stats_available": False,
        "triggers": [],
        "penalty": penalty_payload,
        "note": f"Match status is '{status}'. Live stats appear once the match kicks off.",
    }
