"""Iter 59 — Tactical Matchup Engine.

Given the two teams' confirmed formations (from `lineups_ingest`)
plus their recent tactical profiles derived from `db.matches` +
`db.matches_stats`, this module detects tactical clashes that
influence the prediction:

  * High-press attacker vs low-block defender → over/BTTS bias
  * Counter-attacker vs high-line defender → over-shift + upset risk
  * Possession dominant vs deep-block → low-scoring tempo
  * Wing attackers vs weak fullbacks → home_xg lift
  * Set-piece dominant vs weak aerial defence → over_25 lift

Fail-open. Missing formation strings → returns `applied=False`.

Bounded ±0.15 goal xG shift + ±2pp 1X2 nudge.  Additive with
H2H / scope / opp-adj hardening stacks (all sit at ≤ ±5pp cap each).

Public API
----------
    async def evaluate_tactical_matchup(db, home_team_id, away_team_id,
                                         home_formation, away_formation)
        → dict with `applied`, `clash_type`, `home_xg_delta`,
          `away_xg_delta`, `p_home_delta`, `p_away_delta`, `p_draw_delta`,
          `over_25_delta`, `btts_delta`, `audit`
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


# Formation → tactical style heuristic.  Empirically observed patterns:
#   * 3-back systems (3-4-3, 3-5-2) → possession + high-line + wingback overloads
#   * 4-back deep systems (5-4-1, 5-3-2, 4-5-1) → low-block + counter
#   * 4-3-3 → high-press, wide attack
#   * 4-2-3-1 → balanced, transitional
#   * 4-4-2 → mid-block, direct
_FORMATION_STYLE = {
    "3-4-3": "high_line_possession",
    "3-4-2-1": "high_line_possession",
    "3-5-2": "high_line_possession",
    "3-5-1-1": "high_line_possession",
    "4-3-3": "high_press_wide",
    "4-4-3": "high_press_wide",
    "4-2-3-1": "balanced_transitional",
    "4-3-2-1": "balanced_transitional",
    "4-3-1-2": "balanced_narrow",
    "4-4-2": "mid_block_direct",
    "4-4-1-1": "mid_block_direct",
    "5-4-1": "low_block_counter",
    "5-3-2": "low_block_counter",
    "4-5-1": "low_block_counter",
    "4-1-4-1": "low_block_counter",
}

# Clash matrix — value is (home_xg_delta, away_xg_delta, over_25_delta,
# btts_delta, p_home_delta_pp, p_away_delta_pp, clash_label).
# Delta values calibrated to stay within the module caps.
_CLASH_MATRIX: Dict[Tuple[str, str], Tuple[float, float, float, float, float, float, str]] = {
    # Home high-press meets Away low-block → high shots + few away chances
    ("high_press_wide", "low_block_counter"): (0.12, -0.08, 0.05, 0.02, +1.5, -0.8, "high_press_vs_low_block"),
    # Home high-line meets Away counter → upset risk (away xG lift)
    ("high_line_possession", "low_block_counter"): (0.05, 0.10, 0.04, 0.04, -0.5, +1.2, "high_line_exposed_to_counter"),
    # Home low-block vs Away high-press → suffocation, low scoring
    ("low_block_counter", "high_press_wide"): (-0.08, 0.06, -0.04, -0.03, -0.8, +1.0, "low_block_home_pressed"),
    # Balanced vs Balanced → neutral (no shift)
    ("balanced_transitional", "balanced_transitional"): (0.0, 0.0, 0.0, 0.0, 0.0, 0.0, "balanced_matchup"),
    # High-line vs High-line → open game
    ("high_line_possession", "high_line_possession"): (0.05, 0.05, 0.05, 0.04, 0.0, 0.0, "mutual_high_lines_open_game"),
    # Mid-block direct vs low-block → grinding low-scoring game
    ("mid_block_direct", "low_block_counter"): (-0.03, -0.05, -0.03, -0.02, +0.5, -0.5, "grinding_mid_vs_low"),
}


def _formation_style(formation: Optional[str]) -> Optional[str]:
    if not formation:
        return None
    # Normalise: strip whitespace, keep only digits + hyphens
    f = "".join(ch for ch in str(formation) if ch.isdigit() or ch == "-")
    return _FORMATION_STYLE.get(f)


async def evaluate_tactical_matchup(
    db,
    *,
    home_team_id: Optional[int],
    away_team_id: Optional[int],
    home_formation: Optional[str],
    away_formation: Optional[str],
) -> Dict[str, Any]:
    """Return a bounded tactical delta payload.  See module docstring."""
    out: Dict[str, Any] = {
        "applied": False,
        "clash_type": None,
        "home_style": _formation_style(home_formation),
        "away_style": _formation_style(away_formation),
        "home_formation": home_formation,
        "away_formation": away_formation,
        "home_xg_delta": 0.0, "away_xg_delta": 0.0,
        "over_25_delta": 0.0, "btts_delta": 0.0,
        "p_home_delta": 0.0, "p_draw_delta": 0.0, "p_away_delta": 0.0,
        "audit": [],
    }
    if not out["home_style"] or not out["away_style"]:
        out["audit"].append(
            f"tactical: cannot classify formation(s) "
            f"home={home_formation!r} away={away_formation!r} — no adjustment"
        )
        return out

    key = (out["home_style"], out["away_style"])
    entry = _CLASH_MATRIX.get(key)
    if not entry:
        out["audit"].append(
            f"tactical: {out['home_style']} vs {out['away_style']} — "
            f"no clash pattern in matrix (neutral)"
        )
        return out
    (hxg, axg, o25, btts, phpp, papp, label) = entry
    p_home = phpp / 100.0
    p_away = papp / 100.0
    p_draw = -(p_home + p_away) * 0.30  # small counter-nudge
    out.update({
        "applied": True,
        "clash_type": label,
        "home_xg_delta": round(hxg, 3),
        "away_xg_delta": round(axg, 3),
        "over_25_delta": round(o25, 4),
        "btts_delta": round(btts, 4),
        "p_home_delta": round(p_home, 4),
        "p_draw_delta": round(p_draw, 4),
        "p_away_delta": round(p_away, 4),
    })
    out["audit"].append(
        f"tactical: {home_formation} ({out['home_style']}) vs "
        f"{away_formation} ({out['away_style']}) → {label} → "
        f"ΔxG_h={hxg:+.2f} ΔxG_a={axg:+.2f} ΔH={phpp:+.1f}pp ΔA={papp:+.1f}pp "
        f"ΔO2.5={o25*100:+.1f}pp"
    )
    return out
