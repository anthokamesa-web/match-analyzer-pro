"""
Real odds fetcher from API-Sports /odds endpoint.
Returns None when odds aren't available — callers must NOT fall back to fake data.
"""

import logging
from typing import Any, Dict, Optional

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"


def fetch_real_odds(api_key: str, fixture_id: int) -> Optional[Dict]:
    """
    Pull real bookmaker odds for a fixture.
    Returns:
        {
            'home': float, 'draw': float, 'away': float,
            'over_25': float, 'under_25': float,
            'btts_yes': float, 'btts_no': float,
            'bookmaker': str, 'bookmaker_count': int
        }
    or None if no odds available (do NOT fabricate).
    """
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/odds",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        if data.get("errors"):
            logger.debug(f"Odds errors for {fixture_id}: {data['errors']}")
            return None
        resp = data.get("response", []) or []
        if not resp:
            return None
        # First bookmaker entry
        first = resp[0]
        bookmakers = first.get("bookmakers", []) or []
        if not bookmakers:
            return None
        # Aggregate: take first bookmaker's odds for each market
        bm = bookmakers[0]
        out = {}
        for bet in bm.get("bets", []) or []:
            name = (bet.get("name") or "").lower()
            values = bet.get("values", []) or []
            if "match winner" in name or name == "1x2":
                for v in values:
                    val_name = (v.get("value") or "").lower()
                    odd = float(v.get("odd")) if v.get("odd") else None
                    if val_name == "home":
                        out["home"] = odd
                    elif val_name == "draw":
                        out["draw"] = odd
                    elif val_name == "away":
                        out["away"] = odd
            elif "goals over/under" in name and "2.5" in str(values):
                for v in values:
                    val_name = (v.get("value") or "").lower()
                    odd = float(v.get("odd")) if v.get("odd") else None
                    if "over 2.5" in val_name:
                        out["over_25"] = odd
                    elif "under 2.5" in val_name:
                        out["under_25"] = odd
            elif "both teams" in name or "btts" in name:
                # First half BTTS is a separate bet type (often labelled
                # "Both Teams to Score - First Half" or "BTTS 1H").
                is_first_half = ("first half" in name) or ("1st half" in name) or ("1h" in name) or ("ht" in name and "half" in name)
                for v in values:
                    val_name = (v.get("value") or "").lower()
                    odd = float(v.get("odd")) if v.get("odd") else None
                    if val_name == "yes":
                        out["ht_btts_yes" if is_first_half else "btts_yes"] = odd
                    elif val_name == "no":
                        out["ht_btts_no" if is_first_half else "btts_no"] = odd
            elif "goals over/under first half" in name or "1st half goals" in name or ("first half" in name and "over" in name):
                # First-half goals: parse all line variants (0.5 / 1.5).
                for v in values:
                    val_name = (v.get("value") or "").lower()
                    odd = float(v.get("odd")) if v.get("odd") else None
                    if "over 0.5" in val_name:
                        out["ht_over_05"] = odd
                    elif "under 0.5" in val_name:
                        out["ht_under_05"] = odd
                    elif "over 1.5" in val_name:
                        out["ht_over_15"] = odd
                    elif "under 1.5" in val_name:
                        out["ht_under_15"] = odd
            elif "first half winner" in name or name == "ht result" or name == "halftime result":
                for v in values:
                    val_name = (v.get("value") or "").lower()
                    odd = float(v.get("odd")) if v.get("odd") else None
                    if val_name == "home":
                        out["ht_home"] = odd
                    elif val_name == "draw":
                        out["ht_draw"] = odd
                    elif val_name == "away":
                        out["ht_away"] = odd
        if not out:
            return None
        out["bookmaker"] = bm.get("name", "Unknown")
        out["bookmaker_count"] = len(bookmakers)
        return out
    except Exception as e:
        logger.warning(f"Real odds fetch failed for {fixture_id}: {e}")
        return None



# ── Iter 208 — Asian Handicap + Goal Timing auto-fetchers ──────────────
# Both engines used to require the user to manually paste bookmaker odds.
# These fetchers pull the same odds directly from API-Sports (and fall
# back to BetsAPI when API-Sports doesn't ship them) so the engines can
# score an edge automatically.

