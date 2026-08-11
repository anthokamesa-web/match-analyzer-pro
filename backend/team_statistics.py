"""
Real Team Statistics Analyzer
Fetches and analyzes actual team performance data from API-Football
"""

import requests
import logging
from typing import Dict, List, Optional
from datetime import datetime, timezone
from collections import defaultdict
import os

logger = logging.getLogger(__name__)


class TeamStatisticsAnalyzer:
    """Analyzes real team statistics from API-Football"""
    
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.base_url = "https://v3.football.api-sports.io"
        self.cache = {}  # Cache to avoid repeated API calls
        
    def _make_request(self, endpoint: str, params: dict) -> Optional[dict]:
        """Make API request with proper headers"""
        headers = {"x-apisports-key": self.api_key}
        
        try:
            response = requests.get(
                f"{self.base_url}/{endpoint}",
                headers=headers,
                params=params,
                timeout=10
            )
            
            if response.status_code == 200:
                data = response.json()
                if data.get("response"):
                    return data["response"]
                # 200 with empty response = team simply has no stats payload
                # for this league/season (very common for lower tiers and
                # mid-season transitions). Demote to DEBUG to keep logs clean.
                logger.debug(
                    f"team_statistics: 200 with empty payload (endpoint={endpoint} params={params})"
                )
                return None

            # Real upstream errors (401/403/429/5xx) — keep at WARN.
            logger.warning(
                f"team_statistics: upstream {response.status_code} (endpoint={endpoint})"
            )
            return None
            
        except Exception as e:
            logger.error(f"API request error: {e}")
            return None
    
    def get_team_statistics(self, team_id: int, league_id: int, season: int = 2025) -> Dict:
        """
        Get comprehensive team statistics for the current season.

        Iter 134 — Heavily expanded.  We now extract everything API-Sports
        gives us under /teams/statistics including:
          - Per-venue splits (home / away matches, W-D-L, goals for / against)
          - Goal-timing distribution (1st-half vs 2nd-half scoring rates)
          - Clean-sheet + failed-to-score frequencies (home, away, total)
          - Biggest streaks (consecutive wins / loses)
        The legacy total-only fields are preserved so existing callers
        keep working unchanged.
        """
        cache_key = f"team_{team_id}_{league_id}_{season}"
        if cache_key in self.cache:
            return self.cache[cache_key]
        
        # Get team statistics
        stats_data = self._make_request("teams/statistics", {
            "team": team_id,
            "league": league_id,
            "season": season
        })
        
        if not stats_data or len(stats_data) == 0:
            logger.warning(f"No statistics found for team {team_id}")
            return self._get_default_stats()
        
        # API-Sports returns a single object here, not a list — but legacy
        # callers historically accessed [0].  Both shapes seen in the wild.
        if isinstance(stats_data, list):
            stats = stats_data[0]
        else:
            stats = stats_data

        fixtures = stats.get("fixtures", {}) or {}
        goals = stats.get("goals", {}) or {}
        clean_sheet = stats.get("clean_sheet", {}) or {}
        failed_to_score = stats.get("failed_to_score", {}) or {}
        biggest = stats.get("biggest", {}) or {}
        biggest_streak = biggest.get("streak", {}) or {}

        # ── Legacy totals (unchanged) ──────────────────────────────
        form_str = stats.get("form", "") or ""
        form_score = self._calculate_form_score(form_str)
        goals_for_total = ((goals.get("for") or {}).get("total") or {}).get("total", 0) or 0
        goals_against_total = ((goals.get("against") or {}).get("total") or {}).get("total", 0) or 0
        matches_played = ((fixtures.get("played") or {}).get("total")) or 1
        avg_goals_for = goals_for_total / max(matches_played, 1)
        avg_goals_against = goals_against_total / max(matches_played, 1)
        wins  = ((fixtures.get("wins")  or {}).get("total")) or 0
        draws = ((fixtures.get("draws") or {}).get("total")) or 0
        losses = ((fixtures.get("loses") or {}).get("total")) or 0
        win_rate = wins / max(matches_played, 1) if matches_played > 0 else 0

        # ── Home / away splits (Iter 134) ──────────────────────────
        home_played = (fixtures.get("played") or {}).get("home") or 0
        away_played = (fixtures.get("played") or {}).get("away") or 0
        home_wins   = (fixtures.get("wins")   or {}).get("home") or 0
        home_draws  = (fixtures.get("draws")  or {}).get("home") or 0
        home_losses = (fixtures.get("loses")  or {}).get("home") or 0
        away_wins   = (fixtures.get("wins")   or {}).get("away") or 0
        away_draws  = (fixtures.get("draws")  or {}).get("away") or 0
        away_losses = (fixtures.get("loses")  or {}).get("away") or 0

        home_goals_for     = ((goals.get("for")     or {}).get("total") or {}).get("home") or 0
        away_goals_for     = ((goals.get("for")     or {}).get("total") or {}).get("away") or 0
        home_goals_against = ((goals.get("against") or {}).get("total") or {}).get("home") or 0
        away_goals_against = ((goals.get("against") or {}).get("total") or {}).get("away") or 0

        # ── Goal-timing distribution (HT vs 2nd half) ──────────────
        # API-Sports gives buckets keyed "0-15", "16-30", "31-45", "46-60",
        # "61-75", "76-90", "91-105", "106-120" each with {total, percentage}.
        gf_minute = (goals.get("for") or {}).get("minute") or {}
        ga_minute = (goals.get("against") or {}).get("minute") or {}
        FIRST_HALF_BUCKETS  = ["0-15", "16-30", "31-45"]
        SECOND_HALF_BUCKETS = ["46-60", "61-75", "76-90"]

        def _sum_bucket_totals(minute_map: Dict, buckets) -> int:
            total = 0
            for b in buckets:
                total += int((minute_map.get(b) or {}).get("total") or 0)
            return total

        gf_ht  = _sum_bucket_totals(gf_minute, FIRST_HALF_BUCKETS)
        gf_2h  = _sum_bucket_totals(gf_minute, SECOND_HALF_BUCKETS)
        ga_ht  = _sum_bucket_totals(ga_minute, FIRST_HALF_BUCKETS)
        ga_2h  = _sum_bucket_totals(ga_minute, SECOND_HALF_BUCKETS)

        gf_known_total = max(gf_ht + gf_2h, 1)
        ga_known_total = max(ga_ht + ga_2h, 1)
        gf_ht_share = gf_ht / gf_known_total
        gf_2h_share = gf_2h / gf_known_total
        ga_ht_share = ga_ht / ga_known_total
        ga_2h_share = ga_2h / ga_known_total

        # ── Clean-sheet / failed-to-score rates ────────────────────
        cs_home = (clean_sheet.get("home") or 0)
        cs_away = (clean_sheet.get("away") or 0)
        cs_total = (clean_sheet.get("total") or 0)
        fts_home = (failed_to_score.get("home") or 0)
        fts_away = (failed_to_score.get("away") or 0)
        fts_total = (failed_to_score.get("total") or 0)

        result = {
            "team_id": team_id,
            "matches_played": matches_played,
            "wins": wins,
            "draws": draws,
            "losses": losses,
            "goals_for": goals_for_total,
            "goals_against": goals_against_total,
            "goal_difference": goals_for_total - goals_against_total,
            "avg_goals_for": round(avg_goals_for, 2),
            "avg_goals_against": round(avg_goals_against, 2),
            "win_rate": round(win_rate, 3),
            "form_score": form_score,
            "form_string": form_str,

            # ── Iter 134 expansion ────
            "home_played": home_played,
            "away_played": away_played,
            "home_wins": home_wins,
            "home_draws": home_draws,
            "home_losses": home_losses,
            "home_win_rate": round(home_wins / max(home_played, 1), 3),
            "away_wins": away_wins,
            "away_draws": away_draws,
            "away_losses": away_losses,
            "away_win_rate": round(away_wins / max(away_played, 1), 3),

            "home_goals_for_avg": round(home_goals_for / max(home_played, 1), 2),
            "home_goals_against_avg": round(home_goals_against / max(home_played, 1), 2),
            "away_goals_for_avg": round(away_goals_for / max(away_played, 1), 2),
            "away_goals_against_avg": round(away_goals_against / max(away_played, 1), 2),

            "gf_ht_share": round(gf_ht_share, 3),    # fraction of goals scored 0-45
            "gf_2h_share": round(gf_2h_share, 3),    # fraction of goals scored 46-90
            "ga_ht_share": round(ga_ht_share, 3),    # fraction of goals conceded 0-45
            "ga_2h_share": round(ga_2h_share, 3),    # fraction of goals conceded 46-90
            "ht_goals_for_avg":  round(gf_ht / max(matches_played, 1), 2),
            "ht_goals_against_avg": round(ga_ht / max(matches_played, 1), 2),
            "second_half_goals_for_avg": round(gf_2h / max(matches_played, 1), 2),
            "second_half_goals_against_avg": round(ga_2h / max(matches_played, 1), 2),

            "clean_sheet_home": cs_home,
            "clean_sheet_away": cs_away,
            "clean_sheet_total": cs_total,
            "clean_sheet_rate_home": round(cs_home / max(home_played, 1), 3),
            "clean_sheet_rate_away": round(cs_away / max(away_played, 1), 3),
            "clean_sheet_rate_total": round(cs_total / max(matches_played, 1), 3),
            "failed_to_score_home": fts_home,
            "failed_to_score_away": fts_away,
            "failed_to_score_total": fts_total,
            "failed_to_score_rate_total": round(fts_total / max(matches_played, 1), 3),

            "biggest_win_streak":  biggest_streak.get("wins") or 0,
            "biggest_loss_streak": biggest_streak.get("loses") or 0,
            "biggest_draw_streak": biggest_streak.get("draws") or 0,
        }
        
        self.cache[cache_key] = result
        return result
    
    def get_recent_matches(self, team_id: int, last_n: int = 8,
                            upcoming_league: Optional[Dict] = None,
                            min_weight: float = 0.25) -> List[Dict]:
        """Get last N matches for a team, filtered by competition context.

        Iter 275n — When `upcoming_league` is provided the historical
        list is filtered to keep matches whose competition context
        carries at least `min_weight` toward the upcoming fixture.
        This stops international friendlies (weight 0.15 vs LEAGUE)
        from contaminating competitive league-form calculations.  When
        `upcoming_league` is None we fall back to the original
        friendly-blind behaviour to preserve callers that haven't been
        threaded through yet.
        """
        cache_key = f"recent_{team_id}_{last_n}_{(upcoming_league or {}).get('id')}"
        if cache_key in self.cache:
            return self.cache[cache_key]

        # Pull a larger window when filtering — we may drop some friendlies.
        fetch_n = last_n * 2 if upcoming_league else last_n
        matches = self._make_request("fixtures", {
            "team": team_id,
            "last": fetch_n,
        })

        if not matches:
            return []

        upcoming_ctx = None
        if upcoming_league is not None:
            try:
                from competition_context import classify_context, relevance_weight
                upcoming_ctx = classify_context({"league": upcoming_league})
            except Exception:
                upcoming_ctx = None

        results = []
        for match in matches:
            home_goals = match["goals"]["home"]
            away_goals = match["goals"]["away"]
            home_id = match["teams"]["home"]["id"]
            match_league = match.get("league") or {}

            # Determine result from team's perspective
            if home_id == team_id:
                if home_goals > away_goals:
                    result = "W"
                    gd = home_goals - away_goals
                elif home_goals < away_goals:
                    result = "L"
                    gd = home_goals - away_goals
                else:
                    result = "D"
                    gd = 0
                goals_for = home_goals
                goals_against = away_goals
            else:
                if away_goals > home_goals:
                    result = "W"
                    gd = away_goals - home_goals
                elif away_goals < home_goals:
                    result = "L"
                    gd = away_goals - home_goals
                else:
                    result = "D"
                    gd = 0
                goals_for = away_goals
                goals_against = home_goals

            row = {
                "result": result,
                "goals_for": goals_for,
                "goals_against": goals_against,
                "goal_difference": gd,
                "league": match_league,
            }
            if upcoming_ctx:
                try:
                    ctx = classify_context({"league": match_league})
                    w = relevance_weight(ctx, upcoming_ctx)
                    row["_ctx"] = ctx
                    row["_form_weight"] = w
                    if w < min_weight:
                        continue  # too irrelevant — skip
                except Exception:
                    pass

            results.append(row)

        # Slice back down to the requested last_n after filtering.
        results = results[:last_n]
        self.cache[cache_key] = results
        return results
    
    def _calculate_form_score(self, form_string: str) -> float:
        """
        Calculate form score from form string (e.g., "WWDLW")
        W = 3 points, D = 1 point, L = 0 points
        Returns weighted average with recent matches having more weight
        """
        
        if not form_string:
            return 1.5  # Neutral
        
        points = {"W": 3, "D": 1, "L": 0}
        total = 0
        weight_sum = 0
        
        for i, result in enumerate(form_string):
            weight = len(form_string) - i  # Recent matches have higher weight
            total += points.get(result, 1) * weight
            weight_sum += weight
        
        if weight_sum == 0:
            return 1.5
        
        # Normalize to 0-3 scale
        return total / weight_sum
    
    def _get_default_stats(self) -> Dict:
        """Return default stats when API data unavailable"""
        return {
            "team_id": 0,
            "matches_played": 10,
            "wins": 3,
            "draws": 4,
            "losses": 3,
            "goals_for": 12,
            "goals_against": 12,
            "goal_difference": 0,
            "avg_goals_for": 1.2,
            "avg_goals_against": 1.2,
            "win_rate": 0.3,
            "form_score": 1.5,
            "form_string": "DWDWL",
            # Iter 134 — neutral defaults so context nudges no-op
            # without API data rather than crashing or skewing.
            "home_played": 5,    "away_played": 5,
            "home_wins": 2,      "home_draws": 2,  "home_losses": 1,  "home_win_rate": 0.40,
            "away_wins": 1,      "away_draws": 2,  "away_losses": 2,  "away_win_rate": 0.20,
            "home_goals_for_avg": 1.4, "home_goals_against_avg": 1.0,
            "away_goals_for_avg": 1.0, "away_goals_against_avg": 1.4,
            "gf_ht_share": 0.42, "gf_2h_share": 0.58,
            "ga_ht_share": 0.42, "ga_2h_share": 0.58,
            "ht_goals_for_avg": 0.50, "ht_goals_against_avg": 0.50,
            "second_half_goals_for_avg": 0.70, "second_half_goals_against_avg": 0.70,
            "clean_sheet_home": 1, "clean_sheet_away": 1, "clean_sheet_total": 2,
            "clean_sheet_rate_home": 0.20, "clean_sheet_rate_away": 0.20, "clean_sheet_rate_total": 0.20,
            "failed_to_score_home": 1, "failed_to_score_away": 2, "failed_to_score_total": 3,
            "failed_to_score_rate_total": 0.30,
            "biggest_win_streak": 2, "biggest_loss_streak": 2, "biggest_draw_streak": 2,
        }
    
    def calculate_team_strength(self, stats: Dict) -> Dict:
        """
        Calculate comprehensive team strength metrics
        Returns attack and defense ratings on 0-2 scale
        """
        
        # Attack strength (based on goals scored)
        # Average team scores ~1.3 goals per game
        attack_rating = stats["avg_goals_for"] / 1.3
        attack_rating = max(0.3, min(2.5, attack_rating))  # Cap between 0.3 and 2.5
        
        # Defense strength (based on goals conceded)
        # Lower is better, so we invert it
        defense_rating = 1.3 / max(stats["avg_goals_against"], 0.5)
        defense_rating = max(0.3, min(2.5, defense_rating))
        
        # Form multiplier (0.7 to 1.3)
        form_multiplier = 0.7 + (stats["form_score"] / 3) * 0.6
        
        # Win rate multiplier
        win_multiplier = 0.8 + (stats["win_rate"] * 0.4)
        
        return {
            "attack_rating": round(attack_rating * form_multiplier, 2),
            "defense_rating": round(defense_rating * form_multiplier, 2),
            "form_multiplier": round(form_multiplier, 2),
            "win_multiplier": round(win_multiplier, 2),
            "overall_strength": round((attack_rating + defense_rating) / 2 * form_multiplier, 2)
        }
    
    def get_head_to_head(self, team1_id: int, team2_id: int, last_n: int = 5) -> Dict:
        """Get head-to-head statistics between two teams.

        Iter 110 — Returns the full set of fields consumed by
        `match_enrichment.fetch_real_h2h` and the MatchDetailsPage:
        `matches_played`, `home_wins` (= team1_wins), `away_wins`,
        `draws`, `avg_total_goals`, `btts_pct`, `over_2_5_pct`,
        `last_meetings` (last N).  The previous shape used different
        keys, so the H2H card always rendered as 0/0/0.
        """
        cache_key = f"h2h_{team1_id}_{team2_id}"
        if cache_key in self.cache:
            return self.cache[cache_key]

        h2h_data = self._make_request("fixtures/headtohead", {
            "h2h": f"{team1_id}-{team2_id}",
            "last": last_n
        })

        if not h2h_data:
            return {
                "matches_played": 0,
                "home_wins": 0,
                "away_wins": 0,
                "draws": 0,
                "avg_total_goals": 0.0,
                "btts_pct": 0.0,
                "over_2_5_pct": 0.0,
                "last_meetings": [],
                # Legacy keys for any older callers
                "matches": 0,
                "team1_wins": 0,
                "team2_wins": 0,
                "avg_goals": 0.0,
            }

        team1_wins = 0
        team2_wins = 0
        draws = 0
        total_goals = 0
        btts_count = 0
        over_25_count = 0
        last_meetings: List[Dict] = []

        for match in h2h_data:
            home_goals = int((match.get("goals") or {}).get("home") or 0)
            away_goals = int((match.get("goals") or {}).get("away") or 0)
            home_id = ((match.get("teams") or {}).get("home") or {}).get("id")
            home_name = ((match.get("teams") or {}).get("home") or {}).get("name")
            away_name = ((match.get("teams") or {}).get("away") or {}).get("name")
            kickoff = (match.get("fixture") or {}).get("date")

            total_goals += home_goals + away_goals
            if home_goals >= 1 and away_goals >= 1:
                btts_count += 1
            if home_goals + away_goals >= 3:
                over_25_count += 1

            if home_goals > away_goals:
                outcome = "home"
                if home_id == team1_id:
                    team1_wins += 1
                else:
                    team2_wins += 1
            elif away_goals > home_goals:
                outcome = "away"
                if home_id == team1_id:
                    team2_wins += 1
                else:
                    team1_wins += 1
            else:
                outcome = "draw"
                draws += 1

            last_meetings.append({
                "date": kickoff,
                "home_team": home_name,
                "away_team": away_name,
                "score": f"{home_goals}-{away_goals}",
                "outcome": outcome,
            })

        matches = len(h2h_data)
        result = {
            "matches_played": matches,
            "home_wins": team1_wins,
            "away_wins": team2_wins,
            "draws": draws,
            "avg_total_goals": round(total_goals / max(matches, 1), 2),
            "btts_pct": round(100.0 * btts_count / max(matches, 1), 1),
            "over_2_5_pct": round(100.0 * over_25_count / max(matches, 1), 1),
            "last_meetings": last_meetings,
            # Legacy keys for any older callers (kept for back-compat)
            "matches": matches,
            "team1_wins": team1_wins,
            "team2_wins": team2_wins,
            "avg_goals": round(total_goals / max(matches, 1), 2),
        }

        self.cache[cache_key] = result
        return result


# Global instance
stats_analyzer = None

def get_stats_analyzer(api_key: str) -> TeamStatisticsAnalyzer:
    """Get or create stats analyzer instance"""
    global stats_analyzer
    if stats_analyzer is None:
        stats_analyzer = TeamStatisticsAnalyzer(api_key)
    return stats_analyzer
