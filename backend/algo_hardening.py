"""Iter 57 — Algorithm hardening layer.

Six institutional-grade improvements bundled into one cohesive module
so every prediction pipeline (Classic, Quantum, /gold) can consume
them from a single call.

  1. Opponent-adjusted form
  5. Result form vs performance form separation
  9. League strength normalisation
  12. Market-independent probability guarantee helper
  15. Data-quality confidence score
  20. Prediction veto (composed from all of the above)

Design rules
------------
* Every function is fail-open: missing data returns a neutral payload
  with `applied=False`, never an exception.
* All shifts are bounded (see individual functions) so no single
  hardening signal can dominate the ensemble.
* Fully composable — engines call `evaluate_prediction_veto(...)`
  which internally consumes the other five helpers.

Public API
----------
    compute_opponent_adjusted_form(db, team_id, upcoming_kickoff_iso, *,
                                    window=10)
    split_result_vs_performance_form(matches)
    normalise_xg_to_league(home_xg, away_xg, league_id, db)
    assert_market_independent(prediction_stage)      # audit helper
    compute_data_quality(payload) → {"score": 0..1, "components": {...}}
    evaluate_prediction_veto(prediction, *, data_quality,
                             h2h_conflict, opponent_adjusted_gap) → dict
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
# 1. Opponent-adjusted form
# ══════════════════════════════════════════════════════════════════
#
# For every recent settled match, compute the *expected* result given
# the opponent's Elo (via standard Elo win-probability) and compare it
# to the actual result.  A team that consistently beats stronger sides
# accumulates positive `opponent_adjusted_delta`; a team padding its
# record against weaker sides accumulates near-zero or negative delta
# (they didn't outperform expectations).
#
# We return both:
#   * `raw_form_ppg`  — classic ppg
#   * `adjusted_ppg`  — expected-adjusted ppg (equal to raw when the
#                       team meets exactly average opposition)
#   * `strength_of_schedule_elo` — mean Elo of opponents faced
#   * `outperformance` — adjusted_ppg − raw_form_ppg
# ══════════════════════════════════════════════════════════════════
def _elo_expected(rating_a: float, rating_b: float) -> float:
    """Standard Elo expected-score formula."""
    return 1.0 / (1.0 + 10.0 ** ((rating_b - rating_a) / 400.0))


async def compute_opponent_adjusted_form(
    db,
    team_id: int,
    upcoming_kickoff_iso: Optional[str] = None,
    *,
    window: int = 10,
    default_elo: float = 1500.0,
) -> Dict[str, Any]:
    """Return opponent-adjusted form metrics for the last `window`
    settled matches. Never raises."""
    out = {
        "team_id": int(team_id) if team_id else None,
        "window": window,
        "sample": 0,
        "raw_ppg": 0.0,
        "adjusted_ppg": 0.0,
        "outperformance": 0.0,
        "strength_of_schedule_elo": default_elo,
        "avg_expected_score": 0.5,
        "avg_actual_score": 0.5,
        "audit": [],
        "applied": False,
    }
    if not team_id:
        return out
    settled = {"$in": ["FT", "AET", "PEN"]}
    q: Dict[str, Any] = {
        "$or": [
            {"home_team.id": int(team_id), "$or": [{"status.short": settled}, {"status": settled}]},
            {"away_team.id": int(team_id), "$or": [{"status.short": settled}, {"status": settled}]},
        ],
    }
    if upcoming_kickoff_iso:
        q["date"] = {"$lt": upcoming_kickoff_iso}
    try:
        cursor = db["matches"].find(
            q,
            {"_id": 0, "home_team": 1, "away_team": 1, "goals": 1,
             "goals_home": 1, "goals_away": 1, "score": 1, "date": 1},
        ).sort("date", -1).limit(int(window))
        rows = await cursor.to_list(length=int(window))
    except Exception as e:
        logger.debug("opp-adj form fetch failed team=%s: %s", team_id, e)
        return out
    if not rows:
        return out

    # Pull our team's Elo once
    team_elo = default_elo
    try:
        doc = await db["quantum_elo_ratings"].find_one(
            {"team_id": int(team_id)}, {"_id": 0, "rating": 1},
        )
        if doc and doc.get("rating"):
            team_elo = float(doc["rating"])
    except Exception:
        pass

    total_pts = 0.0
    total_expected = 0.0
    total_actual = 0.0
    opp_elo_sum = 0.0
    n = 0
    for m in rows:
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        home_id = int(home.get("id") or 0)
        away_id = int(away.get("id") or 0)
        if team_id not in (home_id, away_id):
            continue
        gh = m.get("goals_home")
        ga = m.get("goals_away")
        if gh is None or ga is None:
            g = (m.get("goals") or {})
            gh = g.get("home") if isinstance(g, dict) else None
            ga = g.get("away") if isinstance(g, dict) else None
        try:
            gh = int(gh); ga = int(ga)
        except (TypeError, ValueError):
            continue
        is_home = (home_id == team_id)
        opp_id = away_id if is_home else home_id
        # Opponent Elo (fetch per-match — cheap; n<=10)
        opp_elo = default_elo
        try:
            odoc = await db["quantum_elo_ratings"].find_one(
                {"team_id": int(opp_id)}, {"_id": 0, "rating": 1},
            )
            if odoc and odoc.get("rating"):
                opp_elo = float(odoc["rating"])
        except Exception:
            pass
        gf = gh if is_home else ga
        gag = ga if is_home else gh
        if gf > gag: actual = 1.0; pts = 3
        elif gf < gag: actual = 0.0; pts = 0
        else: actual = 0.5; pts = 1
        # Home-advantage factor for Elo (~65-elo boost when at home).
        adjusted_team_elo = team_elo + (65.0 if is_home else -65.0)
        expected = _elo_expected(adjusted_team_elo, opp_elo)
        total_pts += pts
        total_expected += expected
        total_actual += actual
        opp_elo_sum += opp_elo
        n += 1

    if n == 0:
        return out
    raw_ppg = total_pts / n
    # "Adjusted" PPG: reward beating stronger-than-expected, penalise
    # padding against weaker-than-expected. Scaled around raw_ppg.
    outperf_score = (total_actual - total_expected) / n  # −0.5..+0.5
    # Convert to a PPG delta bounded ±0.8 (so a 2.0 PPG team meeting
    # top opposition and still winning shows up as ~2.5-2.8 adjusted).
    adjusted_ppg = max(0.0, min(3.0, raw_ppg + outperf_score * 1.6))
    out.update({
        "sample": n,
        "raw_ppg": round(raw_ppg, 3),
        "adjusted_ppg": round(adjusted_ppg, 3),
        "outperformance": round(adjusted_ppg - raw_ppg, 3),
        "strength_of_schedule_elo": round(opp_elo_sum / n, 1),
        "avg_expected_score": round(total_expected / n, 3),
        "avg_actual_score": round(total_actual / n, 3),
        "applied": True,
    })
    if abs(outperf_score) > 0.05:
        direction = "outperforming" if outperf_score > 0 else "underperforming"
        out["audit"].append(
            f"opp_adj_form: {n}m raw_ppg={raw_ppg:.2f} vs "
            f"adjusted={adjusted_ppg:.2f} — {direction} expected by "
            f"{outperf_score:+.2f} score/match against avg opp Elo "
            f"{opp_elo_sum/n:.0f}"
        )
    return out


def opponent_adjusted_delta(
    home_oaf: Dict[str, Any],
    away_oaf: Dict[str, Any],
) -> Dict[str, Any]:
    """Turn two opponent-adjusted-form payloads into a bounded
    1X2 nudge (±2pp) for the caller.  Only fires when both teams have
    ≥5 samples and non-trivial outperformance."""
    out = {"applied": False, "p_home_delta": 0.0, "p_draw_delta": 0.0,
           "p_away_delta": 0.0, "reason": None, "audit": []}
    if home_oaf.get("sample", 0) < 5 or away_oaf.get("sample", 0) < 5:
        out["reason"] = "insufficient_sample"
        return out
    home_gap = float(home_oaf.get("outperformance") or 0.0)
    away_gap = float(away_oaf.get("outperformance") or 0.0)
    gap = home_gap - away_gap        # ~[-1.6, +1.6]
    p_home = max(-0.02, min(0.02, gap * 0.015))
    p_away = -p_home * 0.85          # slight draw allowance
    p_draw = -(p_home + p_away)
    out.update({
        "applied": True,
        "p_home_delta": round(p_home, 4),
        "p_draw_delta": round(p_draw, 4),
        "p_away_delta": round(p_away, 4),
    })
    out["audit"].append(
        f"opp_adj_delta: home outperf={home_gap:+.2f} vs away={away_gap:+.2f} "
        f"(gap={gap:+.2f}) → ΔH={p_home*100:+.2f}pp ΔA={p_away*100:+.2f}pp"
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 5. Result form vs Performance form
# ══════════════════════════════════════════════════════════════════
def split_result_vs_performance_form(matches: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Given a list of match rows (already team-oriented — each having
    `result`, `goals_for`, `goals_against`, optional `xg`, `xga`,
    `shots_on_target`), return two form dictionaries that can be
    compared to spot over/under-performance vs underlying performance.

    Row shape (all fields optional except result/goals):
      { result: "W"|"D"|"L", goals_for, goals_against,
        xg?: float, xga?: float, shots_on_target?: int }
    """
    n = len(matches)
    if n == 0:
        return {"applied": False, "sample": 0,
                "result_form": {}, "performance_form": {},
                "divergence": 0.0, "regression_flag": None}
    result_pts = 0
    gf_total = 0; ga_total = 0
    xg_total = 0.0; xga_total = 0.0
    n_with_xg = 0
    shots_total = 0; sot_total = 0
    for m in matches:
        r = (m.get("result") or "").upper()
        result_pts += 3 if r == "W" else (1 if r == "D" else 0)
        gf_total += int(m.get("goals_for") or 0)
        ga_total += int(m.get("goals_against") or 0)
        if m.get("xg") is not None:
            try:
                xg_total += float(m["xg"]); xga_total += float(m.get("xga") or 0.0)
                n_with_xg += 1
            except (TypeError, ValueError):
                pass
        shots_total += int(m.get("shots") or 0)
        sot_total += int(m.get("shots_on_target") or 0)

    result_form = {
        "ppg": round(result_pts / n, 3),
        "gf_pm": round(gf_total / n, 3),
        "ga_pm": round(ga_total / n, 3),
        "goal_diff_pm": round((gf_total - ga_total) / n, 3),
    }
    performance_form: Dict[str, Any] = {"xg_available": n_with_xg}
    divergence = 0.0
    regression_flag = None
    if n_with_xg > 0:
        performance_form["xg_pm"] = round(xg_total / n_with_xg, 3)
        performance_form["xga_pm"] = round(xga_total / n_with_xg, 3)
        performance_form["xg_diff_pm"] = round((xg_total - xga_total) / n_with_xg, 3)
        # Divergence: how much the goals differ from xG.
        # +ve = scoring more than xG predicts (over-performing = unsustainable if extreme)
        # -ve = under-performing.
        goal_diff_pm = result_form["goal_diff_pm"]
        xg_diff_pm = performance_form["xg_diff_pm"]
        divergence = round(goal_diff_pm - xg_diff_pm, 3)
        if abs(divergence) >= 0.7:
            regression_flag = "over_performing" if divergence > 0 else "under_performing"
    if sot_total > 0:
        performance_form["shots_pm"] = round(shots_total / n, 2)
        performance_form["sot_pm"] = round(sot_total / n, 2)

    return {
        "applied": True,
        "sample": n,
        "result_form": result_form,
        "performance_form": performance_form,
        "divergence": divergence,
        "regression_flag": regression_flag,
        "audit": ([f"result/perf: goal_diff={result_form['goal_diff_pm']:+.2f} vs "
                    f"xg_diff={performance_form.get('xg_diff_pm', 'n/a')} → "
                    f"divergence={divergence:+.2f} ({regression_flag or 'stable'})"]
                    if n_with_xg > 0 else []),
    }