def _ah_value_to_line(value: str) -> Optional[float]:
    """Convert API-Sports AH value strings to our numeric line.

    API-Sports ships strings like ``"Home -0.5"`` / ``"Away +1.0"`` /
    ``"Home -1.25"`` and the line is given separately per bookmaker
    row.  We need just the numeric handicap from the home perspective
    (negative = home favourite).
    """
    if not value:
        return None
    s = str(value).strip().lower().replace(" ", "")
    try:
        if "home" in s:
            num = s.replace("home", "")
            return float(num)
        if "away" in s:
            num = s.replace("away", "")
            return -float(num)  # mirror to home perspective
    except (TypeError, ValueError):
        return None
    return None


def fetch_ah_lines(api_key: str, fixture_id: int) -> Optional[Dict[float, Dict[str, float]]]:
    """Return ``{line: {"home_odds": float, "away_odds": float}}`` for
    the Asian Handicap market from API-Sports.  Bet id 4 = Asian
    Handicap on API-Sports.  Returns None when no real odds available."""
    if not api_key or not fixture_id:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/odds",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id, "bet": 4},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        resp = (r.json() or {}).get("response") or []
        if not resp:
            return None
        # Average across bookmakers for stability.
        sums: Dict[float, Dict[str, list]] = {}
        for entry in resp:
            for bm in entry.get("bookmakers") or []:
                for bet in bm.get("bets") or []:
                    if "asian handicap" not in (bet.get("name") or "").lower():
                        continue
                    for v in bet.get("values") or []:
                        line = _ah_value_to_line(v.get("value"))
                        if line is None:
                            continue
                        odd = float(v.get("odd")) if v.get("odd") else None
                        if not odd or odd <= 1.0:
                            continue
                        side = "home_odds" if "home" in (v.get("value") or "").lower() else "away_odds"
                        sums.setdefault(line, {"home_odds": [], "away_odds": []})[side].append(odd)
        if not sums:
            return None
        out: Dict[float, Dict[str, float]] = {}
        for line, sides in sums.items():
            ho = sides["home_odds"]
            ao = sides["away_odds"]
            if not ho or not ao:
                continue
            out[line] = {
                "home_odds": round(sum(ho) / len(ho), 3),
                "away_odds": round(sum(ao) / len(ao), 3),
            }
        return out or None
    except Exception as e:
        logger.warning(f"AH odds fetch failed for {fixture_id}: {e}")
        return None


def fetch_goal_timing_lines(api_key: str, fixture_id: int) -> Optional[Dict[str, Dict[str, float]]]:
    """Pull HT/SH O/U + BTTS odds from API-Sports.  Returns a dict
    keyed by the goal-timing engine's internal market ids
    (``ht_over_0_5``, ``ht_over_1_5``, ``sh_over_0_5``, ``sh_over_1_5``,
    ``ht_btts``, ``sh_btts``).  Each value is ``{"odds": float}``."""
    if not api_key or not fixture_id:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/odds",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        resp = (r.json() or {}).get("response") or []
        if not resp:
            return None
        out: Dict[str, list] = {}
        for entry in resp:
            for bm in entry.get("bookmakers") or []:
                for bet in bm.get("bets") or []:
                    name = (bet.get("name") or "").lower()
                    values = bet.get("values") or []
                    if "first half" in name and "over/under" in name:
                        for v in values:
                            val = (v.get("value") or "").lower()
                            odd = _safe_odd(v.get("odd"))
                            if not odd:
                                continue
                            if "over 0.5" in val:
                                out.setdefault("ht_over_0_5", []).append(odd)
                            elif "over 1.5" in val:
                                out.setdefault("ht_over_1_5", []).append(odd)
                    elif "second half" in name and "over/under" in name:
                        for v in values:
                            val = (v.get("value") or "").lower()
                            odd = _safe_odd(v.get("odd"))
                            if not odd:
                                continue
                            if "over 0.5" in val:
                                out.setdefault("sh_over_0_5", []).append(odd)
                            elif "over 1.5" in val:
                                out.setdefault("sh_over_1_5", []).append(odd)
                    elif "both teams" in name and "first half" in name:
                        for v in values:
                            if "yes" in (v.get("value") or "").lower():
                                odd = _safe_odd(v.get("odd"))
                                if odd:
                                    out.setdefault("ht_btts", []).append(odd)
                    elif "both teams" in name and "second half" in name:
                        for v in values:
                            if "yes" in (v.get("value") or "").lower():
                                odd = _safe_odd(v.get("odd"))
                                if odd:
                                    out.setdefault("sh_btts", []).append(odd)
        if not out:
            return None
        # Average across bookmakers.
        return {k: {"odds": round(sum(v) / len(v), 3)} for k, v in out.items()}
    except Exception as e:
        logger.warning(f"Goal-timing odds fetch failed for {fixture_id}: {e}")
        return None


