"""
Iter 134 — Market-aware context nudges.

Lifts the raw confidence number of a prediction up/down by a bounded amount
(±6 pp) based on rich per-team home/away and 1st-half/2nd-half goal stats
extracted from API-Sports `/teams/statistics`.

Design philosophy:
  - ADDITIVE adjustments only (never replace the underlying ELO/Poisson math)
  - Hard caps (no single nudge > ±6 pp) so a buggy signal can't blow up confidence
  - Per-market dispatch — only the signals relevant to a given pick contribute
  - All inputs are robust to missing data (default-safe stats from the
    enriched TeamStatisticsAnalyzer fall back to neutral 0 nudge)

Usage:
    nudge = compute_market_nudge(
        market="HT BTTS",
        home_stats=team_stats_home, away_stats=team_stats_away,
        league_baseline={"ht_btts_rate": 0.32, ...},
    )
    adjusted_confidence = base_confidence + nudge   # nudge already in pp
"""
from typing import Dict, Any, Optional

MAX_NUDGE_PP = 6.0          # ±6 percentage points hard cap per market
SIGNAL_WEIGHT_HOME_FORM    = 1.5
SIGNAL_WEIGHT_GOAL_TIMING  = 1.2
SIGNAL_WEIGHT_SCORING_RATE = 1.0


def _clip(v: float, lo: float = -MAX_NUDGE_PP, hi: float = MAX_NUDGE_PP) -> float:
    return max(lo, min(hi, v))


def _safe_get(d: Optional[Dict], key: str, default: float = 0.0) -> float:
    if not d:
        return default
    v = d.get(key)
    return float(v) if v is not None else default


