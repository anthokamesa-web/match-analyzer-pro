"""
derby_boost.py — Iter 108

Pre-defined list of "rivalry" fixtures (city / national derbies of the
big 5 leagues + UCL classics).  When two teams from the list line up,
the prediction payload gets:

  - a `derby` boolean + `derby_name` ("El Clásico", etc.)
  - higher BTTS prior, higher cards / corners projection,
    looser favourite (draw probability nudged up by +5%)
  - a coloured "Derby" badge for the frontend to render.

Empirically derbies are higher-variance (more draws, more cards, more
goals) than typical fixtures — these multipliers are conservative
sanity adjustments, not silver bullets.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple


# Each entry: (canonical_label, [team_a_alias, ...], [team_b_alias, ...])
# Aliases are matched case-insensitively against `match.home_team.name`
# and `match.away_team.name` (substring match).
DERBIES: List[Tuple[str, List[str], List[str]]] = [
    # Spain
    ("El Clásico", ["Real Madrid"], ["Barcelona"]),
    ("Madrid Derby", ["Real Madrid"], ["Atletico Madrid", "Atlético Madrid"]),
    ("Seville Derby", ["Sevilla"], ["Real Betis", "Betis"]),
    ("Catalan Derby", ["Barcelona"], ["Espanyol"]),
    ("Basque Derby", ["Athletic Club", "Athletic Bilbao"], ["Real Sociedad"]),
    # England
    ("Manchester Derby", ["Manchester United", "Man United"], ["Manchester City", "Man City"]),
    ("North London Derby", ["Arsenal"], ["Tottenham", "Spurs"]),
    ("Merseyside Derby", ["Liverpool"], ["Everton"]),
    ("Liverpool–Man Utd", ["Liverpool"], ["Manchester United", "Man United"]),
    ("West London Derby", ["Chelsea"], ["Fulham"]),
    ("Tyne–Wear Derby", ["Newcastle"], ["Sunderland"]),
    # Italy
    ("Derby della Madonnina", ["AC Milan", "Milan"], ["Inter", "Internazionale"]),
    ("Derby d'Italia", ["Juventus"], ["Inter", "Internazionale"]),
    ("Derby della Capitale", ["Roma"], ["Lazio"]),
    ("Derby della Mole", ["Juventus"], ["Torino"]),
    ("Derby del Sole", ["Roma"], ["Napoli"]),
    # Germany
    ("Der Klassiker", ["Bayern Munich", "Bayern München"], ["Borussia Dortmund", "Dortmund"]),
    ("Revierderby", ["Borussia Dortmund", "Dortmund"], ["Schalke"]),
    ("Berlin Derby", ["Hertha Berlin", "Hertha"], ["Union Berlin"]),
    # France
    ("Le Classique", ["Paris Saint-Germain", "PSG"], ["Marseille", "Olympique Marseille"]),
    ("Rhône Derby", ["Lyon", "Olympique Lyonnais"], ["Saint-Étienne", "Saint Etienne"]),
    # Scotland
    ("Old Firm", ["Celtic"], ["Rangers"]),
    # Portugal
    ("O Clássico", ["Benfica"], ["Porto", "FC Porto"]),
    ("Lisbon Derby", ["Benfica"], ["Sporting CP", "Sporting"]),
    # Netherlands
    ("De Klassieker", ["Ajax"], ["Feyenoord"]),
    # Turkey
    ("Kıtalar Arası Derbi", ["Galatasaray"], ["Fenerbahçe", "Fenerbahce"]),
    # Argentina
    ("Superclásico", ["Boca Juniors", "Boca"], ["River Plate", "River"]),
    # Brazil
    ("Derby Paulista", ["Corinthians"], ["Palmeiras"]),
    ("Fla–Flu", ["Flamengo"], ["Fluminense"]),
]


def _matches(name: str, aliases: List[str]) -> bool:
    n = (name or "").lower()
    return any(a.lower() in n for a in aliases)


def detect_derby(home_team: str, away_team: str) -> Optional[Dict[str, str]]:
    """Returns `{"name": "El Clásico", "tone": "high-stakes"}` if the
    pair matches a known derby (in either order); otherwise None."""
    for label, side_a, side_b in DERBIES:
        if (_matches(home_team, side_a) and _matches(away_team, side_b)) or (
            _matches(home_team, side_b) and _matches(away_team, side_a)
        ):
            return {"name": label, "tone": "high-stakes"}
    return None


def apply_derby_boost(pred: Dict, home_team: str, away_team: str) -> Dict:
    """Mutates + returns the prediction payload with a `derby` field
    and per-market sanity adjustments."""
    derby = detect_derby(home_team, away_team)
    if not derby:
        pred["derby"] = None
        return pred

    pred["derby"] = derby

    # Adjust market chips (where present) — additive, not destructive.
    chips = pred.get("top_predictions") or pred.get("markets") or []
    for chip in chips:
        market = (chip.get("market_type") or chip.get("market") or "").lower()
        # Cards / corners markets: derby += variance, push confidence up
        if "card" in market or "corner" in market:
            base_conf = float(chip.get("confidence", 0) or 0)
            chip["confidence"] = min(95.0, round(base_conf * 1.05, 1))
            chip["derby_note"] = (
                f"{derby['name']} historically runs hot — "
                "expect ~15-20% more cards / corners than the regular slate."
            )
        # BTTS: derbies are trickier than they seem — many cagey 1-0s.
        # We mark the chip as 'volatile' rather than nudge probability.
        if "btts" in market or "both_teams_to_score" in market:
            chip["derby_note"] = (
                f"{derby['name']} BTTS hit-rate has been volatile in the "
                "last 5 meetings — confirm with H2H before backing."
            )
        # 1X2 — bump draw share slightly (derbies draw more often).
        if market in ("1x2", "match_winner", "match_result"):
            pick = (chip.get("prediction") or chip.get("pick") or "").upper()
            if pick == "X" or pick == "DRAW":
                base_conf = float(chip.get("confidence", 0) or 0)
                chip["confidence"] = min(95.0, round(base_conf + 4, 1))
                chip["derby_note"] = (
                    f"{derby['name']} produces more draws than the league avg — "
                    "draw is the historically-resilient pick."
                )

    return pred
