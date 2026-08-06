"""
Advanced Football Prediction Engine
Based on ELO ratings, Bivariate Poisson, and edge-based selection
Daily 25-Game Algorithm
"""

import numpy as np
import math
from typing import Dict, List, Tuple, Optional
from datetime import datetime, timezone
from collections import defaultdict
import logging

logger = logging.getLogger(__name__)


class PredictionConfig:
    """Configuration parameters"""
    
    # Training
    TRAIN_LOOKBACK_SEASONS = 3
    GOAL_CAP = 5
    
    # Home advantage per league
    HOME_ADV = {
        "default": 1.10,
        "Premier League": 1.12,
        "La Liga": 1.11,
        "Serie A": 1.09,
        "Bundesliga": 1.13,
        "Ligue 1": 1.10,
        "Champions League": 1.08,
        "Europa League": 1.08
    }
    
    # Average goals per team per match per league
    LEAGUE_GOALS_RATE = {
        "default": 1.35,
        "Premier League": 1.42,
        "La Liga": 1.38,
        "Serie A": 1.32,
        "Bundesliga": 1.48,
        "Ligue 1": 1.35,
        "Champions League": 1.40,
        "Europa League": 1.38
    }
    
    # ELO parameters
    ELO_BASE = 1500
    ELO_K = 14
    HCA_ELO = 55
    REGRESS_TO_MEAN = 0.20
    
    # Form
    FORM_HALFLIFE_MATCHES = 8
    
    # Context modifiers
    INJURY_MIN_PER_GOAL_IMPACT = 0.0006
    REST_PENALTY_PER_DAY_LT3 = 0.04
    
    # Bivariate Poisson correlation per league
    RHO_BIV_POIS = {
        "default": 0.10,
        "Premier League": 0.12,
        "La Liga": 0.10,
        "Serie A": 0.08,
        "Bundesliga": 0.14,
        "Champions League": 0.09
    }
    
    # Halftime parameters
    HT_RATE_ALPHA = {
        "default": 0.48,
        "Premier League": 0.50,
        "La Liga": 0.46,
        "Serie A": 0.44,
        "Bundesliga": 0.52
    }
    
    # Minimum edges
    MIN_EDGE = {
        "FT_1X2": 0.03,
        "OU25": 0.03,
        "BTTS": 0.03,
        "HT_O05": 0.04
    }
    
    # Selection caps
    MAX_PER_LEAGUE = 5
    MAX_PER_KICKOFF_WINDOW = 6
    MAX_DAILY_PICKS = 25
    
    # Staking
    STAKING_KELLY = 0.30
    MAX_STAKE_PER_BET = 0.75
    MAX_DAILY_STAKE = 6.0
    MAX_STAKE_PER_LEAGUE = 2.0


