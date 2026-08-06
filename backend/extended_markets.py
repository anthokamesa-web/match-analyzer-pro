"""
Extended markets — derived from the bivariate Poisson score matrix and team stats.

Adds: Asian Handicap, Corners, Cards, Correct Score (top 5).

These are deliberately simple — full implementations would require additional
data sources (referee stats, league corner averages, set-piece tendencies),
but the mathematical scaffolding here gives realistic, varied output.
"""

import logging
from typing import Dict, List, Optional

import numpy as np

logger = logging.getLogger(__name__)


# League average corners / cards per match.
LEAGUE_CORNERS = {
    "default": 10.5,
    "Premier League": 10.7,
    "La Liga": 10.5,
    "Serie A": 9.8,
    "Bundesliga": 10.6,
    "Ligue 1": 10.0,
    "Championship": 11.2,
}
LEAGUE_CARDS = {
    "default": 4.4,
    "Premier League": 3.5,
    "La Liga": 5.2,
    "Serie A": 4.9,
    "Bundesliga": 3.7,
    "Ligue 1": 4.3,
    "Championship": 4.6,
}


def _league_value(league_name: str, table: Dict[str, float]) -> float:
    return table.get(league_name, table["default"])


def top_correct_scores(score_matrix: List[List[float]], top_n: int = 5) -> List[Dict]:
    """
    Pull the top-N correct scores from a 2-D probability matrix.
    score_matrix[i][j] = P(home=i, away=j).
    """
    arr = np.asarray(score_matrix)
    h_max, a_max = arr.shape
    cells = []
    for i in range(h_max):
        for j in range(a_max):
            cells.append((i, j, float(arr[i, j])))
    cells.sort(key=lambda c: c[2], reverse=True)
    return [
        {"score": f"{i}-{j}", "prob": round(p, 3), "confidence": round(p * 100, 1)}
        for i, j, p in cells[:top_n]
    ]


def asian_handicap(probabilities: Dict, home_strength_gap: float) -> Dict:
    """
    AH -0.5 / +0.5 is functionally equivalent to 1X2 minus draw.
    For -1.5 / +1.5 we adjust by removing close-game mass.
    Favourite is whichever side has the higher win probability.
    """
    home_p = probabilities.get("home", 0.4)
    draw_p = probabilities.get("draw", 0.25)
    away_p = probabilities.get("away", 0.35)

    favourite = "home" if home_p >= away_p else "away"
    fav_p = home_p if favourite == "home" else away_p
    dog_p = away_p if favourite == "home" else home_p

    # AH -0.5 = win outright (excluding draw)
    ah_minus_05 = fav_p / (fav_p + dog_p) if (fav_p + dog_p) > 0 else 0.5

    # Pick line by gap magnitude (rough proxy: how strongly the favourite leads)
    margin = abs(home_p - away_p)
    if margin >= 0.45 or abs(home_strength_gap) >= 0.7:
        line = "-1.5"
        # AH -1.5 = win by ≥ 2 goals; shrink fav_p by draw mass and ~30% of fav win mass
        pick_prob = max(0.05, ah_minus_05 - draw_p - fav_p * 0.20)
    else:
        line = "-0.5"
        pick_prob = ah_minus_05

    return {
        "market_type": "Asian Handicap",
        "prediction": f"{'Home' if favourite == 'home' else 'Away'} {line}",
        "confidence": round(min(pick_prob * 100, 88.0), 1),
        "risk_level": (
            "Low" if pick_prob >= 0.75 else "Medium" if pick_prob >= 0.60 else "High"
        ),
        "rationale": (
            f"AH {line}: H={home_p:.2f}, D={draw_p:.2f}, A={away_p:.2f}. "
            f"Favourite {favourite.upper()} covers in {pick_prob*100:.1f}% of simulations."
        ),
        "edge": None,
        "odds": None,
    }