# ══════════════════════════════════════════════════════════════════
# 9. League strength normalisation
# ══════════════════════════════════════════════════════════════════
async def normalise_xg_to_league(
    home_xg: float,
    away_xg: float,
    league_id: Optional[int],
    db,
    *,
    global_league_avg: float = 2.65,
) -> Dict[str, Any]:
    """Scale raw xG by league-avg goals so cross-league comparisons
    (particularly UCL/UEL where teams from different leagues meet)
    are on a common footing.

    Returns {applied, league_avg_goals, adjusted_home_xg,
             adjusted_away_xg, ratio, audit}.
    """
    out = {"applied": False, "league_avg_goals": global_league_avg,
           "adjusted_home_xg": home_xg, "adjusted_away_xg": away_xg,
           "ratio": 1.0, "audit": []}
    if not league_id:
        return out
    try:
        # Prefer the quantum auto-learning table (has calibration).
        from quantum_engine.auto_learning import get_league_strength
        ls = await get_league_strength(db, int(league_id))
        if ls.get("samples", 0) < 20:
            out["audit"].append(f"league_norm: insufficient sample ({ls.get('samples')})")
            return out
        league_avg = float(ls.get("avg_goals") or global_league_avg)
    except Exception:
        # Fallback: raw aggregation from db.matches
        try:
            pipe = [
                {"$match": {"league.id": int(league_id),
                             "$or": [{"status": "FT"}, {"status.short": "FT"}],
                             "goals_home": {"$ne": None}}},
                {"$group": {"_id": None,
                             "avg": {"$avg": {"$add": ["$goals_home", "$goals_away"]}},
                             "n": {"$sum": 1}}},
            ]
            agg = [r async for r in db["matches"].aggregate(pipe)]
            if not agg or agg[0].get("n", 0) < 20:
                out["audit"].append("league_norm: no aggregate sample")
                return out
            league_avg = float(agg[0]["avg"])
        except Exception as e:
            out["audit"].append(f"league_norm: error {e}")
            return out
    # Normalise: an xG produced in a 3.0-avg league is 3.0/2.65 = 1.13x
    # inflated vs the global norm, so shrink by that factor.
    ratio = global_league_avg / max(0.5, league_avg)
    out.update({
        "applied": True,
        "league_avg_goals": round(league_avg, 3),
        "adjusted_home_xg": round(home_xg * ratio, 3),
        "adjusted_away_xg": round(away_xg * ratio, 3),
        "ratio": round(ratio, 3),
    })
    out["audit"].append(
        f"league_norm: league_avg={league_avg:.2f} vs global={global_league_avg:.2f} "
        f"→ ratio={ratio:.3f}, xG_h {home_xg:.2f}→{home_xg*ratio:.2f} "
        f"xG_a {away_xg:.2f}→{away_xg*ratio:.2f}"
    )
    return out