def _safe_odd(raw) -> Optional[float]:
    try:
        v = float(raw)
        return v if v > 1.0 else None
    except (TypeError, ValueError):
        return None


def fetch_ah_lines_betsapi(home_team: str, away_team: str) -> Optional[Dict[float, Dict[str, float]]]:
    """BetsAPI fallback for Asian Handicap odds.

    Looks up the prematch event via BetsAPI search → fetches the odds
    summary, parses the Asian Handicap odds section, and returns the
    same ``{line: {home_odds, away_odds}}`` shape that API-Sports does.

    Uses BetsAPI endpoints:
      * ``/v3/events/upcoming``  — find the event by team-name match
      * ``/v3/event/odds_summary?event_id={id}`` — odds summary by market

    Tries to be tolerant of BetsAPI's per-bookmaker shape drift:
      * Bet365 ships AH as market id ``"1_2"`` (FT goal handicap), with
        a ``main_lines`` (or ``lines``) array of {handicap, home_od, away_od}.
      * Some books nest it under ``"asian_handicap"`` directly.
      * Some books ship a single ``start``/``end`` price block instead
        of multiple lines — that single line is also captured.
    """
    import os
    token = os.environ.get("B365_TOKEN")
    if not token or not home_team or not away_team:
        return None
    try:
        from b365_api import get_b365_client
        client = get_b365_client(token)
        ev = client.find_event_by_teams(home_team, away_team)
        if not ev or not ev.get("id"):
            return None
        event_id = ev["id"]
        r = requests.get(
            "https://api.b365api.com/v3/event/odds_summary",
            params={"event_id": event_id, "token": token},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        if data.get("success") != 1:
            return None
        results = data.get("results") or {}

        # Aggregate across bookmakers / market id variants.
        sums: Dict[float, Dict[str, list]] = {}

        def _ingest_line_entry(entry: Any) -> None:
            if not isinstance(entry, dict):
                return
            raw_line = (
                entry.get("handicap")
                or entry.get("line")
                or entry.get("hcap")
            )
            try:
                line = float(raw_line)
            except (TypeError, ValueError):
                return
            ho = _safe_odd(
                entry.get("home_od") or entry.get("home") or entry.get("h_od")
            )
            ao = _safe_odd(
                entry.get("away_od") or entry.get("away") or entry.get("a_od")
            )
            if ho is None or ao is None:
                return
            sums.setdefault(line, {"home_odds": [], "away_odds": []})
            sums[line]["home_odds"].append(ho)
            sums[line]["away_odds"].append(ao)

        def _ingest_ah_section(section: Any) -> None:
            if not isinstance(section, dict):
                return
            # Multi-line shape
            lines = section.get("main_lines") or section.get("lines") or section.get("sp")
            if isinstance(lines, list):
                for e in lines:
                    _ingest_line_entry(e)
            elif isinstance(lines, dict):
                # Some books ship lines as {handicap_str: {home_od,away_od}}
                for k, v in lines.items():
                    if isinstance(v, dict):
                        v_copy = dict(v)
                        v_copy.setdefault("handicap", k)
                        _ingest_line_entry(v_copy)
            # Single-line "start"/"end" shape (use start as opening price)
            for snap_key in ("start", "end"):
                snap = section.get(snap_key)
                if isinstance(snap, dict):
                    _ingest_line_entry(snap)

        # Walk: results → bookmaker → odds → market id
        if not isinstance(results, dict):
            return None
        for _bm_key, bm in results.items():
            if not isinstance(bm, dict):
                continue
            odds_section = bm.get("odds") or {}
            if not isinstance(odds_section, dict):
                continue
            # Known AH market ids on BetsAPI for soccer prematch:
            #   "1_2"  = FT Asian Handicap (Bet365)
            #   "1_3"  = Alt FT AH spread
            for ah_key in ("1_2", "1_3", "asian_handicap", "ah"):
                ah_section = odds_section.get(ah_key)
                _ingest_ah_section(ah_section)

        if not sums:
            return None
        out: Dict[float, Dict[str, float]] = {}
        for line, sides in sums.items():
            ho = sides["home_odds"]
            ao = sides["away_odds"]
            if not ho or not ao:
                continue
            out[line] = {
                "home_odds": round(sum(ho) / len(ho), 3),
                "away_odds": round(sum(ao) / len(ao), 3),
            }
        return out or None
    except Exception as e:
        logger.warning(f"BetsAPI AH fetch failed for {home_team} vs {away_team}: {e}")
        return None