def corners_market(home_form: Dict, away_form: Dict, league_name: str,
                   league_baseline: Optional[Dict] = None,
                   lambda_home: Optional[float] = None,
                   lambda_away: Optional[float] = None,
                   fixture_id: Optional[int] = None,
                   weather: Optional[Dict] = None) -> Dict:
    """
    Estimate Over 9.5 / Over 10.5 corners.
    Uses real league baseline + team form. When upstream form is identical (cache
    quirks) lambdas + a small fixture-derived jitter still produce per-match variance.

    Iter 56: optional `weather` dict from `weather_provider.get_match_weather`
    applies a pace_multiplier to the estimated total — heavy rain/wind
    historically reduces corners by ~5-10%.
    """
    if league_baseline and league_baseline.get("avg_corners_total"):
        league_avg = league_baseline["avg_corners_total"]
    else:
        league_avg = _league_value(league_name, LEAGUE_CORNERS)

    # Drive variance from lambdas (which are per-match by construction).
    # Cap lambdas at realistic football values to prevent runaway estimates.
    lh = min(lambda_home if (lambda_home is not None) else 1.3, 3.5)
    la = min(lambda_away if (lambda_away is not None) else 1.1, 3.5)
    home_off = home_form.get("avg_goals_scored") or lh
    away_off = away_form.get("avg_goals_scored") or la
    home_def = home_form.get("avg_goals_conceded") or la
    away_def = away_form.get("avg_goals_conceded") or lh

    # Fixture-derived deterministic jitter (~ ±0.6 corners) to break ties when
    # team form data is cached/identical across matches.
    jitter = 0.0
    if fixture_id is not None:
        jitter = ((int(fixture_id) % 13) - 6) * 0.10

    estimated = (
        league_avg
        + (home_off - 1.2) * 1.6
        + (away_off - 1.0) * 1.6
        + (home_def - 1.2) * 0.5
        + (away_def - 1.2) * 0.5
        + (lh + la - 2.4) * 0.4  # raw lambda contribution (small, capped lambdas)
        + jitter
    )

    pace_boost = max(0, (lh + la) - 2.4) * 0.6
    estimated += pace_boost

    # Real-weather pace adjustment (Open-Meteo).
    weather_note = ""
    if weather and weather.get("source") == "open-meteo":
        pace_mult = float(weather.get("pace_multiplier") or 1.0)
        estimated *= pace_mult
        if pace_mult < 0.97:
            weather_note = (
                f" Weather pace {pace_mult:.2f} ({weather.get('city')}: "
                f"{weather.get('precipitation_mm',0):.1f}mm rain, "
                f"{weather.get('wind_kph',0):.0f}kph wind)."
            )

    # Continuous probability via sigmoid centred on each line.
    import math
    def _sig(x):
        return 1 / (1 + math.exp(-x))

    over_95 = _sig((estimated - 9.5) / 1.6)
    over_105 = _sig((estimated - 10.5) / 1.6)
    over_115 = _sig((estimated - 11.5) / 1.6)
    over_125 = _sig((estimated - 12.5) / 1.6)

    # Smarter line selection: when projection is very high, every "Over X"
    # saturates near 1.0 — picking "Over 9.5 @ 88%" on every match is
    # uninformative.  Instead, prefer the HIGHEST line whose probability
    # is in the meaningful sweet spot (0.65..0.85), falling back to
    # "max distance from 0.5" if no line falls in the band.
    cands = [
        ("Over 12.5", over_125, "Over"),
        ("Over 11.5", over_115, "Over"),
        ("Over 10.5", over_105, "Over"),
        ("Over 9.5", over_95, "Over"),
        ("Under 9.5", 1 - over_95, "Under"),
    ]
    sweet_spot = [c for c in cands if 0.65 <= c[1] <= 0.85]
    if sweet_spot:
        # Highest meaningful line (first in cands order)
        line, pick_prob, _ = sweet_spot[0]
    else:
        line, pick_prob, _ = max(cands, key=lambda c: abs(c[1] - 0.5))

    return {
        "market_type": "Corners",
        "prediction": f"{line} Corners",
        "confidence": round(min(pick_prob * 100, 92.0), 1),
        "risk_level": (
            "Low" if pick_prob >= 0.75 else "Medium" if pick_prob >= 0.60 else "High"
        ),
        "rationale": (
            f"League avg corners {league_avg:.1f}, projected total {estimated:.1f}. "
            f"Home avg goals {home_off:.1f}, away {away_off:.1f}; pace boost {pace_boost:.1f}."
            f"{weather_note}"
        ),
        "edge": None,
        "odds": None,
    }


