"""
Iter 134b — League Pressure Data Provider.

Pulls league standings + form trajectory and turns them into a single
`league_pressure_score` per team.

Primary source: API-Sports `/standings` endpoint (same RapidAPI key
used elsewhere — reliable, JSON, rate-limited but not blocked).
Fallback: Aiscore HTML scrape (often 403s — best effort only).

Goals:
  - NEVER break the prediction pipeline if both sources fail — every
    public method returns `None` on failure.
  - Cache aggressively (12h TTL) in `db.aiscore_cache` so we don't
    hammer the upstream and we survive rate-limits.

Pressure score (0..1):
  Combines three signals:
    1. Distance to relegation zone (closer = more pressure)
    2. Distance to European spots (closer = more pressure)
    3. Form trajectory of last 5 (struggling teams need points)
  Aggregated, then amplified by remaining-games multiplier.
  A high pressure team is well-motivated → small positive nudge for
  Win/DC/DNB on that team.

Usage:
    provider = AiscoreDataProvider(db)
    pressure = await provider.get_league_pressure(team_name, league_name)
"""
import asyncio
import logging
import os
import re
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

AISCORE_BASE = "https://www.aiscore.com"
APISPORTS_BASE = "https://v3.football.api-sports.io"
CACHE_TTL_HOURS = 12

# League-name → API-Sports league_id map for the leagues we serve.
APISPORTS_LEAGUE_IDS = {
    "premier league": 39,
    "la liga": 140,
    "laliga": 140,
    "serie a": 135,
    "bundesliga": 78,
    "ligue 1": 61,
    "primeira liga": 94,
    "liga portugal": 94,
    "eredivisie": 88,
    "championship": 40,
    "uefa champions league": 2,
    "champions league": 2,
    "uefa europa league": 3,
    "europa league": 3,
    "uefa europa conference league": 848,
    "conference league": 848,
    "mls": 253,
    "major league soccer": 253,
    "brasileirao": 71,
    "serie a brasil": 71,
}

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