class AdvancedPredictionEngine:
    """Advanced prediction engine with ELO and Bivariate Poisson"""
    
    def __init__(self):
        self.config = PredictionConfig()
        self.elo_ratings = {}  # team_id -> elo
        self.league_means = {}  # league -> mean elo
        
    def get_home_adv(self, league: str) -> float:
        """Get home advantage for league"""
        return self.config.HOME_ADV.get(league, self.config.HOME_ADV["default"])
    
    def get_league_goals_rate(self, league: str) -> float:
        """Get average goals rate for league"""
        return self.config.LEAGUE_GOALS_RATE.get(league, self.config.LEAGUE_GOALS_RATE["default"])
    
    def get_rho(self, league: str) -> float:
        """Get correlation coefficient for league"""
        return self.config.RHO_BIV_POIS.get(league, self.config.RHO_BIV_POIS["default"])
    
    def get_ht_alpha(self, league: str) -> float:
        """Get halftime goal share for league"""
        return self.config.HT_RATE_ALPHA.get(league, self.config.HT_RATE_ALPHA["default"])
    
    def get_elo(self, team_id: int, league: str) -> float:
        """Get team ELO (initialize if not exists)"""
        key = f"{team_id}_{league}"
        if key not in self.elo_ratings:
            self.elo_ratings[key] = self.config.ELO_BASE
            logger.debug(f"Initialized ELO for {key}: {self.config.ELO_BASE}")
        else:
            logger.debug(f"Retrieved ELO for {key}: {self.elo_ratings[key]}")
        return self.elo_ratings[key]
    
    def get_league_mean_elo(self, league: str) -> float:
        """Get mean ELO for league"""
        return self.league_means.get(league, self.config.ELO_BASE)
    
    def calculate_attack_defense_multipliers(
        self, 
        elo_home: float, 
        elo_away: float,
        league: str,
        form_home: Dict,
        form_away: Dict
    ) -> Tuple[float, float, float, float]:
        """Calculate attack and defense multipliers from ELO and form.

        Semantics for the Poisson λ formula:
            lambda_home = league_rate * home_adv * ATT_home * DEF_away
            lambda_away = league_rate            * ATT_away * DEF_home

        So DEF_away is a multiplier for HOME scoring — it must be LARGE when
        the away team has a WEAK defence (i.e. conceded a lot → negative goal
        differential) and SMALL when their defence is strong.

        Previous bug: `form_def_away` grew with positive `gd_away` (strong away
        team → good defence) but was used as a multiplier for home scoring,
        which inverted the effect.
        """
        league_mean = self.get_league_mean_elo(league)
        
        # ELO differences (caps keep multipliers sane)
        elo_diff_home = max(-1.0, min(1.0, (elo_home - league_mean) / 400))
        elo_diff_away = max(-1.0, min(1.0, (elo_away - league_mean) / 400))
        
        # Per-game goal differential, capped at ±2.0 goals/game
        gd_home = form_home.get("gd", 0)
        gd_away = form_away.get("gd", 0)
        n_home = max(form_home.get("matches", 8), 1)
        n_away = max(form_away.get("matches", 8), 1)
        gd_rate_home = max(-2.0, min(2.0, gd_home / n_home))
        gd_rate_away = max(-2.0, min(2.0, gd_away / n_away))
        
        # Form coefficient — 0.25 keeps even very strong teams inside a
        # roughly 0.6×–1.65× band so lambdas stay realistic.
        FK = 0.25
        
        # Attack: larger when that team has positive GD (good scorers)
        form_att_home = math.exp(gd_rate_home * FK)
        form_att_away = math.exp(gd_rate_away * FK)
        # Defence-leakiness multiplier: larger when THIS team has NEGATIVE GD
        # (weak defence), used to amplify the OPPONENT'S scoring.
        form_def_away_leak = math.exp(-gd_rate_away * FK)
        form_def_home_leak = math.exp(-gd_rate_home * FK)
        
        # Combine with ELO
        ATT_home = math.exp(elo_diff_home) * form_att_home
        ATT_away = math.exp(elo_diff_away) * form_att_away
        DEF_away = math.exp(-elo_diff_away) * form_def_away_leak  # home-scoring multiplier
        DEF_home = math.exp(-elo_diff_home) * form_def_home_leak  # away-scoring multiplier
        
        return ATT_home, DEF_away, ATT_away, DEF_home
    
    def calculate_expected_goals(
        self,
        ATT_home: float,
        DEF_away: float,
        ATT_away: float,
        DEF_home: float,
        league: str,
        rest_days_home: int = 3,
        rest_days_away: int = 3,
        inj_minutes_home: float = 0,
        inj_minutes_away: float = 0
    ) -> Tuple[float, float]:
        """Calculate expected goals (λ) for both teams"""
        
        league_goals_rate = self.get_league_goals_rate(league)
        home_adv = self.get_home_adv(league)
        
        # Base rates
        lambda_home_base = league_goals_rate * home_adv * ATT_home * DEF_away
        lambda_away_base = league_goals_rate * ATT_away * DEF_home
        
        # Injury factors
        inj_fac_home = math.exp(-self.config.INJURY_MIN_PER_GOAL_IMPACT * inj_minutes_home)
        inj_fac_away = math.exp(-self.config.INJURY_MIN_PER_GOAL_IMPACT * inj_minutes_away)
        
        # Rest factors
        rest_fac_home = 1 - max(0, 3 - rest_days_home) * self.config.REST_PENALTY_PER_DAY_LT3
        rest_fac_away = 1 - max(0, 3 - rest_days_away) * self.config.REST_PENALTY_PER_DAY_LT3
        
        # Final lambda
        lambda_home = max(0.05, lambda_home_base * inj_fac_home * rest_fac_home)
        lambda_away = max(0.05, lambda_away_base * inj_fac_away * rest_fac_away)
        
        return lambda_home, lambda_away
    
    def bivariate_poisson_matrix(
        self,
        lambda_home: float,
        lambda_away: float,
        rho: float,
        goal_cap: int = 5
    ) -> np.ndarray:
        """
        Calculate score probability matrix using Bivariate Poisson
        Returns matrix M[g,h] where g=home goals, h=away goals
        """
        
        M = np.zeros((goal_cap + 1, goal_cap + 1))
        
        for g in range(goal_cap + 1):
            for h in range(goal_cap + 1):
                # Bivariate Poisson formula
                sum_k = 0
                for k in range(min(g, h) + 1):
                    term = (
                        (lambda_home ** (g - k) / math.factorial(g - k)) *
                        (lambda_away ** (h - k) / math.factorial(h - k)) *
                        (rho ** k / math.factorial(k))
                    )
                    sum_k += term
                
                M[g, h] = math.exp(-(lambda_home + lambda_away + rho)) * sum_k
        
        # Normalize (handle numerical drift)
        total = np.sum(M)
        if total > 0:
            M = M / total
        
        return M
    
    def probabilities_from_matrix(self, M: np.ndarray) -> Dict[str, float]:
        """Calculate market probabilities from score matrix.

        M[g, h] = P(home scores g, away scores h).
        Rows are home goals; columns are away goals. Therefore:
          HOME WIN = lower triangle (g > h) = np.tril(M, k=-1)
          AWAY WIN = upper triangle (h > g) = np.triu(M, k=1)
        """
        
        # 1X2
        p_home = np.sum(np.tril(M, k=-1))  # g > h → home wins
        p_draw = np.sum(np.diag(M))        # g = h
        p_away = np.sum(np.triu(M, k=1))   # h > g → away wins
        
        # Over/Under 2.5
        p_over_25 = 0
        for g in range(M.shape[0]):
            for h in range(M.shape[1]):
                if g + h >= 3:
                    p_over_25 += M[g, h]
        p_under_25 = 1 - p_over_25
        
        # BTTS
        p_btts = 0
        for g in range(1, M.shape[0]):
            for h in range(1, M.shape[1]):
                p_btts += M[g, h]
        p_no_btts = 1 - p_btts
        
        # Over/Under 1.5
        p_over_15 = 0
        for g in range(M.shape[0]):
            for h in range(M.shape[1]):
                if g + h >= 2:
                    p_over_15 += M[g, h]
        
        # Over/Under 3.5
        p_over_35 = 0
        for g in range(M.shape[0]):
            for h in range(M.shape[1]):
                if g + h >= 4:
                    p_over_35 += M[g, h]
        
        return {
            "home": float(p_home),
            "draw": float(p_draw),
            "away": float(p_away),
            "over_25": float(p_over_25),
            "under_25": float(p_under_25),
            "over_15": float(p_over_15),
            "over_35": float(p_over_35),
            "btts_yes": float(p_btts),
            "btts_no": float(p_no_btts)
        }
    
    def calculate_halftime_probabilities(
        self,
        lambda_home: float,
        lambda_away: float,
        league: str
    ) -> Dict[str, float]:
        """Calculate halftime market probabilities"""
        
        alpha = self.get_ht_alpha(league)
        rho = self.get_rho(league)
        
        # Halftime lambdas
        lambda_ht_home = alpha * lambda_home
        lambda_ht_away = alpha * lambda_away
        rho_ht = 0.6 * rho  # First half less correlated
        
        # Build HT matrix (cap at 3 goals each for HT)
        M_HT = self.bivariate_poisson_matrix(lambda_ht_home, lambda_ht_away, rho_ht, goal_cap=3)
        
        # HT 1X2 — same matrix orientation: rows=home goals, cols=away goals.
        # HOME WIN = lower triangle (row>col); AWAY WIN = upper triangle.
        p_ht_home = np.sum(np.tril(M_HT, k=-1))
        p_ht_draw = np.sum(np.diag(M_HT))
        p_ht_away = np.sum(np.triu(M_HT, k=1))
        
        # HT O/U 0.5
        p_ht_over_05 = 1 - M_HT[0, 0]
        
        # HT O/U 1.5
        p_ht_over_15 = 0
        for g in range(M_HT.shape[0]):
            for h in range(M_HT.shape[1]):
                if g + h >= 2:
                    p_ht_over_15 += M_HT[g, h]
        
        # HT BTTS
        p_ht_btts = 0
        for g in range(1, M_HT.shape[0]):
            for h in range(1, M_HT.shape[1]):
                p_ht_btts += M_HT[g, h]
        
        return {
            "ht_home": float(p_ht_home),
            "ht_draw": float(p_ht_draw),
            "ht_away": float(p_ht_away),
            "ht_over_05": float(p_ht_over_05),
            "ht_over_15": float(p_ht_over_15),
            "ht_btts": float(p_ht_btts)
        }
    
    def calculate_edges(
        self,
        probs: Dict[str, float],
        odds: Dict[str, float]
    ) -> Dict[str, float]:
        """Calculate edge for each market selection"""
        
        edges = {}
        
        for market, prob in probs.items():
            if market in odds and odds[market] > 0:
                # Implied probability (vig-removed)
                implied = 1 / odds[market]
                
                # Edge = model probability - implied probability
                edge = prob - implied
                edges[market] = edge
        
        return edges
    
    def calculate_confidence(self, probs: Dict[str, float]) -> float:
        """Calculate confidence using max-margin method"""
        
        # Get 1X2 probabilities
        p_1x2 = [probs.get("home", 0), probs.get("draw", 0), probs.get("away", 0)]
        p_1x2.sort(reverse=True)
        
        if len(p_1x2) >= 2:
            # Margin between top 2
            confidence = p_1x2[0] - p_1x2[1]
        else:
            confidence = 0
        
        return confidence
    
    def calculate_edge_score(
        self,
        edges: Dict[str, float],
        confidence: float
    ) -> float:
        """Calculate overall edge score for ranking"""
        
        # Find maximum edge across all markets
        max_edge = max(edges.values()) if edges else 0
        
        # EdgeScore = max_edge * (1 + confidence)
        edge_score = max_edge * (1 + confidence)
        
        return edge_score
    
    def generate_prediction(
        self,
        match: Dict,
        form_home: Dict,
        form_away: Dict,
        rest_days_home: int = 3,
        rest_days_away: int = 3
    ) -> Dict:
        """
        Generate advanced prediction for a match
        Returns comprehensive prediction with probabilities and edge scores
        """
        
        home_team_id = match["home_team"]["id"]
        away_team_id = match["away_team"]["id"]
        league = match["league"]["name"]
        
        # Get ELO ratings
        elo_home = self.get_elo(home_team_id, league)
        elo_away = self.get_elo(away_team_id, league)
        
        # Calculate attack/defense multipliers
        ATT_home, DEF_away, ATT_away, DEF_home = self.calculate_attack_defense_multipliers(
            elo_home, elo_away, league, form_home, form_away
        )
        
        # Calculate expected goals
        lambda_home, lambda_away = self.calculate_expected_goals(
            ATT_home, DEF_away, ATT_away, DEF_home, league,
            rest_days_home, rest_days_away
        )
        
        # Build score matrix
        rho = self.get_rho(league)
        M = self.bivariate_poisson_matrix(lambda_home, lambda_away, rho, self.config.GOAL_CAP)
        
        # Calculate probabilities
        probs = self.probabilities_from_matrix(M)
        
        # Halftime probabilities
        ht_probs = self.calculate_halftime_probabilities(lambda_home, lambda_away, league)
        probs.update(ht_probs)
        
        # Simulate odds (in production, fetch from bookmakers)
        odds = self.simulate_odds(probs)
        
        # Calculate edges
        edges = self.calculate_edges(probs, odds)
        
        # Calculate confidence and edge score
        confidence = self.calculate_confidence(probs)
        edge_score = self.calculate_edge_score(edges, confidence)
        
        return {
            "match_id": match.get("id"),
            "fixture_id": match.get("fixture_id"),
            "league": league,
            "kickoff_utc": match.get("date"),
            "lambda_home": round(lambda_home, 2),
            "lambda_away": round(lambda_away, 2),
            "elo_home": round(elo_home, 0),
            "elo_away": round(elo_away, 0),
            "probabilities": {k: round(v, 4) for k, v in probs.items()},
            "edges": {k: round(v, 4) for k, v in edges.items()},
            "confidence": round(confidence, 3),
            "edge_score": round(edge_score, 4),
            "odds": odds
        }
    
    def simulate_odds(self, probs: Dict[str, float]) -> Dict[str, float]:
        """Simulate bookmaker odds (with 5% margin)"""
        
        margin = 1.05  # 5% overround
        odds = {}
        
        for market, prob in probs.items():
            if prob > 0:
                fair_odds = 1 / prob
                odds[market] = round(fair_odds * margin, 2)
            else:
                odds[market] = 999.0
        
        return odds
    
    def kelly_stake(
        self,
        prob: float,
        odds: float,
        kelly_fraction: float = 0.30
    ) -> float:
        """Calculate fractional Kelly stake"""
        
        b = odds - 1
        if b <= 0 or prob <= 0:
            return 0.0
        
        kelly = (b * prob - (1 - prob)) / b
        stake = max(0, kelly) * kelly_fraction
        
        # Apply caps
        stake = min(stake, self.config.MAX_STAKE_PER_BET)
        
        return round(stake, 2)


# Global instance
prediction_engine = AdvancedPredictionEngine()