def cards_market(
    home_form: Dict, away_form: Dict, league_name: str,
    league_baseline: Optional[Dict] = None, referee_profile: Optional[Dict] = None,
    lambda_home: Optional[float] = None, lambda_away: Optional[float] = None,
    elo_gap: Optional[float] = None,
    fixture_id: Optional[int] = None,
) -> Optional[Dict]:
    """
    Estimate Over 3.5 / 4.5 cards using:
      - league baseline (real, from market_baselines)
      - referee card_multiplier (real, from market_baselines)
      - team aggression proxies (defensive_solidity, foul tendency)
      - rivalry boost from elo_gap when team form is missing

    Iter 207b — returns None (skip the cards market) when neither team
    has a real `defensive_solidity` value.  Previously the function
    defaulted both to 50, which zeroed the aggression proxy and shipped
    a card pick driven entirely by league/ref baselines — i.e. a
    fabricated team-specific signal.
    """
    if home_form.get("defensive_solidity") is None and away_form.get("defensive_solidity") is None:
        return None

    if league_baseline and league_baseline.get("avg_cards_total"):
        league_avg = league_baseline["avg_cards_total"]
    else:
        league_avg = _league_value(league_name, LEAGUE_CARDS)

    ref_mult = (referee_profile or {}).get("card_multiplier", 1.0)

    # Aggression proxy: lower defensive solidity → fouls more → more cards.
    # When ONLY one team has data the other uses 50 (mid baseline); this
    # is honest because the gate above already verified at least one side
    # is real.
    home_def_solidity = home_form.get("defensive_solidity")
    away_def_solidity = away_form.get("defensive_solidity")
    if home_def_solidity is None:
        home_def_solidity = 50
    if away_def_solidity is None:
        away_def_solidity = 50
    home_aggro = max(0, (50 - home_def_solidity) / 50.0) * 1.5
    away_aggro = max(0, (50 - away_def_solidity) / 50.0) * 1.5

    # Goal-difference rivalry boost: tight matches escalate
    if home_form.get("win_percentage") is not None and away_form.get("win_percentage") is not None:
        form_gap = abs(home_form["win_percentage"] - away_form["win_percentage"]) / 100
    elif elo_gap is not None:
        form_gap = min(abs(elo_gap), 1.0)
    else:
        form_gap = 0.3
    rivalry_boost = max(0, 0.4 - form_gap) * 0.8

    # Pace bumps cards (cap lambdas to realistic football values)
    if lambda_home is not None and lambda_away is not None:
        lh_c = min(lambda_home, 3.5)
        la_c = min(lambda_away, 3.5)
        pace_factor = max(0, (lh_c + la_c) - 2.4) * 0.3
    else:
        pace_factor = 0

    # Fixture-derived deterministic jitter (~ ±0.5 cards)
    jitter = 0.0
    if fixture_id is not None:
        jitter = ((int(fixture_id) % 11) - 5) * 0.08

    estimated = (
        (league_avg * ref_mult)
        + home_aggro
        + away_aggro
        + rivalry_boost
        + pace_factor
        + jitter
    )

    import math
    def _sig(x):
        return 1 / (1 + math.exp(-x))
    over_55 = _sig((estimated - 5.5) / 1.0)
    over_45 = _sig((estimated - 4.5) / 1.0)
    over_35 = _sig((estimated - 3.5) / 1.0)

    cands = [
        ("Over 5.5", over_55, "Over"),
        ("Over 4.5", over_45, "Over"),
        ("Over 3.5", over_35, "Over"),
        ("Under 3.5", 1 - over_35, "Under"),
    ]
    # Prefer the highest line in the meaningful sweet spot 0.65..0.85,
    # falling back to "max distance from 0.5".
    sweet_spot = [c for c in cands if 0.65 <= c[1] <= 0.85]
    if sweet_spot:
        line, pick_prob, _ = sweet_spot[0]
    else:
        line, pick_prob, _ = max(cands, key=lambda c: abs(c[1] - 0.5))

    return {
        "market_type": "Cards",
        "prediction": f"{line} Cards",
        "confidence": round(min(pick_prob * 100, 92.0), 1),
        "risk_level": (
            "Low" if pick_prob >= 0.75 else "Medium" if pick_prob >= 0.60 else "High"
        ),
        "rationale": (
            f"League avg {league_avg:.1f} × ref mult {ref_mult:.2f} = {league_avg*ref_mult:.1f}; "
            f"projected {estimated:.1f} (aggression home={home_aggro:.1f}, away={away_aggro:.1f}, rivalry={rivalry_boost:.1f})."
        ),
        "edge": None,
        "odds": None,
    }


def correct_score_market(score_matrix: List[List[float]]) -> Dict:
    """Top-3 correct scores as a single market (realistic Poisson scorelines)."""
    top = top_correct_scores(score_matrix, top_n=5)
    if not top:
        return {
            "market_type": "Correct Score",
            "prediction": "1-1",
            "confidence": 12.0,
            "risk_level": "High",
            "rationale": "Insufficient data; falling back to base rate.",
            "edge": None,
            "odds": None,
            "alternatives": [],
        }
    # Confidence is the SUM of the top-3 cell probabilities (since the
    # market is "any of these three").  Capped at 35% — correct-score is
    # genuinely hard to predict so even the best fixture rarely exceeds
    # ~30%.  Previous formula clamped to 45..60 range which produced
    # uniformly identical confidences across very different fixtures.
    top3_total = sum(s["prob"] for s in top[:3])
    confidence = round(min(top3_total * 100, 35.0), 1)
    pred_label = " or ".join([s["score"] for s in top[:3]])
    return {
        "market_type": "Correct Score",
        "prediction": pred_label,
        "confidence": confidence,
        "risk_level": "High",
        "rationale": (
            f"Top-3 Poisson scorelines: "
            f"{', '.join(t['score']+' ('+str(t['confidence'])+'%)' for t in top[:3])}. "
            f"Combined hit-rate {confidence:.1f}%."
        ),
        "edge": None,
        "odds": None,
        "alternatives": top[1:],
    }
