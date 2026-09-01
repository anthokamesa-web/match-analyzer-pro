"""
Enhanced Prediction Algorithm - Professional Grade
Implements edge-based betting system with comprehensive data analysis
"""

import logging
from typing import Dict, List, Optional, Tuple
from datetime import datetime
import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


class EnhancedPredictionEngine:
    """
    Advanced prediction engine with edge calculation
    Integrates Forebet, xG, market odds, and comprehensive feature scoring
    """
    
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        })
    
    def calculate_priority_score(self, match: Dict, team_stats: Dict) -> float:
        """
        Priority filter - determines if match is worth analyzing
        Returns score 0-1 (1 = highest priority)
        """
        score = 0.0
        
        # 1. High predictability (stable form + tactical identity)
        form_stability = self._assess_form_stability(team_stats)
        score += form_stability * 0.30
        
        # 2. Data-rich (confirmed XIs, odds available, xG data)
        data_richness = self._assess_data_richness(match, team_stats)
        score += data_richness * 0.30
        
        # 3. Scheduling sanity (no severe rotation/jet lag)
        schedule_score = self._assess_schedule(match, team_stats)
        score += schedule_score * 0.25
        
        # 4. Weather/pitch not extreme
        conditions_score = self._assess_conditions(match)
        score += conditions_score * 0.15
        
        return min(score, 1.0)
    
    def calculate_feature_scores(self, match: Dict, home_stats: Dict, away_stats: Dict, 
                                 h2h: Dict, context: Dict) -> Dict:
        """
        Calculate all feature scores (0-1 each)
        Returns comprehensive feature dictionary
        """
        features = {}
        
        # 1. Form (WDL & non-result KPIs last 5/10; H/A split)
        features['form_home'] = self._score_form(home_stats, is_home=True)
        features['form_away'] = self._score_form(away_stats, is_home=False)
        features['form_differential'] = (features['form_home'] - features['form_away'] + 1) / 2
        
        # 2. H2H (last 3-5, goals per game, BTTS)
        features['h2h_dominance'] = self._score_h2h(h2h, match['home_team']['id'])
        features['h2h_goals'] = min(h2h.get('avg_goals_per_game', 2.5) / 4.0, 1.0)
        features['h2h_btts'] = h2h.get('btts_percentage', 50) / 100
        
        # 3. Key Players (availability impact)
        features['home_squad_strength'] = self._score_squad(home_stats, context.get('home_injuries', []))
        features['away_squad_strength'] = self._score_squad(away_stats, context.get('away_injuries', []))
        
        # 4. Tactical Matchup (press vs build, width, set-piece)
        features['tactical_edge'] = self._score_tactical_matchup(home_stats, away_stats)
        
        # 5. Context (stakes/rotation risk)
        features['context_motivation'] = self._score_motivation(context)
        features['context_rotation_risk'] = self._score_rotation_risk(context)
        
        # 6. Referee (cards/pen, foul leniency)
        features['referee_card_tendency'] = context.get('referee_cards', 0.5)
        features['referee_penalty_tendency'] = context.get('referee_penalties', 0.5)
        
        # 7. Weather/Pitch
        features['weather_impact'] = self._score_weather(context.get('weather', {}))
        
        # 8. Schedule/Fatigue
        features['fatigue_home'] = self._score_fatigue(context.get('home_rest_days', 7))
        features['fatigue_away'] = self._score_fatigue(context.get('away_rest_days', 7))
        
        # 9. Market & Odds (value vs implied)
        features['market_value'] = self._score_market_value(context.get('odds', {}))
        features['odds_movement'] = self._score_odds_movement(context.get('odds_history', []))
        
        # 10. Advanced Stats (xG/xA, SoT, threat index)
        features['xg_home'] = min(home_stats.get('xg_per_game', 1.5) / 2.5, 1.0)
        features['xg_away'] = min(away_stats.get('xg_per_game', 1.2) / 2.5, 1.0)
        features['shot_quality_home'] = home_stats.get('sot_percentage', 33) / 100
        features['shot_quality_away'] = away_stats.get('sot_percentage', 33) / 100
        
        return features
    
    def integrate_forebet_data(self, match_id: str, context: Optional[Dict] = None) -> Optional[Dict]:
        """Real Forebet integration via `forebet_scraper.get_forebet_prediction`.

        Iter 56: previously returned None (Iter 51 disabled the mock).
        Now hits forebet.com via the existing scraper, with a synthetic
        fallback wired into the scraper itself.  Context is optional;
        when present should include 'home_team', 'away_team', 'match_date',
        'home_form', 'away_form' so the scraper can find or synthesize a
        prediction for this specific fixture.
        """
        if not context:
            return None
        home = context.get("home_team") or ""
        away = context.get("away_team") or ""
        match_date = context.get("match_date") or ""
        if not home or not away:
            return None
        try:
            from forebet_scraper import get_forebet_prediction
            pred = get_forebet_prediction(
                home, away, match_date,
                home_form=context.get("home_form"),
                away_form=context.get("away_form"),
            )
            if not pred:
                return None
            # Forebet scraper returns btts_yes; engine expects also under_2_5
            # and ht_0_0 / trends.  Fill in safe defaults so downstream
            # edge calculations don't blow up on missing keys.
            pred.setdefault("under_2_5", round(1 - (pred.get("over_2_5") or 0.5), 3))
            pred.setdefault("ht_0_0", 0.30)
            pred.setdefault("trends", [])
            return pred
        except Exception as e:
            logger.warning(f"Forebet integration failed for {home} vs {away}: {e}")
            return None
    
    def calculate_match_result_edge(self, features: Dict, forebet: Dict, 
                                    odds: Dict) -> Tuple[str, float, float]:
        """
        Calculate Match Result Edge (MRE)
        Returns: (prediction, edge, confidence)
        """
        if not forebet or not odds:
            return None, 0.0, 0.0
        
        # Determine highest probability side from Forebet
        probs = {
            'home': forebet['home_prob'],
            'draw': forebet['draw_prob'],
            'away': forebet['away_prob']
        }
        forebet_pick = max(probs, key=probs.get)
        f_side = probs[forebet_pick]
        
        # Get implied probability from odds
        odds_side = odds.get(forebet_pick, 2.0)
        implied_prob = 1 / odds_side
        
        # Calculate value
        value_side = f_side - implied_prob
        
        # Check alignment with our analysis
        our_pick = self._determine_result_pick(features)
        side_alignment = 1.0 if our_pick == forebet_pick else 0.5
        
        # MRE formula
        mre = (
            0.45 * value_side +
            0.25 * features['form_differential'] +
            0.10 * features['tactical_edge'] +
            0.10 * features['context_motivation'] +
            0.10 * features['market_value']
        )
        
        # Apply alignment multiplier
        mre *= (0.9 + 0.2 * side_alignment)
        
        # Confidence (0-100)
        confidence = min(abs(mre) * 100 + 50, 90)

        return forebet_pick, mre, confidence
    
    def calculate_goal_total_edge(self, features: Dict, forebet: Dict, 
                                  odds: Dict) -> Tuple[str, float, float]:
        """
        Calculate Goal Total Edge (GTE)
        Returns: (prediction 'over'/'under', edge, confidence)
        """
        if not forebet or not odds:
            return None, 0.0, 0.0
        
        # Under bias from Forebet
        f_under = forebet['under_2_5']
        f_over = forebet['over_2_5']
        
        # Implied from odds
        over_odds = odds.get('over_2_5', 2.0)
        under_odds = odds.get('under_2_5', 2.0)
        implied_over = 1 / over_odds
        implied_under = 1 / under_odds
        
        # Low tempo signals
        lo_tempo = (
            features['weather_impact'] +
            features['referee_card_tendency'] +
            features['fatigue_home']
        ) / 3
        
        # Advanced low tempo signals
        advanced_low = (
            (1 - features['xg_home']) +
            (1 - features['xg_away']) +
            (1 - features['shot_quality_home'])
        ) / 3
        
        # Calculate edges for both
        u_bias = f_under - implied_under
        o_bias = f_over - implied_over
        
        # GTE for under
        gte_under = (
            0.50 * u_bias +
            0.25 * advanced_low +
            0.25 * lo_tempo
        )
        
        # GTE for over
        gte_over = (
            0.50 * o_bias +
            0.25 * (1 - advanced_low) +
            0.25 * (1 - lo_tempo)
        )
        
        # Pick best edge
        if abs(gte_under) > abs(gte_over):
            prediction = 'under_2_5'
            edge = gte_under
        else:
            prediction = 'over_2_5'
            edge = gte_over
        
        confidence = min(abs(edge) * 100 + 50, 90)
        
        return prediction, edge, confidence
    
    def calculate_prop_edge(self, features: Dict, forebet: Dict, h2h: Dict,
                           odds: Dict) -> Tuple[str, float, float]:
        """
        Calculate Prop/BTTS/Card Edge (PPE)
        Returns: (prop_type, edge, confidence)
        """
        edges = {}
        
        # BTTS
        if 'btts_yes' in odds and 'btts_no' in odds:
            f_btts = features['h2h_btts']
            implied_btts = 1 / odds['btts_yes']
            btts_value = f_btts - implied_btts
            
            ppe_btts = (
                0.6 * btts_value +
                0.2 * features['h2h_btts'] +
                0.2 * features['context_motivation']
            )
            edges['btts'] = ppe_btts
        
        # Over cards
        if 'over_4_5_cards' in odds:
            card_tendency = (features['referee_card_tendency'] + features['tactical_edge']) / 2
            implied_cards = 1 / odds['over_4_5_cards']
            cards_value = card_tendency - implied_cards
            
            ppe_cards = (
                0.6 * cards_value +
                0.2 * features['referee_card_tendency'] +
                0.2 * features['context_motivation']
            )
            edges['over_cards'] = ppe_cards
        
        # Corners
        if 'over_9_5_corners' in odds:
            corner_tendency = (features['tactical_edge'] + features['form_differential']) / 2
            implied_corners = 1 / odds['over_9_5_corners']
            corners_value = corner_tendency - implied_corners
            
            ppe_corners = (
                0.6 * corners_value +
                0.2 * h2h.get('avg_corners', 10) / 12 +
                0.2 * features['form_differential']
            )
            edges['over_corners'] = ppe_corners
        
        # Pick best prop
        if not edges:
            return None, 0.0, 0.0
        
        best_prop = max(edges, key=edges.get)
        edge = edges[best_prop]
        confidence = min(abs(edge) * 100 + 50, 90)
        
        return best_prop, edge, confidence
    
    def calculate_halftime_model(self, features: Dict, forebet: Dict, 
                                 live_data: Dict = None) -> List[Dict]:
        """
        Generate halftime triggers and opportunities
        Returns list of halftime betting opportunities
        """
        triggers = []
        
        # Pre-match halftime triggers
        f_ht_00 = forebet.get('ht_0_0', 0.35) if forebet else 0.35
        
        # HT Under 0.5 trigger
        if f_ht_00 >= 0.38:
            triggers.append({
                'trigger': 'HT Under 0.5 Goals',
                'condition': '0-0 HT probability ≥ 38%',
                'entry_odds': '1.80-2.20',
                'risk': 'Low-Medium',
                'confidence': 65
            })
        
        # HT Over 0.5 trigger (high xG teams)
        if features.get('xg_home', 0) + features.get('xg_away', 0) >= 1.6:
            triggers.append({
                'trigger': 'HT Over 0.5 Goals',
                'condition': 'Combined xG ≥ 1.6',
                'entry_odds': '1.50-1.80',
                'risk': 'Medium',
                'confidence': 60
            })
        
        # If live data available, calculate LMI
        if live_data:
            lmi_home = self._calculate_lmi(live_data, 'home')
            lmi_away = self._calculate_lmi(live_data, 'away')
            
            # 0-0 at HT with dominance
            if live_data.get('score') == '0-0' and lmi_home >= 0.60:
                triggers.append({
                    'trigger': 'Home Team Over 1.5 FT / DNB',
                    'condition': '0-0 at HT + Home LMI ≥ 0.60',
                    'entry_odds': '1.70-2.50',
                    'risk': 'Medium',
                    'confidence': 70
                })
        
        return triggers
    
    def determine_risk_tier(self, edge: float, forebet_aligned: bool) -> Tuple[str, float]:
        """
        Map edge to risk tier and stake percentage
        Returns: (risk_level, stake_percentage)
        """
        if edge >= 0.25 and forebet_aligned:
            return 'Low', 6.0  # 5-7%
        elif 0.15 <= edge < 0.25 or (edge >= 0.15 and not forebet_aligned):
            return 'Medium', 3.0  # 2-4%
        elif 0.08 <= edge < 0.15:
            return 'High', 1.5  # 1-2%
        else:
            return 'Skip', 0.0  # Edge too low
    
    def generate_enhanced_prediction(self, match: Dict, home_stats: Dict, 
                                    away_stats: Dict, h2h: Dict, 
                                    context: Dict = None,
                                    skip_priority_filter: bool = False) -> Dict:
        """
        Main prediction generation with full algorithm
        Returns comprehensive prediction object.
        Set skip_priority_filter=True to always return predictions (caller filters by edge).
        """
        if context is None:
            context = {}
        
        # Calculate priority score
        priority = self.calculate_priority_score(match, {'home': home_stats, 'away': away_stats})
        
        if priority < 0.6 and not skip_priority_filter:
            logger.info(f"Match {match['home_team']['name']} vs {match['away_team']['name']} filtered out (priority={priority:.2f})")
            return None
        
        # Calculate all features
        features = self.calculate_feature_scores(match, home_stats, away_stats, h2h, context)
        
        # Integrate Forebet (real scraper, with synthetic fallback inside).
        # Pass the full context so the scraper can find the right fixture.
        fb_ctx = {
            "home_team": (match.get("home_team") or {}).get("name") if isinstance(match.get("home_team"), dict) else match.get("home_team"),
            "away_team": (match.get("away_team") or {}).get("name") if isinstance(match.get("away_team"), dict) else match.get("away_team"),
            "match_date": match.get("date") or match.get("match_date") or context.get("match_date"),
            "home_form": (context.get("team_stats") or {}).get("home_form") or context.get("home_form"),
            "away_form": (context.get("team_stats") or {}).get("away_form") or context.get("away_form"),
        }
        forebet = self.integrate_forebet_data(match.get('id'), fb_ctx)
        
        # Real odds from context.  No hardcoded fallback — if odds aren't
        # available, the downstream edge calculations short-circuit to None
        # and this engine simply doesn't surface a recommendation for this
        # fixture.  Fake odds would produce fake "edges" — never acceptable.
        odds = context.get('odds')
        if not odds:
            logger.debug(
                f"Enhanced engine skipping {match.get('home_team',{}).get('name')} "
                f"vs {match.get('away_team',{}).get('name')} — no real odds available."
            )
            return None
        
        # Calculate three core edges
        result_pick, mre, result_conf = self.calculate_match_result_edge(features, forebet, odds)
        goals_pick, gte, goals_conf = self.calculate_goal_total_edge(features, forebet, odds)
        prop_pick, ppe, prop_conf = self.calculate_prop_edge(features, forebet, h2h, odds)
        
        # Determine risk tiers
        result_risk, result_stake = self.determine_risk_tier(mre, True)
        goals_risk, goals_stake = self.determine_risk_tier(gte, True)
        prop_risk, prop_stake = self.determine_risk_tier(ppe, False)
        
        # Generate halftime triggers
        ht_triggers = self.calculate_halftime_model(features, forebet)
        
        return {
            'match': match,
            'priority_score': priority,
            'predictions': [
                {
                    'type': 'Match Result',
                    'pick': result_pick,
                    'confidence': result_conf,
                    'edge': mre,
                    'risk': result_risk,
                    'stake': result_stake,
                    'odds': odds.get(result_pick, 2.0)
                },
                {
                    'type': 'Goals Total',
                    'pick': goals_pick,
                    'confidence': goals_conf,
                    'edge': gte,
                    'risk': goals_risk,
                    'stake': goals_stake,
                    'odds': odds.get(goals_pick, 1.95)
                },
                {
                    'type': 'Prop/Special',
                    'pick': prop_pick,
                    'confidence': prop_conf,
                    'edge': ppe,
                    'risk': prop_risk,
                    'stake': prop_stake,
                    'odds': odds.get(prop_pick, 1.85)
                }
            ],
            'features': features,
            'forebet_snapshot': forebet,
            'halftime_triggers': ht_triggers,
            'correct_scores': forebet.get('top_correct_scores', []) if forebet else [],
            'rationale': self._generate_rationale(features, forebet, h2h)
        }
    
    # Helper methods
    def _assess_form_stability(self, team_stats: Dict) -> float:
        home = team_stats.get('home', {})
        away = team_stats.get('away', {})
        
        home_stability = 1 - abs(home.get('win_percentage', 50) - 50) / 50
        away_stability = 1 - abs(away.get('win_percentage', 50) - 50) / 50
        
        return (home_stability + away_stability) / 2
    
    def _assess_data_richness(self, match: Dict, team_stats: Dict) -> float:
        score = 0.0
        
        # Has xG data
        if team_stats.get('home', {}).get('xg_per_game'):
            score += 0.4
        
        # Has odds
        if match.get('odds'):
            score += 0.3
        
        # Has recent form
        if team_stats.get('home', {}).get('matches_played', 0) >= 5:
            score += 0.3
        
        return score
    
    def _assess_schedule(self, match: Dict, team_stats: Dict) -> float:
        # No real schedule/rest-days data source wired in yet.  Returning
        # a neutral 0.5 (instead of an optimistic 0.8) so downstream
        # data-quality scoring isn't artificially inflated.
        return 0.5
    
    def _assess_conditions(self, match: Dict) -> float:
        # No real weather data source wired in yet.  Returning neutral
        # 0.5 instead of optimistic 0.9 to avoid over-weighting this
        # placeholder factor in feature scoring.
        return 0.5
    
    def _score_form(self, stats: Dict, is_home: bool) -> float:
        win_pct = stats.get('win_percentage', 30) / 100
        goals_for = min(stats.get('goals_scored', 10) / 20, 1.0)
        goals_against = 1 - min(stats.get('goals_conceded', 10) / 20, 1.0)
        
        return (win_pct + goals_for + goals_against) / 3
    
    def _score_h2h(self, h2h: Dict, home_team_id: int) -> float:
        total = h2h.get('total_meetings', 0)
        if total == 0:
            return 0.5
        
        home_wins = h2h.get('team1_wins', 0)
        return home_wins / total
    
    def _score_squad(self, stats: Dict, injuries: List) -> float:
        # Simplified - would factor in key player availability
        return max(0.6, 1.0 - len(injuries) * 0.1)
    
    def _score_tactical_matchup(self, home_stats: Dict, away_stats: Dict) -> float:
        # Simplified tactical assessment
        home_attack = home_stats.get('goals_scored', 10) / 20
        away_defense = 1 - away_stats.get('goals_conceded', 10) / 20
        
        return (home_attack - away_defense + 1) / 2
    
    def _score_motivation(self, context: Dict) -> float:
        home_pos = context.get('home_position', 10)
        away_pos = context.get('away_position', 10)
        
        # High motivation if in top 4 or bottom 3
        home_motivated = 1.0 if home_pos <= 4 or home_pos >= 18 else 0.5
        away_motivated = 1.0 if away_pos <= 4 or away_pos >= 18 else 0.5
        
        return (home_motivated + away_motivated) / 2
    
    def _score_rotation_risk(self, context: Dict) -> float:
        # Low risk = high score
        return 1.0 - context.get('rotation_risk', 0.2)
    
    def _score_weather(self, weather: Dict) -> float:
        # Normal conditions = 0.5, extreme = 0 or 1
        return weather.get('impact_score', 0.5)
    
    def _score_fatigue(self, rest_days: int) -> float:
        # More rest = lower fatigue score (inverted)
        if rest_days >= 7:
            return 0.1
        elif rest_days >= 4:
            return 0.3
        elif rest_days >= 3:
            return 0.5
        else:
            return 0.8
    
    def _score_market_value(self, odds: Dict) -> float:
        # Placeholder - would compare opening vs current
        return 0.5
    
    def _score_odds_movement(self, history: List) -> float:
        # Placeholder - would analyze odds changes
        return 0.5
    
    def _determine_result_pick(self, features: Dict) -> str:
        diff = features['form_differential']
        if diff > 0.6:
            return 'home'
        elif diff < 0.4:
            return 'away'
        else:
            return 'draw'
    
    def _calculate_lmi(self, live_data: Dict, team: str) -> float:
        """Live Match Impact (LMI) calculation"""
        da = live_data.get(f'{team}_dangerous_attacks', 0) / 100
        sot = live_data.get(f'{team}_shots_on_target', 0) / 10
        poss = live_data.get(f'{team}_possession', 0) / 100
        attacks = live_data.get(f'{team}_attacks', 0) / 100
        
        lmi = 0.25*da + 0.20*sot + 0.15*poss + 0.10*attacks + 0.30
        return min(lmi, 1.0)
    
    def _generate_rationale(self, features: Dict, forebet: Dict, h2h: Dict) -> List[str]:
        """Generate 2-3 bullet rationale"""
        rationale = []
        
        # Form
        if features['form_differential'] > 0.6:
            rationale.append(f"Home team in superior form ({features['form_home']:.0%} vs {features['form_away']:.0%})")
        elif features['form_differential'] < 0.4:
            rationale.append(f"Away team showing better recent form")
        
        # H2H
        if h2h.get('total_meetings', 0) >= 3:
            rationale.append(f"H2H shows {h2h['btts_percentage']:.0f}% BTTS rate, avg {h2h['avg_goals_per_game']:.1f} goals")
        
        # Market
        if forebet and isinstance(forebet, dict):
            try:
                numeric_keys = {k: v for k, v in forebet.items() if isinstance(v, (int, float))}
                if numeric_keys:
                    top_key = max(numeric_keys, key=numeric_keys.get)
                    rationale.append(
                        f"Forebet favors {top_key} with {numeric_keys[top_key]*100:.0f}% probability"
                    )
            except Exception:
                pass
        
        return rationale[:3]


def get_enhanced_engine() -> EnhancedPredictionEngine:
    """Get enhanced prediction engine instance"""
    return EnhancedPredictionEngine()
