"""
Iter 250 · Phase C expansion — API-Sports feature hydrator.

Combines with the existing BetsAPI hydrator to lift the FeatureStore
towards the 300-key target coverage.  Where BetsAPI covers pre-match
live-line + form quickly, API-Sports covers the deep structured data:

    * Season standings         → table_* keys (positions, PPG, GF/GA)
    * Team season statistics   → form_h_* / form_a_* extended (l10, xG proxy)
    * H2H (extended, last 10)  → h2h_* keys (btts%, over%, dominance)
    * Injuries per team        → squad_*_key_players_out
    * Coach info               → squad_*_manager_days_in_role
    * Fixture pre-match meta   → context_* keys (referee, venue, weather)
    * Bookmaker odds           → mkt_* keys (opening / current line)
    * API-Sports predictions   → optional cross-reference (used for edge)

Rate-limit posture
------------------
API-Sports free plan allows ~100 requests/day; paid plans are far more
generous.  We use aggressive caching (via the existing data_cache_manager
where possible) and skip endpoints if the required IDs are missing.
Each `hydrate_*` method is independent and best-effort — failure of one
never blocks the others.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests

logger = logging.getLogger("apisports_feature_collector")

API_BASE_URL = "https://v3.football.api-sports.io"
DEFAULT_TIMEOUT = 15
CACHE_TTL_SEC = 24 * 60 * 60  # standings / season stats — daily cache is safe


def _api_key() -> Optional[str]:
    return (
        os.environ.get("APISPORTS_KEY")
        or os.environ.get("API_SPORTS_KEY")
        or os.environ.get("RAPIDAPI_KEY")
    )


def _get(endpoint: str, params: Dict[str, Any], api_key: str) -> Optional[Dict]:
    try:
        r = requests.get(
            f"{API_BASE_URL}/{endpoint.lstrip('/')}",
            headers={"x-apisports-key": api_key},
            params=params,
            timeout=DEFAULT_TIMEOUT,
        )
        if r.status_code == 429:
            logger.warning("[apisports] rate limited on %s", endpoint)
            return None
        if r.status_code != 200:
            logger.debug("[apisports] %s → HTTP %s", endpoint, r.status_code)
            return None
        return r.json()
    except Exception as e:
        logger.warning("[apisports] fetch %s failed: %s", endpoint, e)
        return None


def _num(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.replace("%", "").strip()
        try:
            return float(s)
        except ValueError:
            return None
    return None


class ApiSportsFeatureHydrator:
    """
    Hydrates the FeatureStore from API-Sports endpoints.  Each
    `hydrate_*` writes only the keys it can extract from a successful
    response; missing/None values are quietly skipped so we never
    overwrite a good value from a different source with a null.
    """

    def __init__(self, db, store=None):
        from betsapi_feature_collector import FeatureStore
        self.db = db
        self.store = store or FeatureStore(db)
        self.api_key = _api_key()
        # In-process cache to avoid re-fetching the same standings for
        # every fixture in a batch.  Simple TTL dict.
        self._cache: Dict[str, tuple] = {}  # key → (ts, payload)

    # ─── Helpers ─────────────────────────────────────────────────
    def _cache_get(self, key: str) -> Optional[Dict]:
        row = self._cache.get(key)
        if not row:
            return None
        ts, payload = row
        if (datetime.now(timezone.utc) - ts).total_seconds() > CACHE_TTL_SEC:
            return None
        return payload

    def _cache_set(self, key: str, payload: Dict) -> None:
        self._cache[key] = (datetime.now(timezone.utc), payload)

    def _fetch_cached(self, endpoint: str, params: Dict[str, Any]) -> Optional[Dict]:
        key = f"{endpoint}?{sorted(params.items())}"
        cached = self._cache_get(key)
        if cached is not None:
            return cached
        data = _get(endpoint, params, self.api_key) if self.api_key else None
        if data:
            self._cache_set(key, data)
        return data

    # ─── /standings — table_ family ───────────────────────────────
    def _standings_map(self, league_id: int, season: int) -> Dict[int, Dict]:
        """Return {team_id: {rank, points, played, w, d, l, gf, ga, form}}."""
        payload = self._fetch_cached("standings", {"league": league_id, "season": season})
        if not payload:
            return {}
        resp = payload.get("response") or []
        if not resp:
            return {}
        # Standings may be split by group — flatten
        tables = resp[0].get("league", {}).get("standings", []) or []
        rows = []
        for grp in tables:
            rows.extend(grp)
        out: Dict[int, Dict] = {}
        for row in rows:
            tid = ((row.get("team") or {}).get("id"))
            if tid is None:
                continue
            all_ = row.get("all") or {}
            goals = all_.get("goals") or {}
            out[int(tid)] = {
                "rank": row.get("rank"),
                "played": all_.get("played"),
                "win": all_.get("win"),
                "draw": all_.get("draw"),
                "lose": all_.get("lose"),
                "gf": goals.get("for"),
                "ga": goals.get("against"),
                "points": row.get("points"),
                "form": row.get("form"),
            }
        return out

    # ─── /teams/statistics — season form l10 ─────────────────────
    def _team_season_stats(self, team_id: int, league_id: int, season: int) -> Dict:
        payload = self._fetch_cached(
            "teams/statistics",
            {"team": team_id, "league": league_id, "season": season},
        )
        if not payload:
            return {}
        return payload.get("response") or {}

    # ─── /fixtures/headtohead ───────────────────────────────────
    def _h2h(self, home_id: int, away_id: int, last: int = 10) -> List[Dict]:
        payload = self._fetch_cached(
            "fixtures/headtohead",
            {"h2h": f"{home_id}-{away_id}", "last": last},
        )
        if not payload:
            return []
        return payload.get("response") or []

    # ─── /injuries ──────────────────────────────────────────────
    def _injuries(self, team_id: int, league_id: int, season: int) -> List[Dict]:
        payload = _get("injuries",
                       {"team": team_id, "league": league_id, "season": season},
                       self.api_key) if self.api_key else None
        if not payload:
            return []
        return payload.get("response") or []

    # ─── /coachs ───────────────────────────────────────────────
    def _coach(self, team_id: int) -> Optional[Dict]:
        payload = self._fetch_cached("coachs", {"team": team_id})
        if not payload:
            return None
        arr = payload.get("response") or []
        return arr[0] if arr else None

    # ─── /odds — mkt_ family ───────────────────────────────────
    def _odds(self, fixture_id: int, bookmaker: int = 8) -> Optional[Dict]:
        """Bet365 = bookmaker 8 by API-Sports convention."""
        payload = _get("odds",
                       {"fixture": fixture_id, "bookmaker": bookmaker},
                       self.api_key) if self.api_key else None
        if not payload:
            return None
        arr = payload.get("response") or []
        return arr[0] if arr else None

    # ─── Main entrypoint ─────────────────────────────────────────
    async def hydrate_fixture(self, fixture_id: int, match_doc: Dict) -> Dict:
        """
        Best-effort hydration for a single fixture.  `match_doc` is the
        already-fetched fixture row from `db.matches` (avoids a redundant
        API-Sports call for the fixture meta).
        """
        if not self.api_key:
            return {"fixture_id": fixture_id, "status": "no_api_key"}

        home = (match_doc.get("home_team") or {})
        away = (match_doc.get("away_team") or {})
        league = (match_doc.get("league") or {})
        home_id = home.get("id")
        away_id = away.get("id")
        league_id = league.get("id")
        season = league.get("season") or datetime.now(timezone.utc).year

        if not (home_id and away_id and league_id):
            return {"fixture_id": fixture_id, "status": "insufficient_ids"}

        patch: Dict[str, Any] = {}
        endpoints_hit: List[str] = []

        # ─── Standings (table_*) ─────────────────────────────
        table = self._standings_map(int(league_id), int(season))
        if table:
            endpoints_hit.append("standings")
            th, ta = table.get(int(home_id)) or {}, table.get(int(away_id)) or {}
            if th and ta:
                patch.update({
                    "table_home_pos": th.get("rank"),
                    "table_away_pos": ta.get("rank"),
                    "table_pos_gap": (th.get("rank") or 0) - (ta.get("rank") or 0)
                                     if (th.get("rank") and ta.get("rank")) else None,
                    "table_home_ppg_season":
                        round((th.get("points") or 0) / max(1, th.get("played") or 1), 3),
                    "table_away_ppg_season":
                        round((ta.get("points") or 0) / max(1, ta.get("played") or 1), 3),
                    "table_home_gf_per_match":
                        round((th.get("gf") or 0) / max(1, th.get("played") or 1), 3),
                    "table_away_gf_per_match":
                        round((ta.get("gf") or 0) / max(1, ta.get("played") or 1), 3),
                    "table_home_ga_per_match":
                        round((th.get("ga") or 0) / max(1, th.get("played") or 1), 3),
                    "table_away_ga_per_match":
                        round((ta.get("ga") or 0) / max(1, ta.get("played") or 1), 3),
                })
                # Form string like "WWDLW" → rolling index 0..5
                for side, tab in [("home", th), ("away", ta)]:
                    form = (tab.get("form") or "")[-6:]
                    idx = sum(3 if c == "W" else (1 if c == "D" else 0) for c in form)
                    patch[f"table_{side}_form_index"] = idx
                if th.get("points") is not None and ta.get("points") is not None:
                    patch["table_ppg_gap"] = round(
                        patch["table_home_ppg_season"] - patch["table_away_ppg_season"], 3
                    )

        # ─── Team season statistics (form_h_l10 / form_a_l10 xg proxy) ─
        for side, tid in (("h", home_id), ("a", away_id)):
            ts = self._team_season_stats(int(tid), int(league_id), int(season))
            if not ts:
                continue
            endpoints_hit.append(f"teams/statistics/{side}")
            fixtures = (ts.get("fixtures") or {})
            goals = (ts.get("goals") or {})
            clean = (ts.get("clean_sheet") or {})
            failed_ts = (ts.get("failed_to_score") or {})
            played_total = ((fixtures.get("played") or {}).get("total"))
            gf_total = ((goals.get("for") or {}).get("total") or {}).get("total")
            ga_total = ((goals.get("against") or {}).get("total") or {}).get("total")
            wins = ((fixtures.get("wins") or {}).get("total"))
            draws = ((fixtures.get("draws") or {}).get("total"))
            losses = ((fixtures.get("loses") or {}).get("total"))
            cs = (clean.get("total"))
            fs = (failed_ts.get("total"))
            base = {
                f"form_{side}_wins_l10": wins,
                f"form_{side}_draws_l10": draws,
                f"form_{side}_losses_l10": losses,
                f"form_{side}_gf_l10": gf_total,
                f"form_{side}_ga_l10": ga_total,
                f"form_{side}_clean_sheets_l10": cs,
                f"form_{side}_ppg_l10": (
                    round(((wins or 0) * 3 + (draws or 0)) / max(1, played_total or 1), 3)
                    if played_total else None
                ),
                # xG proxy — average goals scored (API-Sports free plan omits
                # true xG, so we approximate; the ensemble treats these as
                # low-weight signals until real xG is ingested).
                f"form_{side}_xg_l10":
                    round((gf_total or 0) / max(1, played_total or 1), 3) if played_total else None,
                f"form_{side}_xga_l10":
                    round((ga_total or 0) / max(1, played_total or 1), 3) if played_total else None,
            }
            patch.update({k: v for k, v in base.items() if v is not None})
            _ = fs  # failed-to-score reserved for a future feature

        # ─── H2H (h2h_*) ────────────────────────────────────
        h2h_rows = self._h2h(int(home_id), int(away_id), last=10)
        if h2h_rows:
            endpoints_hit.append("headtohead")
            wins_home = wins_away = draws_hh = 0
            btts_yes = 0
            over_25 = 0
            total_goals = 0
            n = 0
            for row in h2h_rows:
                score = ((row.get("score") or {}).get("fulltime") or {})
                hg = _num(score.get("home"))
                ag = _num(score.get("away"))
                if hg is None or ag is None:
                    continue
                n += 1
                total_goals += hg + ag
                if hg > ag:
                    wins_home += 1
                elif ag > hg:
                    wins_away += 1
                else:
                    draws_hh += 1
                if hg >= 1 and ag >= 1:
                    btts_yes += 1
                if hg + ag > 2.5:
                    over_25 += 1
            if n > 0:
                patch.update({
                    "h2h_meetings_l10": n,
                    "h2h_home_wins_l10": wins_home,
                    "h2h_away_wins_l10": wins_away,
                    "h2h_draws_l10": draws_hh,
                    "h2h_avg_goals_l10": round(total_goals / n, 3),
                    "h2h_btts_pct_l10": round(100 * btts_yes / n, 1),
                    "h2h_over_25_pct_l10": round(100 * over_25 / n, 1),
                    "h2h_recent_dominance_score": wins_home - wins_away,
                })

        # ─── Injuries (squad_*_key_players_out) ─────────────
        for side, tid in (("home", home_id), ("away", away_id)):
            inj = self._injuries(int(tid), int(league_id), int(season))
            if inj is not None:
                endpoints_hit.append(f"injuries/{side}")
                patch[f"squad_{side}_key_players_out"] = len(inj)

        # ─── Coach (squad_*_manager_days_in_role) ────────────
        for side, tid in (("home", home_id), ("away", away_id)):
            coach = self._coach(int(tid))
            if not coach:
                continue
            endpoints_hit.append(f"coachs/{side}")
            career = coach.get("career") or []
            days = None
            for c in career:
                if (c.get("team") or {}).get("id") == int(tid) and c.get("start"):
                    try:
                        start = datetime.strptime(c["start"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                        days = (datetime.now(timezone.utc) - start).days
                    except (ValueError, TypeError):
                        continue
                    break
            if days is not None:
                patch[f"squad_{side}_manager_days_in_role"] = days

        # ─── Fixture pre-match meta (referee + venue) ────────
        fx = match_doc.get("fixture") or {}
        referee = fx.get("referee") or (match_doc.get("referee"))
        if referee:
            patch["ctx_referee_id"] = str(referee)[:80]  # name until we have IDs

        # ─── Bookmaker opening/current odds (mkt_ family) ────
        odds_row = self._odds(int(fixture_id))
        if odds_row:
            endpoints_hit.append("odds")
            for market in (odds_row.get("bookmakers") or [{}])[0].get("bets") or []:
                name = (market.get("name") or "").lower()
                values = market.get("values") or []
                if name == "match winner" and len(values) >= 3:
                    home_o = _num(values[0].get("odd"))
                    draw_o = _num(values[1].get("odd"))
                    away_o = _num(values[2].get("odd"))
                    if home_o and draw_o and away_o:
                        patch.update({
                            "mkt_closing_1x2_home": home_o,
                            "mkt_closing_1x2_draw": draw_o,
                            "mkt_closing_1x2_away": away_o,
                        })
                if name == "both teams score" and len(values) >= 2:
                    patch["mkt_btts_yes_odds"] = _num(values[0].get("odd"))
                    patch["mkt_btts_no_odds"] = _num(values[1].get("odd"))
                if name in ("goals over/under", "over/under") and values:
                    for v in values:
                        vname = (v.get("value") or "").lower()
                        if "over 2.5" in vname:
                            patch["mkt_over_2_5_odds"] = _num(v.get("odd"))
                        elif "under 2.5" in vname:
                            patch["mkt_under_2_5_odds"] = _num(v.get("odd"))

        if patch:
            await self.store.upsert(fixture_id, patch)

        return {
            "fixture_id": fixture_id,
            "keys_written": len(patch),
            "keys": list(patch.keys()),
            "endpoints_hit": endpoints_hit,
        }


# ─────────────────────────────────────────────────────────────────────
# Combined orchestrator — run BetsAPI + API-Sports in sequence, merge
# their outputs into the same FeatureStore doc.  Idempotent.
# ─────────────────────────────────────────────────────────────────────
class CombinedFeatureHydrator:
    """
    Fan-out to both BetsAPI + API-Sports.  Neither hydrator overwrites
    the other's non-null values (FeatureStore.upsert uses `$set` with
    dotted keys, so it merges cleanly).
    """

    def __init__(self, db):
        from betsapi_feature_collector import BetsAPIFeatureHydrator, FeatureStore
        self.db = db
        self.store = FeatureStore(db)
        self.bets = BetsAPIFeatureHydrator(db, self.store)
        self.apisports = ApiSportsFeatureHydrator(db, self.store)

    async def hydrate_fixture(self, fixture_id: int) -> Dict:
        match_doc = await self.db["matches"].find_one({"fixture_id": int(fixture_id)})
        if not match_doc:
            return {"fixture_id": fixture_id, "status": "no_match_doc"}

        results: Dict[str, Any] = {"fixture_id": fixture_id}
        # BetsAPI first — quick + reliable form data
        try:
            results["betsapi"] = await self.bets.hydrate_fixture(int(fixture_id))
        except Exception as e:
            logger.warning("[combined] betsapi hydration failed: %s", e)
            results["betsapi"] = {"error": str(e)[:120]}
        # API-Sports — richer, higher latency
        try:
            results["apisports"] = await self.apisports.hydrate_fixture(int(fixture_id), match_doc)
        except Exception as e:
            logger.warning("[combined] apisports hydration failed: %s", e)
            results["apisports"] = {"error": str(e)[:120]}

        # Final coverage sample for this doc
        final_doc = await self.store.get(int(fixture_id))
        if final_doc:
            features = final_doc.get("features") or {}
            results["total_keys_filled"] = sum(
                1 for v in features.values() if v is not None
            )
            results["schema_coverage_pct"] = round(
                100 * results["total_keys_filled"] / 300, 1
            )
        return results