# ══════════════════════════════════════════════════════════════════
# 12. Market-independent probability guarantee
# ══════════════════════════════════════════════════════════════════
def assert_market_independent(stage_name: str, base_probs, market_odds) -> Dict[str, Any]:
    """Audit-only helper: caller passes the stage name + the model's
    OWN base probabilities computed WITHOUT any bookmaker input, plus
    the market_odds it plans to fold in later.  Returns a snapshot the
    engines can stamp for observability so we can prove the model
    prediction was derived independently first.

    This does not modify anything — it's a discipline enforcer via
    logging + audit trail so later reviewers can verify no leakage.
    """
    try:
        ph, pd, pa = base_probs
    except Exception:
        return {"independent_ok": False, "stage": stage_name,
                "reason": "base_probs_shape_invalid"}
    tot = float(ph or 0) + float(pd or 0) + float(pa or 0)
    if not (0.98 < tot < 1.02):
        return {"independent_ok": False, "stage": stage_name,
                "reason": "base_probs_do_not_sum_to_1"}
    return {
        "independent_ok": True,
        "stage": stage_name,
        "base_p_home": round(float(ph), 4),
        "base_p_draw": round(float(pd), 4),
        "base_p_away": round(float(pa), 4),
        "market_odds_present": bool(market_odds),
        "audit": (
            f"market_independent[{stage_name}]: base 1X2 "
            f"{float(ph)*100:.1f}/{float(pd)*100:.1f}/{float(pa)*100:.1f}% "
            f"computed BEFORE market odds "
            f"({'present' if market_odds else 'absent'})."
        ),
    }