def compute_market_nudge(
    market: str,
    home_stats: Optional[Dict[str, Any]],
    away_stats: Optional[Dict[str, Any]],
    league_baseline: Optional[Dict[str, float]] = None,
    home_pressure: Optional[Dict[str, Any]] = None,
    away_pressure: Optional[Dict[str, Any]] = None,
    prediction_text: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Returns {nudge_pp, signals: [...]} where nudge_pp is the bounded
    confidence delta to add to the model's raw confidence.

    `market` accepts the canonical market names used elsewhere:
      "1X2 Match Result", "Double Chance", "Draw No Bet (DNB)",
      "BTTS", "HT BTTS", "HT O/U 0.5", "Over/Under 2.5", "HT Result"
    """
    if not market or (not home_stats and not away_stats):
        return {"nudge_pp": 0.0, "signals": []}

    m = market.lower()
    baseline = league_baseline or {}
    signals = []

    def _add_signal(name, raw, weight):
        clipped = _clip(raw * weight)
        signals.append({"name": name, "raw_pp": round(raw, 2), "weight": weight, "applied_pp": round(clipped, 2)})

    # ── 1X2 / Double Chance / DNB ────────────────────────────────────
    if "1x2" in m or "double chance" in m or "dnb" in m or "draw no bet" in m or "ht result" in m:
        # The home team's home-record vs the away team's away-record
        # — venue is hugely predictive but the legacy model only knew totals.
        home_win_rate_at_home = _safe_get(home_stats, "home_win_rate")
        away_win_rate_away    = _safe_get(away_stats, "away_win_rate")
        # League-average home win rate is ~46%, away win rate ~28%.
        home_edge_pp = (home_win_rate_at_home - 0.46) * 12      # ±~6 at extremes
        away_edge_pp = (0.28 - away_win_rate_away) * 12         # weaker away team helps home
        _add_signal("home_form_at_home", home_edge_pp, SIGNAL_WEIGHT_HOME_FORM)
        _add_signal("away_weakness_away", away_edge_pp, SIGNAL_WEIGHT_HOME_FORM * 0.6)

        # Defensive solidity at home
        home_cs_rate = _safe_get(home_stats, "clean_sheet_rate_home")
        cs_pp = (home_cs_rate - 0.25) * 8   # league avg cs ~25%
        _add_signal("home_clean_sheet_rate", cs_pp, 0.8)

        # Streaks — overwhelming or collapsing teams should move the line
        if (home_stats or {}).get("biggest_win_streak", 0) >= 5:
            _add_signal("home_hot_streak", 1.0, 1.0)
        if (away_stats or {}).get("biggest_loss_streak", 0) >= 4:
            _add_signal("away_cold_streak", 0.8, 1.0)

    # ── BTTS (Both Teams to Score, full match) ───────────────────────
    elif m == "btts" or "both teams to score" in m:
        # Home team's home scoring × away team's away scoring drives BTTS up.
        h_scoring = _safe_get(home_stats, "home_goals_for_avg")
        a_scoring = _safe_get(away_stats, "away_goals_for_avg")
        h_concede = _safe_get(home_stats, "home_goals_against_avg")
        a_concede = _safe_get(away_stats, "away_goals_against_avg")
        # League avg ~1.45 goals scored per home team, ~1.10 per away team.
        scoring_combo = ((h_scoring - 1.45) + (a_scoring - 1.10)) * 2.5
        _add_signal("combined_scoring", scoring_combo, SIGNAL_WEIGHT_SCORING_RATE)
        # If both teams concede regularly, BTTS likelihood rises further.
        concede_combo = ((h_concede - 1.10) + (a_concede - 1.45)) * 2.0
        _add_signal("combined_concede", concede_combo, SIGNAL_WEIGHT_SCORING_RATE * 0.7)

        # Failed-to-score rate KILLS BTTS plays — penalize hard.
        fts_home = _safe_get(home_stats, "failed_to_score_rate_total")
        fts_away = _safe_get(away_stats, "failed_to_score_rate_total")
        if fts_home > 0.35:
            _add_signal("home_anaemic_attack", -fts_home * 8, 1.0)
        if fts_away > 0.40:
            _add_signal("away_anaemic_attack", -fts_away * 8, 1.0)

    # ── HT BTTS / HT O/U 0.5 — first-half centric ────────────────────
    elif "ht btts" in m or m.startswith("ht b"):
        # Weighted by both teams' 1st-half scoring tendency.
        h_ht_share = _safe_get(home_stats, "gf_ht_share", 0.42)
        a_ht_share = _safe_get(away_stats, "gf_ht_share", 0.42)
        # League average ~42% goals come in 1st half; teams that
        # over-index in 1st half (>50%) signal fast starters.
        timing_pp = ((h_ht_share - 0.42) + (a_ht_share - 0.42)) * 14
        _add_signal("combined_ht_timing", timing_pp, SIGNAL_WEIGHT_GOAL_TIMING)

        # First-half scoring rates per game
        h_ht_avg = _safe_get(home_stats, "ht_goals_for_avg", 0.5)
        a_ht_avg = _safe_get(away_stats, "ht_goals_for_avg", 0.5)
        ht_rate_pp = ((h_ht_avg + a_ht_avg) - 1.0) * 3   # league avg ~0.5+0.5
        _add_signal("ht_goal_rate", ht_rate_pp, 1.0)

        # League baseline override (if provided)
        baseline_rate = baseline.get("ht_btts_rate")
        if baseline_rate is not None:
            league_pp = (baseline_rate - 0.30) * 5   # ~30% league avg
            _add_signal("league_ht_btts_baseline", league_pp, 0.7)

    elif "ht o/u 0.5" in m or "ht over/under 0.5" in m:
        h_ht_avg = _safe_get(home_stats, "ht_goals_for_avg", 0.5)
        a_ht_avg = _safe_get(away_stats, "ht_goals_for_avg", 0.5)
        h_ht_conc = _safe_get(home_stats, "ht_goals_against_avg", 0.5)
        a_ht_conc = _safe_get(away_stats, "ht_goals_against_avg", 0.5)
        # Probability AT LEAST one goal in HT — punish defensive sides.
        h_threat = (h_ht_avg + a_ht_conc) - 1.0
        a_threat = (a_ht_avg + h_ht_conc) - 1.0
        _add_signal("ht_combined_threat", (h_threat + a_threat) * 3.5, SIGNAL_WEIGHT_GOAL_TIMING)

    # ── O/U 2.5 ──────────────────────────────────────────────────────
    elif "over/under 2.5" in m or "over 2.5" in m or "under 2.5" in m:
        h_score_avg = _safe_get(home_stats, "home_goals_for_avg")
        a_score_avg = _safe_get(away_stats, "away_goals_for_avg")
        h_conc_avg  = _safe_get(home_stats, "home_goals_against_avg")
        a_conc_avg  = _safe_get(away_stats, "away_goals_against_avg")
        # Expected total goals — league avg ~2.55.
        exp_total = (h_score_avg + a_conc_avg + a_score_avg + h_conc_avg) / 2
        exp_pp = (exp_total - 2.55) * 4
        if "under" in m:
            exp_pp = -exp_pp
        _add_signal("expected_total_goals", exp_pp, SIGNAL_WEIGHT_SCORING_RATE)

    # Sum and clip
    total = sum(s["applied_pp"] for s in signals)

    # ── League pressure overlay (Iter 134b) ─────────────────────────
    # Highly-motivated teams (relegation fight / European chase /
    # bad form needing points) historically outperform their raw
    # base rate.  Apply a small bounded nudge for the markets where
    # team motivation actually matters (Win / DC / DNB).
    if (home_pressure or away_pressure) and (
        "1x2" in m or "double chance" in m or "dnb" in m
        or "draw no bet" in m or "ht result" in m
    ):
        hp = (home_pressure or {}).get("score") or 0.0
        ap = (away_pressure or {}).get("score") or 0.0
        pred_l = (prediction_text or "").lower()
        # Map [0, 1] pressure → [0, +3pp] for the side under pressure
        # when the pick is on that side; small negative drag (~-1.5pp)
        # when the pick is AGAINST the high-pressure side.
        def _push(side_pressure: float, on_side: bool) -> float:
            mag = min(side_pressure, 1.0) * 3.0
            return mag if on_side else -mag * 0.5
        if "home" in pred_l:
            signals.append({
                "name": "league_pressure_home",
                "raw_pp": round(_push(hp, True), 2),
                "weight": 1.0,
                "applied_pp": round(_clip(_push(hp, True)), 2),
            })
            signals.append({
                "name": "league_pressure_away_drag",
                "raw_pp": round(_push(ap, False), 2),
                "weight": 1.0,
                "applied_pp": round(_clip(_push(ap, False)), 2),
            })
        elif "away" in pred_l:
            signals.append({
                "name": "league_pressure_away",
                "raw_pp": round(_push(ap, True), 2),
                "weight": 1.0,
                "applied_pp": round(_clip(_push(ap, True)), 2),
            })
            signals.append({
                "name": "league_pressure_home_drag",
                "raw_pp": round(_push(hp, False), 2),
                "weight": 1.0,
                "applied_pp": round(_clip(_push(hp, False)), 2),
            })
        total = sum(s["applied_pp"] for s in signals)

    total_clipped = _clip(total)
    return {
        "nudge_pp": round(total_clipped, 2),
        "raw_nudge_pp": round(total, 2),
        "capped": abs(total) > MAX_NUDGE_PP,
        "signals": signals,
    }


def apply_nudge_to_prediction(pred: Dict[str, Any], nudge_pp: float) -> Dict[str, Any]:
    """In-place: bump prediction['confidence'] by nudge_pp, clipped to [1, 99]
    so we never produce > 99% / < 1% confidence values that the calibration
    layer can't reason about."""
    base = float(pred.get("confidence") or 50.0)
    adjusted = max(1.0, min(99.0, base + nudge_pp))
    pred["confidence_base"] = round(base, 2)
    pred["confidence_nudge_pp"] = round(nudge_pp, 2)
    pred["confidence"] = round(adjusted, 2)
    return pred
