"""
Comprehensive Match Analysis Engine
Provides detailed breakdown of predictions with all factors considered
"""

import logging
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone

logger = logging.getLogger(__name__)


class MatchAnalyzer:
    """Generates comprehensive match analysis with explanations"""
    
    def __init__(self, db=None):
        self.db = db
    
    async def generate_comprehensive_analysis(
        self,
        match: Dict,
        home_form: Dict,
        away_form: Dict,
        h2h: Dict,
        home_standings: Dict,
        away_standings: Dict,
        prediction_data: Dict,
        injuries: Optional[Dict] = None,
    ) -> Dict:
        """
        Generate comprehensive analysis explaining the prediction
        
        Includes:
        - Head-to-head analysis
        - Team form analysis (home/away specific)
        - League position and motivation
        - Attack vs Defense strength
        - Key factors and injuries (placeholder)
        - Weather impact (placeholder)
        - Expert commentary
        """
        
        home_team_name = match["home_team"]["name"]
        away_team_name = match["away_team"]["name"]
        
        # 1. HEAD-TO-HEAD ANALYSIS
        h2h_analysis = self._analyze_h2h(h2h, home_team_name, away_team_name)
        
        # 2. FORM ANALYSIS (Home & Away specific)
        home_form_analysis = self._analyze_team_form(home_form, home_team_name, is_home=True)
        away_form_analysis = self._analyze_team_form(away_form, away_team_name, is_home=False)
        
        # 3. LEAGUE POSITION & MOTIVATION
        standings_analysis = self._analyze_standings(home_standings, away_standings, home_team_name, away_team_name)
        
        # 4. ATTACK vs DEFENSE MATCHUP
        matchup_analysis = self._analyze_attack_defense_matchup(home_form, away_form)
        
        # 5. KEY FACTORS
        key_factors = self._identify_key_factors(
            home_form, away_form, h2h, home_standings, away_standings, prediction_data
        )
        
        # 6. INJURIES & SUSPENSIONS (real data when supplied by caller)
        injuries_analysis = self._analyze_injuries(home_team_name, away_team_name, injuries)
        
        # 7. WEATHER IMPACT (placeholder)
        weather_analysis = self._analyze_weather(match)
        
        # 9. PREDICTION BREAKDOWN (computed BEFORE the expert commentary so
        # the journalist narrative can reference the hardening veto in prose).
        prediction_breakdown = self._explain_prediction(
            prediction_data, key_factors,
            home_form=home_form, away_form=away_form, h2h=h2h,
        )
        hardening_veto = prediction_breakdown.get("hardening_veto") if isinstance(prediction_breakdown, dict) else None

        # 8. EXPERT COMMENTARY (Iter 61 — journalist rewrite)
        expert_commentary = self._generate_expert_commentary(
            home_team_name, away_team_name, home_form, away_form,
            h2h, prediction_data, key_factors,
            match_meta={
                "league": match.get("league"),
                "venue": match.get("venue"),
            },
            hardening_veto=hardening_veto,
        )
        
        return {
            "match_info": {
                "fixture_id": match.get("fixture_id") or match.get("id"),
                "home_team": home_team_name,
                "away_team": away_team_name,
                "league": match["league"]["name"],
                "date": match["date"],
                "venue": match.get("venue", "Unknown")
            },
            "head_to_head": h2h_analysis,
            "home_team_analysis": home_form_analysis,
            "away_team_analysis": away_form_analysis,
            "league_standings": standings_analysis,
            "attack_defense_matchup": matchup_analysis,
            "key_factors": key_factors,
            "injuries_suspensions": injuries_analysis,
            "weather_impact": weather_analysis,
            "expert_commentary": expert_commentary,
            "prediction_breakdown": prediction_breakdown,
            "confidence_factors": self._calculate_confidence_factors(key_factors)
        }
    
    def _analyze_h2h(self, h2h: Dict, home_team: str, away_team: str) -> Dict:
        """Analyze head-to-head record"""
        total_meetings = h2h.get("total_meetings", 0)
        
        if total_meetings == 0:
            return {
                "summary": f"No recent head-to-head data available between {home_team} and {away_team}.",
                "meetings": 0,
                "home_advantage": "Unknown",
                "trend": "No historical data"
            }
        
        home_wins = h2h.get("team1_wins", 0)
        away_wins = h2h.get("team2_wins", 0)
        draws = h2h.get("draws", 0)
        avg_goals = h2h.get("avg_goals_per_game", 0)
        btts_pct = h2h.get("btts_percentage", 0)
        
        # Determine advantage
        if home_wins > away_wins + 1:
            advantage = f"{home_team} dominates"
        elif away_wins > home_wins + 1:
            advantage = f"{away_team} dominates"
        else:
            advantage = "Evenly matched"
        
        # Trend
        if btts_pct >= 70:
            trend = "High-scoring encounters with both teams scoring frequently"
        elif avg_goals >= 3:
            trend = "Goals expected - recent meetings have been high-scoring"
        elif draws >= total_meetings * 0.4:
            trend = "Tight matches - many draws in recent history"
        else:
            trend = "Competitive fixtures with clear results"
        
        return {
            "summary": f"Last {total_meetings} meetings: {home_team} {home_wins}W - {draws}D - {away_wins}W {away_team}",
            "meetings": total_meetings,
            "record": {
                "home_wins": home_wins,
                "draws": draws,
                "away_wins": away_wins
            },
            "avg_goals": avg_goals,
            "btts_percentage": btts_pct,
            "home_advantage": advantage,
            "trend": trend
        }
    
    def _analyze_team_form(self, form: Dict, team_name: str, is_home: bool) -> Dict:
        """Analyze a team's form for the H2H Team Analysis cards.

        Iter 62 fix — the earlier version rendered venue-split counts even
        when the venue sample was 0-1 matches, producing contradictory
        cards (e.g. "Clinical 100% scoring consistency · Avg 0.0 goals" and
        "Consistent scoring" strength alongside "Struggles to score"
        weakness).  We now:
          • Fall back to season totals when the venue sample is < 5.
          • Suppress strength/weakness/rating labels that require a real sample.
          • Never emit contradictory pairs (Strong-attack + Struggles-to-score).
        """
        location = "home" if is_home else "away"

        # ── Venue split first, season fallback when thin ──────────────────
        venue_wins   = form.get(f"{location}_wins")
        venue_draws  = form.get(f"{location}_draws")
        venue_losses = form.get(f"{location}_losses")
        venue_matches_raw = form.get(f"{location}_matches")
        if venue_matches_raw is None and None not in (venue_wins, venue_draws, venue_losses):
            venue_matches_raw = (venue_wins or 0) + (venue_draws or 0) + (venue_losses or 0)
        venue_ok = (
            venue_matches_raw is not None
            and venue_matches_raw >= 5
            and None not in (venue_wins, venue_draws, venue_losses)
        )

        if venue_ok:
            wins, draws, losses, matches = venue_wins, venue_draws, venue_losses, venue_matches_raw
            using_season_fallback = False
        else:
            wins = form.get("wins", 0) or 0
            draws = form.get("draws", 0) or 0
            losses = form.get("losses", 0) or 0
            matches = form.get("matches_played") or (wins + draws + losses) or 0
            using_season_fallback = True

        win_pct = round((wins / max(matches, 1)) * 100, 1) if matches else 0.0

        goals_scored = form.get("goals_scored", 0)
        goals_conceded = form.get("goals_conceded", 0)
        goal_diff = form.get("goal_difference", 0)

        # Location-specific per-game averages: only trust when the venue
        # sample is real; otherwise use season averages.
        if venue_ok:
            location_goals_scored = form.get(f"{location}_avg_scored", 0) or 0
            location_goals_conceded = form.get(f"{location}_avg_conceded", 0) or 0
        else:
            location_goals_scored = form.get("avg_goals_scored", 0) or 0
            location_goals_conceded = form.get("avg_goals_conceded", 0) or 0

        # Clean sheets — same rule
        if venue_ok:
            clean_sheets_venue = form.get(f"{location}_clean_sheets")
            if clean_sheets_venue is not None:
                clean_sheets = clean_sheets_venue
                clean_sheet_pct = round((clean_sheets / max(matches, 1)) * 100, 1)
            else:
                clean_sheets = form.get("clean_sheets", 0) or 0
                clean_sheet_pct = form.get("clean_sheet_percentage", 0) or 0
        else:
            clean_sheets = form.get("clean_sheets", 0) or 0
            clean_sheet_pct = form.get("clean_sheet_percentage", 0) or 0

        scoring_consistency = form.get("scoring_consistency", 0) or 0
        # Guard: if we effectively have no goals AND no per-game data, the
        # scoring_consistency figure is meaningless.
        _per_game = form.get("avg_goals_scored") or 0
        _avg_goals_all = (goals_scored / matches) if matches else 0
        _has_scoring_data = max(_per_game, _avg_goals_all, location_goals_scored) > 0
        if not _has_scoring_data:
            scoring_consistency = 0

        # ── Form assessment (unchanged rule: ≥5 to label) ─────────────────
        _sample_ok = matches >= 5
        if not _sample_ok:
            form_assessment = f"Insufficient sample ({matches} match{'es' if matches != 1 else ''})"
        elif win_pct >= 60:
            form_assessment = "Excellent form"
        elif win_pct >= 40:
            form_assessment = "Good form"
        elif win_pct >= 25:
            form_assessment = "Average form"
        else:
            form_assessment = "Poor form"

        # ── Strengths / Weaknesses (only when sample supports a claim) ────
        strengths: List[str] = []
        weaknesses: List[str] = []
        # Which surface are we describing? — venue if we're using venue data,
        # otherwise say "overall".
        surface = location if venue_ok else "overall"

        if _sample_ok:
            if location_goals_scored >= 1.5:
                strengths.append(f"Strong attacking {surface} ({location_goals_scored:.1f} goals/game)")
            if location_goals_conceded and location_goals_conceded <= 1.0:
                strengths.append(f"Solid defense {surface} ({location_goals_conceded:.1f} conceded/game)")
            if clean_sheet_pct >= 40:
                strengths.append(f"Good defensive record ({clean_sheet_pct:.0f}% clean sheets)")
            if scoring_consistency >= 75 and _has_scoring_data and max(_avg_goals_all, _per_game) >= 0.8:
                strengths.append(f"Consistent scoring ({scoring_consistency:.0f}% of games)")

            if location_goals_scored < 1.0 and _avg_goals_all < 1.0 and _per_game < 1.0:
                weaknesses.append(f"Struggles to score {surface}")
            if location_goals_conceded > 1.5:
                weaknesses.append(f"Defensive issues {surface}")
            if clean_sheet_pct < 20 and matches >= 8:
                weaknesses.append("Rarely keeps clean sheets")
            if scoring_consistency and scoring_consistency < 50 and max(_avg_goals_all, _per_game) >= 0.5:
                weaknesses.append("Inconsistent in front of goal")

            # Kill contradictions — a team can't be both "Strong attacking"
            # AND "Struggles to score" on the same surface.
            def _has(prefix: str, arr: List[str]) -> bool:
                return any(x.startswith(prefix) for x in arr)
            if _has("Strong attacking", strengths) and _has("Struggles to score", weaknesses):
                weaknesses = [w for w in weaknesses if not w.startswith("Struggles to score")]
            if _has("Solid defense", strengths) and _has("Defensive issues", weaknesses):
                weaknesses = [w for w in weaknesses if not w.startswith("Defensive issues")]
            if _has("Consistent scoring", strengths) and any(w.startswith("Inconsistent in front of goal") for w in weaknesses):
                weaknesses = [w for w in weaknesses if not w.startswith("Inconsistent in front of goal")]

        # ── Attack / Defense ratings — only when we have data ─────────────
        if _sample_ok and _has_scoring_data:
            attack_rating = ("Clinical" if scoring_consistency >= 75
                             else "Good" if scoring_consistency >= 60
                             else "Inconsistent")
        else:
            attack_rating = "Not enough data"
        if _sample_ok:
            defense_rating = ("Strong" if clean_sheet_pct >= 40
                              else "Average" if clean_sheet_pct >= 25
                              else "Weak")
        else:
            defense_rating = "Not enough data"

        # ── Fallback placeholder lists when we truly have nothing ─────────
        if not strengths:
            strengths = (["Awaiting more matches to identify strengths"]
                         if not _sample_ok else ["No standout strengths identified"])
        if not weaknesses:
            weaknesses = (["Awaiting more matches to identify weaknesses"]
                          if not _sample_ok else ["No major weaknesses identified"])

        return {
            "team_name": team_name,
            "location": location.capitalize(),
            "form_assessment": form_assessment,
            "record": f"{wins}W - {draws}D - {losses}L",
            "win_percentage": win_pct,
            "using_season_fallback": using_season_fallback,
            "sample_size": matches,
            "goals": {
                "scored": goals_scored,
                "conceded": goals_conceded,
                "difference": goal_diff,
                f"{location}_avg_scored": location_goals_scored,
                f"{location}_avg_conceded": location_goals_conceded,
            },
            "defense": {
                "clean_sheets": clean_sheets,
                "clean_sheet_percentage": clean_sheet_pct,
                "rating": defense_rating,
            },
            "attack": {
                "scoring_consistency": scoring_consistency,
                "rating": attack_rating,
            },
            "strengths": strengths,
            "weaknesses": weaknesses,
        }
    
    def _analyze_standings(self, home_standings: Dict, away_standings: Dict, home_team: str, away_team: str) -> Dict:
        """Analyze league positions and motivation"""
        home_pos = home_standings.get("position", 10)
        away_pos = away_standings.get("position", 10)
        home_motivation = home_standings.get("motivation_level", "MEDIUM")
        away_motivation = away_standings.get("motivation_level", "MEDIUM")
        
        position_advantage = "Home team" if home_pos < away_pos else "Away team" if away_pos < home_pos else "Equal"
        
        # Position context
        if home_pos <= 4:
            home_context = f"{home_team} in title/CL race (#{home_pos})"
        elif home_pos <= 7:
            home_context = f"{home_team} pushing for European spot (#{home_pos})"
        elif home_pos >= 18:
            home_context = f"{home_team} fighting relegation (#{home_pos})"
        else:
            home_context = f"{home_team} mid-table (#{home_pos})"
        
        if away_pos <= 4:
            away_context = f"{away_team} in title/CL race (#{away_pos})"
        elif away_pos <= 7:
            away_context = f"{away_team} pushing for European spot (#{away_pos})"
        elif away_pos >= 18:
            away_context = f"{away_team} fighting relegation (#{away_pos})"
        else:
            away_context = f"{away_team} mid-table (#{away_pos})"
        
        return {
            "home_position": home_pos,
            "away_position": away_pos,
            "position_advantage": position_advantage,
            "home_context": home_context,
            "away_context": away_context,
            "home_motivation": home_motivation,
            "away_motivation": away_motivation,
            "motivation_edge": "Home team more motivated" if "HIGH" in home_motivation and "MEDIUM" in away_motivation else "Away team more motivated" if "HIGH" in away_motivation else "Both equally motivated"
        }
    
    def _analyze_attack_defense_matchup(self, home_form: Dict, away_form: Dict) -> Dict:
        """Analyze attack vs defense matchup.

        Semantics:
          home_attack       = home team's avg goals scored per home game (higher=better)
          home_conceded     = home team's avg goals conceded per home game (higher=worse defense)
          away_attack       = away team's avg goals scored per away game
          away_conceded     = away team's avg goals conceded per away game

        Expected goals follow the classic blend:
          home_xg ≈ (home_attack + away_conceded) / 2
          away_xg ≈ (away_attack + home_conceded) / 2

        The "edge" is the xg minus a ~1.3 neutral baseline. Positive edge
        means that side should out-score the baseline.
        """
        LEAGUE_AVG_PER_SIDE = 1.3  # neutral baseline goals per team per game

        home_attack = home_form.get("home_avg_scored", 1.2)
        home_conceded = home_form.get("home_avg_conceded", 1.2)
        away_attack = away_form.get("away_avg_scored", 1.0)
        away_conceded = away_form.get("away_avg_conceded", 1.3)

        # Poisson-style xG blend (simple, well-calibrated)
        home_xg = (home_attack + away_conceded) / 2
        away_xg = (away_attack + home_conceded) / 2

        home_edge = round(home_xg - LEAGUE_AVG_PER_SIDE, 2)
        away_edge = round(away_xg - LEAGUE_AVG_PER_SIDE, 2)

        if home_edge - away_edge > 0.6:
            matchup_verdict = "Home team's attack should dominate away defense. Home win likely."
        elif away_edge - home_edge > 0.5:
            matchup_verdict = "Away team's attack could exploit home defense. Away win possible."
        elif home_xg + away_xg >= 2.6:
            matchup_verdict = "Both teams can score - open game expected. BTTS likely."
        else:
            matchup_verdict = "Tight defensive battle expected. Low-scoring game likely."

        # Defense strength rating: higher = better defense (capped 0..2.5)
        home_def_strength = round(max(0.0, 2.5 - home_conceded), 2)
        away_def_strength = round(max(0.0, 2.5 - away_conceded), 2)

        return {
            "home_attack_strength": round(home_attack, 2),
            "home_defense_strength": home_def_strength,
            "away_attack_strength": round(away_attack, 2),
            "away_defense_strength": away_def_strength,
            "home_attack_vs_away_defense": home_edge,
            "away_attack_vs_home_defense": away_edge,
            "matchup_verdict": matchup_verdict,
            "expected_goals": {
                "home": round(max(home_xg, 0.3), 2),
                "away": round(max(away_xg, 0.3), 2),
            },
        }
    
    def _identify_key_factors(self, home_form, away_form, h2h, home_standings, away_standings, prediction_data) -> list:
        """Identify key factors influencing the prediction"""
        factors = []
        
        # Form factor
        home_win_pct = home_form.get("win_percentage", 0)
        away_win_pct = away_form.get("win_percentage", 0)
        if abs(home_win_pct - away_win_pct) >= 20:
            factors.append({
                "factor": "Form Differential",
                "impact": "High",
                "description": f"Significant form gap: Home {home_win_pct:.0f}% vs Away {away_win_pct:.0f}%"
            })
        
        # Home advantage
        factors.append({
            "factor": "Home Advantage",
            "impact": "Medium",
            "description": "Home team benefits from familiar surroundings and crowd support"
        })
        
        # League position
        pos_diff = abs(home_standings.get("position", 10) - away_standings.get("position", 10))
        if pos_diff >= 5:
            factors.append({
                "factor": "League Position Gap",
                "impact": "High",
                "description": f"{pos_diff} positions separate these teams in the table"
            })
        
        # H2H history
        if h2h.get("total_meetings", 0) >= 3:
            home_wins = h2h.get("team1_wins", 0)
            total = h2h.get("total_meetings", 1)
            if home_wins / total >= 0.6:
                factors.append({
                    "factor": "H2H Dominance",
                    "impact": "Medium",
                    "description": f"Home team won {home_wins} of last {total} meetings"
                })
        
        # Scoring patterns
        btts_pct = h2h.get("btts_percentage", 0)
        if btts_pct >= 70:
            factors.append({
                "factor": "Goal-scoring History",
                "impact": "Medium",
                "description": f"Both teams scored in {btts_pct:.0f}% of recent meetings"
            })
        
        # Defense strength
        home_clean_pct = home_form.get("clean_sheet_percentage", 0)
        if home_clean_pct >= 50:
            factors.append({
                "factor": "Home Defense",
                "impact": "High",
                "description": f"Home team keeps clean sheets in {home_clean_pct:.0f}% of games"
            })
        
        return factors
    
    def _analyze_injuries(self, home_team: str, away_team: str, injuries: Dict = None) -> Dict:
        """
        Analyze injuries & suspensions. When the caller passes a pre-fetched
        `injuries` dict with `home`/`away` lists (player, type, reason) we
        render them inline. Otherwise we fall back to the legacy placeholder.
        """
        if injuries and (injuries.get("home") or injuries.get("away")):
            def render(lst):
                if not lst:
                    return "No reported injuries or suspensions"
                items = []
                for p in lst[:6]:
                    label = p.get("player") or "Unnamed"
                    kind = p.get("type") or "Injury"
                    items.append(f"{label} ({kind})")
                suffix = f" (+{len(lst) - 6} more)" if len(lst) > 6 else ""
                return ", ".join(items) + suffix

            home_list = injuries.get("home") or []
            away_list = injuries.get("away") or []
            total = len(home_list) + len(away_list)
            if total == 0:
                impact = "Minimal impact — no reported absences"
            elif total <= 2:
                impact = "Minor impact expected"
            elif total <= 5:
                impact = "Moderate impact — multiple absences on both sides"
            else:
                impact = "High impact — sizeable injury list may tilt confidence"
            return {
                "home_team_status": render(home_list),
                "away_team_status": render(away_list),
                "home_count": len(home_list),
                "away_count": len(away_list),
                "impact": impact,
                "note": "Live injury data sourced from API-Sports /injuries",
            }
        return {
            "home_team_status": "No major injuries reported (data unavailable)",
            "away_team_status": "No major injuries reported (data unavailable)",
            "impact": "Minimal impact expected from injuries",
            "note": "Live injury data unavailable — fallback to placeholder",
        }
    
    def _analyze_weather(self, match: Dict) -> Dict:
        """Weather data source isn't wired in yet — return an honest
        'unavailable' response instead of a happy-path mock that the
        UI might confuse with real analysis."""
        return {
            "conditions": None,
            "impact": None,
            "note": (
                "Weather data unavailable. We do not surface a guess — "
                "wire in a real weather provider (e.g. Open-Meteo) before "
                "factoring it into predictions."
            ),
            "available": False,
        }
    
    def _generate_expert_commentary(self, home_team, away_team, home_form, away_form, h2h, prediction_data, key_factors,
                                     match_meta: Optional[Dict] = None,
                                     tactical: Optional[Dict] = None,
                                     hardening_veto: Optional[Dict] = None) -> str:
        """Iter 61 — Journalist-style narrative.

        Delegates to `expert_narrative.build_expert_narrative`, which
        produces a ~350-450 word Markdown analysis in senior-analyst
        voice with zero robotic AI phrasing, native sample-size caveats,
        and transparent handling of conflicting signals.
        """
        try:
            from expert_narrative import build_expert_narrative
            league = None
            venue = None
            if match_meta:
                league = (match_meta.get("league") or {}).get("name") if isinstance(match_meta.get("league"), dict) else match_meta.get("league")
                venue = match_meta.get("venue")
            return build_expert_narrative(
                home_team=home_team,
                away_team=away_team,
                league=league,
                venue=venue,
                home_form=home_form or {},
                away_form=away_form or {},
                h2h=h2h or {},
                prediction_data=prediction_data or {},
                key_factors=key_factors or [],
                hardening_veto=hardening_veto,
                tactical=tactical,
            )
        except Exception as e:
            logger.warning("Journalist commentary failed (%s) — falling back to legacy template", e)
            # Legacy fallback (previous iter 60 template) — retained defensively.
            return self._legacy_expert_commentary(home_team, away_team, home_form, away_form, h2h, prediction_data, key_factors)

    def _legacy_expert_commentary(self, home_team, away_team, home_form, away_form, h2h, prediction_data, key_factors) -> str:
        """Retained fallback path — Iter 60 markdown template."""
        h = home_form or {}
        a = away_form or {}
        hn, an = home_team, away_team

        # ── Numbers pulled up top ───────────────────────────────────
        h_wins = int(h.get("wins") or 0); h_draws = int(h.get("draws") or 0); h_losses = int(h.get("losses") or 0)
        a_wins = int(a.get("wins") or 0); a_draws = int(a.get("draws") or 0); a_losses = int(a.get("losses") or 0)
        h_mp = int(h.get("matches_played") or (h_wins + h_draws + h_losses))
        a_mp = int(a.get("matches_played") or (a_wins + a_draws + a_losses))
        h_wp = float(h.get("win_percentage") or ((h_wins / h_mp * 100) if h_mp else 0))
        a_wp = float(a.get("win_percentage") or ((a_wins / a_mp * 100) if a_mp else 0))
        h_gs = float(h.get("home_avg_scored") or h.get("avg_goals_scored") or 0)
        h_gc = float(h.get("home_avg_conceded") or h.get("avg_goals_conceded") or 0)
        a_gs = float(a.get("away_avg_scored") or a.get("avg_goals_scored") or 0)
        a_gc = float(a.get("away_avg_conceded") or a.get("avg_goals_conceded") or 0)
        h_form_seq = (h.get("form_string") or h.get("form") or "").upper()[:5]
        a_form_seq = (a.get("form_string") or a.get("form") or "").upper()[:5]
        h_xg = h.get("xg_for") or h.get("xg")
        a_xg = a.get("xg_for") or a.get("xg")
        h_xga = h.get("xg_against") or h.get("xga")
        a_xga = a.get("xg_against") or a.get("xga")

        # ── Section 1 · Header ──────────────────────────────────────
        parts: List[str] = []
        parts.append(f"## {hn} vs {an}\n")
        parts.append("### Match Snapshot\n")
        parts.append(
            f"**{hn}** arrive off **{h_form_seq or '—'}** in their last "
            f"{min(h_mp, 5)} matches (season record **{h_wins}W – {h_draws}D – {h_losses}L**, "
            f"win rate **{h_wp:.0f}%**). "
            f"**{an}** come in on **{a_form_seq or '—'}** "
            f"(**{a_wins}W – {a_draws}D – {a_losses}L**, **{a_wp:.0f}%** win rate).\n"
        )

        # ── Section 2 · Attacking output ────────────────────────────
        parts.append("### Attacking Output")
        parts.append(
            f"- **{hn} at home**: **{h_gs:.2f}** goals scored per match, "
            f"conceding **{h_gc:.2f}**."
        )
        parts.append(
            f"- **{an} away**: **{a_gs:.2f}** goals scored per match, "
            f"conceding **{a_gc:.2f}**."
        )
        if h_xg and a_xg:
            parts.append(
                f"- **Expected Goals**: {hn} generate **{float(h_xg):.2f} xG** "
                f"vs **{float(h_xga or 0):.2f} xGA**; {an} produce "
                f"**{float(a_xg):.2f} xG** vs **{float(a_xga or 0):.2f} xGA**."
            )
        parts.append("")

        # ── Section 3 · Head-to-head ────────────────────────────────
        n_meet = int((h2h or {}).get("total_meetings") or (h2h or {}).get("_sample_size") or 0)
        if n_meet >= 2:
            hw = int((h2h or {}).get("home_wins") or 0)
            dr = int((h2h or {}).get("draws") or 0)
            aw = int((h2h or {}).get("away_wins") or 0)
            avg_g = float((h2h or {}).get("avg_goals") or 0)
            btts_p = float((h2h or {}).get("btts_percentage") or 0)
            parts.append("### Head-to-Head")
            parts.append(
                f"Across **{n_meet}** prior meetings: **{hn} {hw}** · Draws **{dr}** · "
                f"**{an} {aw}**. Average total goals: **{avg_g:.2f}**. "
                f"BTTS hit rate: **{btts_p:.0f}%**."
            )
            parts.append("")

        # ── Section 4 · Tactical / Matchup ──────────────────────────
        parts.append("### Tactical Read")
        matchup_notes: List[str] = []
        if h_gs and a_gc and h_gs > a_gc:
            matchup_notes.append(
                f"**{hn}'s home scoring rate ({h_gs:.2f})** outstrips **{an}'s away leak ({a_gc:.2f})** — "
                f"expect the home side to create chances."
            )
        elif a_gs and h_gc and a_gs > h_gc + 0.3:
            matchup_notes.append(
                f"**{an}'s away attack ({a_gs:.2f})** looks capable of exploiting "
                f"**{hn}'s home defence ({h_gc:.2f})** — an away goal is likely."
            )
        if h_wp >= 60 and a_wp < 35:
            matchup_notes.append(f"**Form gap is significant** — {hn} clearly the stronger side right now.")
        elif a_wp >= 60 and h_wp < 35:
            matchup_notes.append(f"**{an} in dominant form** despite the road trip — upset firmly on the cards.")
        elif abs(h_wp - a_wp) <= 10:
            matchup_notes.append("**Both sides tightly matched on recent form** — this looks like a genuine coin-flip fixture.")
        if not matchup_notes:
            matchup_notes.append("Neither side has established a clear edge; the pick hinges on venue and set-piece efficiency.")
        for note in matchup_notes:
            parts.append(f"- {note}")
        parts.append("")

        # ── Section 5 · Key factors ─────────────────────────────────
        if key_factors:
            parts.append("### Key Factors Driving the Pick")
            for f in key_factors[:4]:
                impact = str(f.get("impact", "")).upper()
                parts.append(f"- **{f.get('factor', '')}** ({impact}): {f.get('description', '')}")
            parts.append("")

        # ── Section 6 · Verdict ─────────────────────────────────────
        parts.append("### Verdict")
        pd = prediction_data or {}
        probs = pd.get("probabilities") or {}
        p_home = float(probs.get("home") or 0) * 100
        p_draw = float(probs.get("draw") or 0) * 100
        p_away = float(probs.get("away") or 0) * 100
        top = max([("Home Win", p_home, hn), ("Draw", p_draw, "Draw"), ("Away Win", p_away, an)],
                    key=lambda t: t[1])
        parts.append(
            f"Model probabilities: **{hn} {p_home:.1f}%** · **Draw {p_draw:.1f}%** · **{an} {p_away:.1f}%**."
        )
        parts.append(
            f"**Recommended pick: {top[0]}** ({top[2]}) at **{top[1]:.1f}%** confidence."
        )
        # Data-quality caveat
        if h_mp < 5 or a_mp < 5:
            parts.append(
                f"\n> **⚠ Sample-size note:** {hn} has **{h_mp}** and {an} has **{a_mp}** recent settled matches "
                f"in our window. Confidence is auto-dampened until more data lands."
            )
        return "\n".join(parts)
    
    def _explain_prediction(self, prediction_data: Dict, key_factors: list,
                             home_form: Optional[Dict] = None,
                             away_form: Optional[Dict] = None,
                             h2h: Optional[Dict] = None) -> Dict:
        """Explain how we arrived at the prediction.

        Iter 60 — Applies the Iter 57 hardening veto to the top pick's
        confidence when the underlying evidence is thin.  Previously
        the classic /api/predictions/{id}/analysis endpoint returned
        79.7% confidence off a 1-match team form sample (surfaced on
        production /match/1550103 Lecce-Roma), which the user rightly
        flagged as "makes no sense".  The veto dampens the confidence
        proportional to data-quality deficiencies without ever flipping
        the pick direction.
        """
        main_prediction = "N/A"
        confidence = 0
        
        # Extract top prediction
        if prediction_data and prediction_data.get("probabilities"):
            probs = prediction_data["probabilities"]
            home_prob = probs.get("home", 0)
            draw_prob = probs.get("draw", 0)
            away_prob = probs.get("away", 0)
            
            max_prob = max(home_prob, draw_prob, away_prob)
            if max_prob == home_prob:
                main_prediction = "Home Win"
                confidence = home_prob * 100
            elif max_prob == away_prob:
                main_prediction = "Away Win"
                confidence = away_prob * 100
            else:
                main_prediction = "Draw"
                confidence = draw_prob * 100

        # Iter 60 — Apply hardening veto based on team-form sample sizes.
        veto_info: Dict[str, Any] = {}
        try:
            from algo_hardening import compute_data_quality, evaluate_prediction_veto
            home_matches = int((home_form or {}).get("matches_played") or 0)
            away_matches = int((away_form or {}).get("matches_played") or 0)
            h2h_n = int(((h2h or {}).get("last_5_meetings") or {}).get("home_wins", 0)
                        + ((h2h or {}).get("last_5_meetings") or {}).get("draws", 0)
                        + ((h2h or {}).get("last_5_meetings") or {}).get("away_wins", 0))
            dq_payload = {
                "h2h": {"features": {"h2h_total_matches": h2h_n}},
                "scope_form": {
                    "scope_ready": min(home_matches, away_matches) >= 5,
                    "home_domestic": {"matches": home_matches},
                    "away_domestic": {"matches": away_matches},
                },
                "market_odds": {"present": True},   # classic path always has odds
            }
            dq = compute_data_quality(dq_payload)
            veto = evaluate_prediction_veto(
                {"confidence": confidence},
                data_quality=dq,
                h2h_conflict=False,
            )
            if veto.get("dampen_total_pct", 0) > 0:
                original = confidence
                confidence = veto["adjusted_confidence_pct"]
                veto_info = {
                    "original_confidence": round(original, 1),
                    "adjusted_confidence": round(confidence, 1),
                    "dampen_pct": veto["dampen_total_pct"],
                    "rules_fired": veto["rules_fired"],
                    "data_quality_score": dq["score"],
                    "data_quality_deficient": dq["deficient"],
                }
        except Exception as _e:
            veto_info = {"error": str(_e)}

        explanation = f"Our model predicts **{main_prediction}** with {confidence:.1f}% confidence.\n\n"
        if veto_info.get("dampen_pct"):
            explanation += (
                f"⚠️ Confidence dampened from {veto_info['original_confidence']}% "
                f"({veto_info['dampen_pct']:.1f}% off) due to: "
                f"{', '.join(veto_info['rules_fired'])}.\n\n"
            )
        explanation += "This prediction is based on:\n"
        
        for i, factor in enumerate(key_factors[:3], 1):
            explanation += f"{i}. **{factor['factor']}** ({factor['impact']} impact): {factor['description']}\n"
        
        return {
            "main_prediction": main_prediction,
            "confidence": round(confidence, 1),
            "explanation": explanation,
            "model": "ELO + Bivariate Poisson with Deep Analysis + Iter 57 Veto",
            "hardening_veto": veto_info,
        }
    
    def _calculate_confidence_factors(self, key_factors: list) -> Dict:
        """Calculate what increases/decreases confidence"""
        high_impact_count = sum(1 for f in key_factors if f.get("impact") == "High")
        
        confidence_boosters = []
        confidence_reducers = []
        
        if high_impact_count >= 2:
            confidence_boosters.append("Multiple high-impact factors align")
        
        if len(key_factors) >= 5:
            confidence_boosters.append("Comprehensive data available")
        else:
            confidence_reducers.append("Limited historical data")
        
        return {
            "boosters": confidence_boosters if confidence_boosters else ["Standard analysis applied"],
            "reducers": confidence_reducers if confidence_reducers else ["No major concerns"]
        }


def get_match_analyzer(db=None) -> MatchAnalyzer:
    """Get match analyzer instance"""
    return MatchAnalyzer(db)