def _norm_team_name(s: str) -> str:
    """Normalise a team name for matching: lowercase, strip diacritics-ish,
    drop common suffixes (FC / CF / SC / AFC) so 'Aston Villa FC' matches
    'Aston Villa'."""
    if not s:
        return ""
    s = s.lower().strip()
    s = re.sub(r"[^\w\s]", "", s)
    s = re.sub(r"\b(fc|cf|sc|afc|ac|cd|cs|club)\b", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


class AiscoreDataProvider:
    """Scrapes standings + form from Aiscore. All methods are non-throwing
    — a failure returns `None`/empty so callers can no-op cleanly."""

    def __init__(self, db):
        self.db = db
        self._mem_cache: Dict[str, Dict[str, Any]] = {}  # process-local hot cache

    # ──────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────
    async def get_league_pressure(
        self, team_name: str, league_name: str
    ) -> Optional[Dict[str, Any]]:
        """Returns pressure context for `team_name` inside `league_name`,
        or None when standings could not be resolved."""
        try:
            standings = await self._get_standings_cached(league_name)
            if not standings or not standings.get("rows"):
                return None
            row = self._match_team_row(standings["rows"], team_name)
            if not row:
                return None
            return self._compute_pressure(row, standings)
        except Exception as e:
            logger.debug(f"aiscore pressure failed for {team_name}/{league_name}: {e}")
            return None

    # ──────────────────────────────────────────────────────────────────
    # Standings fetch + cache
    # ──────────────────────────────────────────────────────────────────
    async def _get_standings_cached(self, league_name: str) -> Optional[Dict[str, Any]]:
        key = _norm_team_name(league_name)
        if not key:
            return None

        # Hot cache (per-process, this run)
        if key in self._mem_cache:
            return self._mem_cache[key]

        # Mongo cache
        try:
            doc = await self.db.aiscore_cache.find_one(
                {"key": key}, {"_id": 0}
            )
            if doc:
                fetched_at = doc.get("fetched_at")
                if fetched_at:
                    try:
                        dt = datetime.fromisoformat(fetched_at)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                        age = datetime.now(timezone.utc) - dt
                        if age < timedelta(hours=CACHE_TTL_HOURS):
                            payload = doc.get("payload") or None
                            self._mem_cache[key] = payload
                            return payload
                    except Exception:
                        pass
        except Exception as e:
            logger.debug(f"aiscore cache read failed: {e}")

        # Fresh fetch
        payload = await self._fetch_standings(league_name)
        # Only cache successful fetches — caching None freezes failure
        # state for 12h and prevents recovery when the upstream comes
        # back online (or when RAPIDAPI_KEY wasn't loaded at the first
        # attempt).
        if payload and payload.get("rows"):
            try:
                await self.db.aiscore_cache.update_one(
                    {"key": key},
                    {"$set": {
                        "key": key,
                        "league_name": league_name,
                        "payload": payload,
                        "fetched_at": datetime.now(timezone.utc).isoformat(),
                    }},
                    upsert=True,
                )
            except Exception as e:
                logger.debug(f"aiscore cache write failed: {e}")
            self._mem_cache[key] = payload
        return payload

    async def _fetch_standings(self, league_name: str) -> Optional[Dict[str, Any]]:
        """Tries API-Sports `/standings` first (reliable JSON), falls back
        to Aiscore HTML scrape (often 403s).  Returns `{rows: [...],
        total_teams}` or `None`."""
        # Primary: API-Sports
        payload = await self._fetch_standings_apisports(league_name)
        if payload and payload.get("rows"):
            return payload
        # Fallback: Aiscore HTML
        return await self._fetch_standings_aiscore(league_name)

    async def _fetch_standings_apisports(
        self, league_name: str
    ) -> Optional[Dict[str, Any]]:
        key = _norm_team_name(league_name)
        league_id = None
        for needle, lid in APISPORTS_LEAGUE_IDS.items():
            if needle in key or key in needle:
                league_id = lid
                break
        if not league_id:
            return None
        api_key = os.environ.get("RAPIDAPI_KEY", "")
        if not api_key:
            return None
        season = 2025
        try:
            async with httpx.AsyncClient(
                timeout=8.0, headers={"x-apisports-key": api_key}
            ) as client:
                resp = await client.get(
                    f"{APISPORTS_BASE}/standings",
                    params={"league": league_id, "season": season},
                )
                if resp.status_code != 200:
                    return None
                data = resp.json()
                arr = data.get("response") or []
                if not arr:
                    return None
                league_obj = (arr[0] or {}).get("league") or {}
                standings_groups = league_obj.get("standings") or []
                if not standings_groups:
                    return None
                # Some leagues return multiple groups (e.g. group stages).
                # Flatten into a single ordered list.
                flat = []
                for grp in standings_groups:
                    if isinstance(grp, list):
                        flat.extend(grp)
                if not flat:
                    return None
                rows = []
                for entry in flat:
                    if not isinstance(entry, dict):
                        continue
                    team = entry.get("team") or {}
                    all_stats = entry.get("all") or {}
                    form = entry.get("form") or ""
                    rows.append({
                        "position": int(entry.get("rank") or 0),
                        "team_name": team.get("name") or "",
                        "team_id": int(team.get("id") or 0),
                        "played": int(all_stats.get("played") or 0),
                        "wins": int(all_stats.get("win") or 0),
                        "draws": int(all_stats.get("draw") or 0),
                        "losses": int(all_stats.get("lose") or 0),
                        "points": int(entry.get("points") or 0),
                        "form_string": (form or "")[-5:],
                    })
                return {
                    "rows": rows,
                    "total_teams": len(rows),
                    "source": "api-sports",
                }
        except (httpx.HTTPError, asyncio.TimeoutError) as e:
            logger.debug(f"api-sports standings net err {league_name}: {e}")
            return None
        except Exception as e:
            logger.debug(f"api-sports standings failed {league_name}: {e}")
            return None

    async def _fetch_standings_aiscore(
        self, league_name: str
    ) -> Optional[Dict[str, Any]]:
        """Hits Aiscore search → resolves a league URL → parses standings
        table.  Returns `{rows: [...], total_teams, season}` or `None`."""
        try:
            async with httpx.AsyncClient(
                headers=_HEADERS, timeout=8.0, follow_redirects=True
            ) as client:
                league_url = await self._resolve_league_url(client, league_name)
                if not league_url:
                    return None
                # Most Aiscore league URLs are of the form
                # /football/league/<slug>-<id> — standings tab is
                # typically at the same URL with `?tab=standings` or via
                # the inline table on the home tab.
                resp = await client.get(league_url)
                if resp.status_code != 200:
                    return None
                rows = self._parse_standings_html(resp.text)
                if not rows:
                    return None
                return {
                    "rows": rows,
                    "total_teams": len(rows),
                    "source_url": league_url,
                }
        except (httpx.HTTPError, asyncio.TimeoutError) as e:
            logger.debug(f"aiscore fetch network err for {league_name}: {e}")
            return None
        except Exception as e:
            logger.debug(f"aiscore fetch failed for {league_name}: {e}")
            return None

    async def _resolve_league_url(
        self, client: httpx.AsyncClient, league_name: str
    ) -> Optional[str]:
        """Try Aiscore search to find the league URL.  Falls back to a
        hard-coded slug map for the biggest competitions so we don't
        rely on search being responsive."""
        slug_map = {
            "premier league": "/football/league/premier-league-39",
            "la liga": "/football/league/laliga-140",
            "serie a": "/football/league/serie-a-135",
            "bundesliga": "/football/league/bundesliga-78",
            "ligue 1": "/football/league/ligue-1-61",
            "liga portugal": "/football/league/primeira-liga-94",
            "primeira liga": "/football/league/primeira-liga-94",
            "eredivisie": "/football/league/eredivisie-88",
            "championship": "/football/league/championship-40",
            "uefa champions league": "/football/league/champions-league-2",
            "champions league": "/football/league/champions-league-2",
            "uefa europa league": "/football/league/europa-league-3",
            "europa league": "/football/league/europa-league-3",
            "uefa europa conference league": "/football/league/conference-league-848",
            "conference league": "/football/league/conference-league-848",
            "mls": "/football/league/major-league-soccer-253",
            "major league soccer": "/football/league/major-league-soccer-253",
        }
        key = _norm_team_name(league_name)
        for needle, slug in slug_map.items():
            if needle in key or key in needle:
                return AISCORE_BASE + slug

        # Fallback: try search endpoint (best-effort)
        try:
            url = f"{AISCORE_BASE}/search?q={quote_plus(league_name)}"
            resp = await client.get(url)
            if resp.status_code != 200:
                return None
            soup = BeautifulSoup(resp.text, "html.parser")
            link = soup.find("a", href=re.compile(r"/football/league/[\w\-\d]+"))
            if link and link.get("href"):
                href = link["href"]
                if not href.startswith("http"):
                    href = AISCORE_BASE + href
                return href
        except Exception:
            pass
        return None

    # ──────────────────────────────────────────────────────────────────
    # HTML parsing
    # ──────────────────────────────────────────────────────────────────
    def _parse_standings_html(self, html: str) -> List[Dict[str, Any]]:
        """Best-effort parser.  Looks for the first <table> whose <th>
        row contains "P" / "W" / "D" / "L" / "Pts" — that's the
        standings table in every Aiscore league page."""
        try:
            soup = BeautifulSoup(html, "html.parser")
            for tbl in soup.find_all("table"):
                head = tbl.find("thead")
                if not head:
                    continue
                head_txt = head.get_text(" ", strip=True).lower()
                if not ("pts" in head_txt and "w" in head_txt and "l" in head_txt):
                    continue
                rows = []
                body = tbl.find("tbody") or tbl
                for tr in body.find_all("tr"):
                    cells = [td.get_text(" ", strip=True) for td in tr.find_all(["td", "th"])]
                    if len(cells) < 6:
                        continue
                    # Heuristic: position is the first numeric cell, team
                    # name is the first non-numeric cell, points is the
                    # last numeric cell.
                    nums = [c for c in cells if c.isdigit()]
                    if len(nums) < 5:
                        continue
                    team_name = None
                    for c in cells:
                        if not c.isdigit() and len(c) >= 2 and not re.fullmatch(r"[\d\s\-:]+", c):
                            team_name = c
                            break
                    if not team_name:
                        continue
                    try:
                        position = int(nums[0])
                        played = int(nums[1])
                        wins = int(nums[2])
                        draws = int(nums[3])
                        losses = int(nums[4])
                        points = int(nums[-1])
                    except Exception:
                        continue
                    # Try to find a form cell — class often contains
                    # 'form'.
                    form_string = ""
                    for td in tr.find_all("td"):
                        cls = " ".join(td.get("class", []))
                        if "form" in cls.lower():
                            wdl = [a.get_text(strip=True)[:1].upper()
                                   for a in td.find_all(["span", "div", "a"])
                                   if a.get_text(strip=True)]
                            form_string = "".join(c for c in wdl if c in "WDL")[-5:]
                            break
                    rows.append({
                        "position": position,
                        "team_name": team_name,
                        "played": played,
                        "wins": wins,
                        "draws": draws,
                        "losses": losses,
                        "points": points,
                        "form_string": form_string,
                    })
                if rows:
                    return rows
            return []
        except Exception as e:
            logger.debug(f"aiscore parse failed: {e}")
            return []

    def _match_team_row(
        self, rows: List[Dict[str, Any]], team_name: str
    ) -> Optional[Dict[str, Any]]:
        target = _norm_team_name(team_name)
        if not target:
            return None
        # Exact-match first, then containment.
        for r in rows:
            if _norm_team_name(r.get("team_name", "")) == target:
                return r
        for r in rows:
            rn = _norm_team_name(r.get("team_name", ""))
            if not rn:
                continue
            if target in rn or rn in target:
                return r
        return None

    # ──────────────────────────────────────────────────────────────────
    # Pressure computation
    # ──────────────────────────────────────────────────────────────────
    def _compute_pressure(
        self, row: Dict[str, Any], standings: Dict[str, Any]
    ) -> Dict[str, Any]:
        total = max(int(standings.get("total_teams") or 0), 1)
        pos = int(row.get("position") or 0) or total // 2
        played = int(row.get("played") or 0)
        # Typical league season = 38 games (top 5) / 34 (Bundesliga,
        # Eredivisie) — we approximate from played + remaining ratio.
        season_len = 38
        games_remaining = max(season_len - played, 0)

        # Distance to relegation: the last 3 spots are typically the
        # relegation zone.  If team is ≤4 spots from there, pressure rises.
        relegation_line = total - 3
        dist_to_releg = relegation_line - pos  # positive = safe, neg = in zone
        # Map to 0..1: in the zone = 1.0 pressure, 6+ above = ~0.2
        releg_p = max(0.0, min(1.0, (6 - dist_to_releg) / 8))
        if dist_to_releg <= 0:
            releg_p = 1.0
        near_relegation = dist_to_releg <= 2

        # Distance to European spots: top 4 = UCL, 5-6 = EL/ECL.
        # If a team is just outside (5-9th), they're chasing — high motivation.
        europe_line = 6
        dist_to_eu = pos - europe_line     # positive = chasing, neg = inside
        chase_p = 0.0
        if 1 <= dist_to_eu <= 6:
            chase_p = max(0.0, min(1.0, (7 - dist_to_eu) / 7))
        in_european_chase = 1 <= dist_to_eu <= 4

        # Form trajectory: count Ls in last 5.
        form = row.get("form_string", "")
        form_p = 0.0
        if form:
            losses_recent = sum(1 for c in form if c == "L")
            wins_recent = sum(1 for c in form if c == "W")
            # 4+ losses → 1.0, all wins → 0.0
            form_p = max(0.0, min(1.0, (losses_recent - wins_recent + 3) / 6))

        # Aggregate.  Games-remaining multiplier: with 3 games left
        # everything is amplified (do-or-die), with 25 games left it's
        # background noise.
        gr_multiplier = max(0.6, min(1.4, 1.0 + (10 - games_remaining) / 25))
        score = ((releg_p * 0.45) + (chase_p * 0.30) + (form_p * 0.25)) * gr_multiplier
        score = max(0.0, min(1.0, score))

        return {
            "score": round(score, 3),
            "position": pos,
            "points": int(row.get("points") or 0),
            "played": played,
            "games_remaining": games_remaining,
            "form_string": form,
            "near_relegation": near_relegation,
            "in_european_chase": in_european_chase,
            "total_teams": total,
        }


_singleton_provider: Optional[AiscoreDataProvider] = None


def get_aiscore_provider(db) -> AiscoreDataProvider:
    """Lazy singleton — share the in-memory cache across all callers in
    the same process."""
    global _singleton_provider
    if _singleton_provider is None or _singleton_provider.db is not db:
        _singleton_provider = AiscoreDataProvider(db)
    return _singleton_provider