# ══════════════════════════════════════════════════════════════════
# 15. Data-quality confidence score
# ══════════════════════════════════════════════════════════════════
def compute_data_quality(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Compute a 0..1 data-quality score for a prediction based on
    which supporting evidence is present + rich enough.

    Component thresholds (each contributes to a weighted average):
      * h2h        — need h2h_features.h2h_total_matches ≥ 3 → 1.0,
                     else scaled 0..1 by ratio
      * form       — need home & away form matches ≥ 5 → 1.0
      * xg         — need xg data present in performance form → 1.0
      * lineup     — currently we don't ingest lineups, so 0.5 baseline
      * scope      — scope_form.scope_ready → 1.0
      * odds       — market_odds present → 1.0

    Returns {score, components, deficient, audit}.
    """
    comp: Dict[str, float] = {}

    # H2H
    # Iter 82 — Multiple engines populate the h2h payload with different
    # key names.  `compute_h2h_features` (Iter 55) uses `h2h_total_matches`
    # nested under `features`, while the older `analyze_h2h_deep` path
    # (server.py:206) surfaces `meetings_played` at the top level.  The
    # legacy dossier + real-time predictions endpoint uses the latter
    # shape, so a match with 10 real H2H meetings was scoring H2H=0%
    # because we only inspected the nested `features` key.  Accept any of
    # the three known aliases so the score reflects the actual sample.
    h2h = (payload.get("h2h") or {})
    h2h_features = (h2h.get("features") if isinstance(h2h, dict) else None) or {}
    legacy_features = (h2h.get("h2h_features") if isinstance(h2h, dict) else None) or {}
    h2h_n = int(
        h2h_features.get("h2h_total_matches")
        or legacy_features.get("h2h_total_matches")
        or h2h.get("meetings_played")
        or h2h.get("total_matches")
        or h2h.get("matches_played")
        or 0
    )
    if h2h_n >= 8:  comp["h2h"] = 1.0
    elif h2h_n >= 3: comp["h2h"] = 0.7
    elif h2h_n >= 1: comp["h2h"] = 0.4
    else:            comp["h2h"] = 0.0

    # Form (home + away scope form)
    scope = payload.get("scope_form") or payload.get("scope_intelligence") or {}
    hd = (scope.get("home_domestic") or {}).get("matches", 0) if isinstance(scope, dict) else 0
    ad = (scope.get("away_domestic") or {}).get("matches", 0) if isinstance(scope, dict) else 0
    form_min = min(int(hd or 0), int(ad or 0))
    if form_min >= 10:  comp["form"] = 1.0
    elif form_min >= 5: comp["form"] = 0.7
    elif form_min >= 2: comp["form"] = 0.4
    else:               comp["form"] = 0.15

    # xG (perf form present?)
    perf = payload.get("performance_form") or {}
    comp["xg"] = 1.0 if perf.get("xg_available", 0) > 0 else 0.3

    # Lineup — Iter 58: read `_lineup_quality` from payload (fed by
    # `lineups_ingest.evaluate_lineup_quality`) when available; falls
    # back to neutral prior 0.5 when lineups not yet published.
    comp["lineup"] = float(payload.get("_lineup_quality") or 0.5)

    # Scope (continental readiness)
    comp["scope"] = 1.0 if scope.get("scope_ready") else 0.6

    # Odds
    comp["odds"] = 1.0 if payload.get("market_odds") else 0.5

    weights = {"h2h": 0.20, "form": 0.30, "xg": 0.15,
               "lineup": 0.10, "scope": 0.10, "odds": 0.15}
    score = sum(comp[k] * weights[k] for k in weights)
    deficient = [k for k, v in comp.items() if v < 0.5]
    return {
        "score": round(score, 3),
        "components": {k: round(v, 3) for k, v in comp.items()},
        "deficient": deficient,
        "audit": (f"data_quality: score={score:.2f} "
                    f"components={ {k: round(v, 2) for k, v in comp.items()} } "
                    f"deficient={deficient or 'none'}"),
    }


# ══════════════════════════════════════════════════════════════════
# 20. Prediction veto
# ══════════════════════════════════════════════════════════════════
def evaluate_prediction_veto(
    prediction: Dict[str, Any],
    *,
    data_quality: Dict[str, Any],
    h2h_conflict: bool = False,
    opponent_adjusted_gap: float = 0.0,
    performance_divergence: float = 0.0,
    regression_flag: Optional[str] = None,
) -> Dict[str, Any]:
    """Given a candidate high-confidence prediction and all supporting
    hardening signals, decide whether to publish as-is, dampen the
    confidence, or flag as unsuitable.

    Rules (multiplicatively composed, capped at 45% total dampening):
      * data_quality.score < 0.55            → dampen 25%
      * h2h_conflict True                    → dampen 15%
      * regression_flag "over_performing"    → dampen 15%
      * |opponent_adjusted_gap| > 0.3 vs picked side → dampen 10%
      * confidence < 60% + any deficiency    → no change (already low)

    If original confidence ≥ 78% AND ≥ 2 rules fire → veto (flag as
    unsuitable, don't publish this pick at all).
    """
    original_conf = float(prediction.get("confidence", prediction.get("probability", 0.0)) or 0.0)
    # Normalise to 0..1 scale
    if original_conf > 1.5:
        original_conf = original_conf / 100.0

    dampens: List[Tuple[str, float]] = []
    if float(data_quality.get("score", 1.0)) < 0.55:
        dampens.append(("data_quality_low", 0.25))
    if h2h_conflict:
        dampens.append(("h2h_conflict", 0.15))
    if regression_flag == "over_performing":
        dampens.append(("over_performing_form", 0.15))
    if abs(opponent_adjusted_gap) > 0.3:
        dampens.append(("opponent_adj_disagreement", 0.10))

    total_dampen = 0.0
    for _, d in dampens:
        total_dampen = 1.0 - (1.0 - total_dampen) * (1.0 - d)  # multiplicative
    total_dampen = min(0.45, total_dampen)

    veto_flag = False
    if original_conf >= 0.78 and len(dampens) >= 2:
        veto_flag = True

    adjusted_conf = original_conf * (1.0 - total_dampen)

    audit = []
    if dampens:
        audit.append("veto_rules_fired: " + ", ".join(f"{n}(-{d*100:.0f}%)" for n, d in dampens))
    audit.append(
        f"veto: original={original_conf*100:.1f}% "
        f"→ adjusted={adjusted_conf*100:.1f}% "
        f"(dampen={total_dampen*100:.1f}%)"
        + (" VETOED" if veto_flag else "")
    )
    return {
        "veto_flag": veto_flag,
        "adjusted_confidence_pct": round(adjusted_conf * 100.0, 1),
        "original_confidence_pct": round(original_conf * 100.0, 1),
        "dampen_total_pct": round(total_dampen * 100.0, 1),
        "rules_fired": [n for n, _ in dampens],
        "audit": audit,
    }
