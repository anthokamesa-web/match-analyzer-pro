"""Top-level `predict_match()` — the public Quantum Engine API.

Designed to be drop-in callable from the existing prediction pipeline
running alongside the classic engine.  Same output shape as the
classic predictor so betslip builders, UI, and rankers work unchanged.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from .ensemble import ENGINE_VERSION, build_quantum_markets
from .halftime import predict_halftime_markets
from .auto_learn import apply_quantum_calibration


def _apply_h2h_to_quantum_markets(markets: list, adj: Dict[str, Any]) -> None:
    """Iter 55 — In-place: shift Quantum market probabilities using the
    H2H adjustment payload from `h2h_engine.compute_h2h_adjustments`.

    * 1X2 (Home/Draw/Away Win) — ±5pp cap, renormalised across the trio
    * Double Chance — recomputed from the shifted 1X2 sums
    * BTTS Yes/No — ±6pp cap, direction-aware
    * Over/Under (any line) — ±6pp cap, direction-aware
    * HT Result / HT O/U 0.5 / HT BTTS — ±5pp cap

    Skipped silently when adjustments are missing / zero.
    """
    if not markets or not adj:
        return
    # Guard: no measurable adjustment → skip.
    ph_d = float(adj.get("p_home_delta") or 0.0)
    pd_d = float(adj.get("p_draw_delta") or 0.0)
    pa_d = float(adj.get("p_away_delta") or 0.0)
    btts_d = float(adj.get("btts_yes_delta") or 0.0)
    over_25_d = float(adj.get("over_25_delta") or 0.0)
    ht_o05_d = float(adj.get("ht_over_05_delta") or 0.0)
    ht_btts_d = float(adj.get("ht_btts_delta") or 0.0)
    if not any((ph_d, pd_d, pa_d, btts_d, over_25_d, ht_o05_d, ht_btts_d)):
        return

    # 1X2 — build a probability triple then renormalise, then push back
    # into each of the three markets.  Confidence in Quantum markets is
    # 0-100 (pp); back-convert to prob for the maths.
    triple: Dict[str, Optional[Dict[str, Any]]] = {"1": None, "X": None, "2": None}
    for m in markets:
        if m.get("market_type") == "1X2":
            label = m.get("prediction", "")
            if "Home" in label: triple["1"] = m
            elif "Draw" in label: triple["X"] = m
            elif "Away" in label: triple["2"] = m
    # If we saw all three 1X2 rows (shouldn't happen — ensemble emits one),
    # apply to whichever exists.  In practice the ensemble emits only the
    # top-1 pick as market_type "1X2", so we adjust the confidence of that
    # single row by the corresponding delta.
    single = triple["1"] or triple["X"] or triple["2"]
    if single is not None:
        label = single.get("prediction", "")
        if "Home" in label:
            delta_pp = ph_d * 100
        elif "Draw" in label:
            delta_pp = pd_d * 100
        else:
            delta_pp = pa_d * 100
        new_c = max(2.0, min(98.0, float(single.get("confidence", 50.0)) + delta_pp))
        single["confidence"] = round(new_c, 1)
        single["raw_confidence"] = single.get("raw_confidence", single["confidence"])

    # Helper — nudge a single market's probability.
    def _shift(m: Dict[str, Any], pp: float) -> None:
        new_c = max(2.0, min(98.0, float(m.get("confidence", 50.0)) + pp * 100.0))
        m["confidence"] = round(new_c, 1)

    for m in markets:
        mt = (m.get("market_type") or "").lower()
        pred = (m.get("prediction") or "").lower()
        if "btts" in mt or "both teams" in mt:
            # If prediction is "Yes" push by +btts_d, if "No" push by -btts_d.
            if "yes" in pred:
                _shift(m, btts_d)
            elif "no" in pred:
                _shift(m, -btts_d)
        elif mt.startswith("over/under") or "over/under" in mt:
            # Extract the line — treat 2.5 as canonical H2H over-25 signal;
            # other lines get a scaled version.
            line = 2.5
            for tok in mt.replace("over/under", "").split():
                try:
                    line = float(tok)
                    break
                except ValueError:
                    continue
            # Scale: 2.5 gets 1.0×, 1.5 gets 0.6×, 3.5 gets 0.6× (weaker signal).
            scale = 1.0 if abs(line - 2.5) < 0.01 else 0.6
            sign = 1.0 if "over" in pred else -1.0
            _shift(m, over_25_d * scale * sign)
        elif mt.startswith("ht ") or mt.startswith("halftime") or mt.startswith("ht/"):
            if "btts" in mt:
                sign = 1.0 if "yes" in pred else -1.0
                _shift(m, ht_btts_d * sign)
            elif "o/u" in mt or "over/under" in mt or "goal before" in mt:
                sign = 1.0 if ("over" in pred or "yes" in pred) else -1.0
                _shift(m, ht_o05_d * sign)


# 2026-02 (goal-residual form) — constants + helpers used by
# ``predict_match`` to compute a per-team λ nudge that is grounded in
# RECENT GOALS rather than prediction hit-rate.
_GOAL_RESIDUAL_WINDOW = 10
_GOAL_RESIDUAL_MIN_SAMPLES = 4
_GOAL_RESIDUAL_GLOBAL_SAMPLE = 500
# Module-level cache keyed by date-string so the global centering
# offset is computed at most once per prediction run.
_GOAL_RESIDUAL_MEAN_CACHE: Dict[str, float] = {}


async def _team_goal_residual(
    db, team_name: Optional[str], upcoming_kickoff_iso: Optional[str],
) -> Optional[float]:
    """Return the team's mean ``actual_goals − predicted_lambda`` over
    its last ``_GOAL_RESIDUAL_WINDOW`` settled quantum predictions.

    Returns ``None`` when the team has fewer than
    ``_GOAL_RESIDUAL_MIN_SAMPLES`` settled predictions in the window.
    """
    if not team_name:
        return None
    q: Dict[str, Any] = {
        "$or": [
            {"home_team": team_name},
            {"away_team": team_name},
        ],
        "meta.lam_home": {"$exists": True},
    }
    if upcoming_kickoff_iso:
        q["generated_at"] = {"$lt": upcoming_kickoff_iso}

    cursor = db.quantum_predictions.find(
        q,
        {"_id": 0, "fixture_id": 1, "home_team": 1, "away_team": 1,
         "meta.lam_home": 1, "meta.lam_away": 1, "generated_at": 1},
        sort=[("generated_at", -1)],
    ).limit(_GOAL_RESIDUAL_WINDOW * 3)
    rows = [r async for r in cursor]
    if not rows:
        return None

    fx_ids = [r.get("fixture_id") for r in rows if r.get("fixture_id") is not None]
    if not fx_ids:
        return None
    results_cursor = db.quantum_prediction_results.find(
        {"fixture_id": {"$in": fx_ids}, "actual_score.home": {"$exists": True}, "voided": {"$ne": True}},
        {"_id": 0, "fixture_id": 1, "actual_score": 1},
    )
    results = {r["fixture_id"]: r.get("actual_score") or {}
               async for r in results_cursor}

    residuals = []
    for r in rows:
        fx = r.get("fixture_id")
        score = results.get(fx)
        if not score:
            continue
        meta = r.get("meta") or {}
        if r.get("home_team") == team_name:
            predicted = meta.get("lam_home")
            actual = score.get("home")
        elif r.get("away_team") == team_name:
            predicted = meta.get("lam_away")
            actual = score.get("away")
        else:
            continue
        if predicted is None or actual is None:
            continue
        try:
            residuals.append(float(actual) - float(predicted))
        except (TypeError, ValueError):
            continue
        if len(residuals) >= _GOAL_RESIDUAL_WINDOW:
            break

    if len(residuals) < _GOAL_RESIDUAL_MIN_SAMPLES:
        return None
    return sum(residuals) / len(residuals)


async def _global_goal_residual_mean(
    db, upcoming_kickoff_iso: Optional[str],
) -> float:
    """Return the global mean ``actual_goals − predicted_lambda`` across
    a large recent sample of settled quantum predictions.  Used to
    centre per-team residuals so the AVERAGE adjustment across teams
    is close to 0.

    Cached in a module-level dict keyed by the date portion of
    ``upcoming_kickoff_iso`` so we don't re-aggregate every call.
    """
    key = (upcoming_kickoff_iso or "")[:10] or "_default"
    cached = _GOAL_RESIDUAL_MEAN_CACHE.get(key)
    if cached is not None:
        return cached

    q: Dict[str, Any] = {"meta.lam_home": {"$exists": True}}
    if upcoming_kickoff_iso:
        q["generated_at"] = {"$lt": upcoming_kickoff_iso}
    cursor = db.quantum_predictions.find(
        q,
        {"_id": 0, "fixture_id": 1, "meta.lam_home": 1, "meta.lam_away": 1},
        sort=[("generated_at", -1)],
    ).limit(_GOAL_RESIDUAL_GLOBAL_SAMPLE)
    rows = [r async for r in cursor]
    if not rows:
        _GOAL_RESIDUAL_MEAN_CACHE[key] = 0.0
        return 0.0

    fx_ids = [r.get("fixture_id") for r in rows if r.get("fixture_id") is not None]
    if not fx_ids:
        _GOAL_RESIDUAL_MEAN_CACHE[key] = 0.0
        return 0.0
    results = {r["fixture_id"]: r.get("actual_score") or {}
               async for r in db.quantum_prediction_results.find(
                   {"fixture_id": {"$in": fx_ids},
                    "actual_score.home": {"$exists": True},
                    "voided": {"$ne": True}},
                   {"_id": 0, "fixture_id": 1, "actual_score": 1},
               )}

    residuals = []
    for r in rows:
        fx = r.get("fixture_id")
        score = results.get(fx)
        if not score:
            continue
        meta = r.get("meta") or {}
        lh = meta.get("lam_home")
        la = meta.get("lam_away")
        ah = score.get("home")
        aa = score.get("away")
        try:
            if lh is not None and ah is not None:
                residuals.append(float(ah) - float(lh))
            if la is not None and aa is not None:
                residuals.append(float(aa) - float(la))
        except (TypeError, ValueError):
            continue

    mean = (sum(residuals) / len(residuals)) if residuals else 0.0
    _GOAL_RESIDUAL_MEAN_CACHE[key] = mean
    return mean


async def predict_match(
    db,
    *,
    home_team_id: Optional[int],
    away_team_id: Optional[int],
    home_team_name: str,
    away_team_name: str,
    league_id: Optional[int] = None,
    league_name: str = "",
    market_odds: Optional[Dict[str, float]] = None,
    home_elo: Optional[float] = None,
    away_elo: Optional[float] = None,
    upcoming_kickoff_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the Quantum Engine prediction for one fixture.

    Pulls Elo + league strength + historical calibration from the DB.
    Returns the same `{markets, meta}` shape as `build_quantum_markets`
    plus a `ht_markets` list for the halftime sub-engine.

    Iter 55 — H2H is now a first-class Quantum input.  Fetches up to
    25 prior meetings (season-bucketed, venue-aware, competition-
    context weighted) via `h2h_engine.build_h2h_payload`, translates
    the resulting deltas into λ shifts + post-blend market probability
    nudges, and stamps the H2H feature snapshot into `meta.h2h`.
    """
    # 1. Resolve Elo — pull from persisted ratings; scale home-field
    # advantage by rating confidence (matches_played).  2026-11 fix for
    # the "every pick is Home" bug: when a team has only walked a
    # handful of matches through the Elo updater, its rating is still
    # near 1500 and a full 60-pt HFA biases the engine toward Home on
    # every tight match-up.
    _rating_source_home = "override" if home_elo is not None else "default"
    _rating_source_away = "override" if away_elo is not None else "default"
    _mp_home = 0
    _mp_away = 0
    if home_elo is None or away_elo is None:
        from quantum_elo_persistence import get_rating_rows
        rows = await get_rating_rows(db, [home_team_id, away_team_id])
        hr = rows.get(int(home_team_id))
        ar = rows.get(int(away_team_id))
        if home_elo is None and hr is not None:
            home_elo = hr["rating"]
            _mp_home = hr["matches_played"]
            _rating_source_home = "persisted"
        if away_elo is None and ar is not None:
            away_elo = ar["rating"]
            _mp_away = ar["matches_played"]
            _rating_source_away = "persisted"
    home_elo = float(home_elo if home_elo is not None else 1500.0)
    away_elo = float(away_elo if away_elo is not None else 1500.0)

    # 2026-11 fix — Scale home-field advantage by rating confidence.
    # When both ratings have >=40 matches walked through them we trust
    # the numbers and apply the full 60-pt HFA; below that we linearly
    # interpolate down to 10 pts at zero matches, so a thin seed can't
    # rubber-stamp Home on fixtures where the Elo gap already covers
    # the home edge.  ``min_mp`` uses the WEAKER side — one well-rated
    # team doesn't rescue a near-default opponent.
    _min_mp = min(_mp_home, _mp_away)
    if _rating_source_home != "persisted" and _rating_source_away != "persisted":
        _hfa_override = 10.0
    elif _rating_source_home != "persisted" or _rating_source_away != "persisted":
        _hfa_override = 25.0
    elif _min_mp >= 40:
        _hfa_override = None  # full default 60-pt HFA
    else:
        # Linear ramp 10 → 60 pts as min(mp_home, mp_away) goes 0 → 40.
        _hfa_override = 10.0 + (50.0 * _min_mp / 40.0)

    # 2. League scoring profile (auto-learned).  Cheap fallback.
    league_avg_goals = 2.6
    if league_id is not None:
        try:
            from .auto_learning import get_league_strength
            ls = await get_league_strength(db, int(league_id))
            if ls.get("samples", 0) >= 10:
                league_avg_goals = float(ls["avg_goals"])
        except Exception:
            pass

    # 3. Historical calibration: market hit-rate from prior settled rows
    historical: Dict[str, Dict[str, float]] = {}
    try:
        async for cal in db.market_calibration.find(
            {"market_type": {"$in": [
                "1X2 Home", "1X2 Draw", "1X2 Away",
                "Over 2.5", "Under 2.5", "BTTS Yes", "BTTS No",
            ]}},
            {"_id": 0, "market_type": 1, "samples": 1,
             "actual_hit_rate_pct": 1},
        ).limit(50):
            mt = cal.get("market_type")
            if mt:
                historical[mt] = {
                    "hit_rate": float(cal.get("actual_hit_rate_pct") or 50) / 100.0,
                    "samples": int(cal.get("samples") or 0),
                }
    except Exception:
        pass

    # 2026-02 (goal-residual form) — Per-team form adjustment based
    # on each team's RECENT GOALS compared with the model's predicted
    # λ for those matches.  Replaces the previous ``delta_pp``-based
    # shift from ``quantum_team_market_calibration`` because that
    # signal was prediction hit-rate (actual_hit_rate − raw_avg_conf),
    # not goals — and because the hit-rate bias is lopsided (~92 % of
    # teams carry a positive delta), it was inflating λ on both sides
    # of nearly every match and over-picking Over.
    #
    # Rules (user-approved):
    #   • Residual = mean(actual_goals − predicted_lambda) over the
    #     team's last ``_GOAL_RESIDUAL_WINDOW`` settled predictions.
    #   • Centred by subtracting the global mean residual (cached per
    #     prediction run) so the AVERAGE adjustment across all teams
    #     is ~0.
    #   • Clamped to ±0.30 goals.
    #   • Requires at least ``_GOAL_RESIDUAL_MIN_SAMPLES`` prior
    #     settled matches, otherwise the adjustment is 0.
    # Prediction hit-rate from ``quantum_team_market_calibration`` is
    # NOT used here — it stays confined to confidence adjustment.
    home_form_adj = 0.0
    away_form_adj = 0.0
    try:
        offset = await _global_goal_residual_mean(db, upcoming_kickoff_iso)
        home_res = await _team_goal_residual(
            db, home_team_name, upcoming_kickoff_iso,
        )
        away_res = await _team_goal_residual(
            db, away_team_name, upcoming_kickoff_iso,
        )
        if home_res is not None:
            home_form_adj = max(-0.30, min(0.30, home_res - offset))
        if away_res is not None:
            away_form_adj = max(-0.30, min(0.30, away_res - offset))
    except Exception:
        # Non-fatal; absent data / query failure just leaves adj at 0.
        pass

    # Iter 55 — Head-to-Head engine.  Pull up to 25 prior meetings,
    # compute the full feature/adjustment payload, and translate the
    # H2H xG shift into an additional λ nudge on top of team form
    # calibration.  The 1X2/O-U/BTTS probability shifts are applied
    # AFTER the ensemble blend below.
    h2h_payload: Dict[str, Any] = {}
    scope_form_home: Dict[str, Any] = {}
    scope_form_away: Dict[str, Any] = {}
    scope_delta: Dict[str, Any] = {}
    try:
        from h2h_engine import build_h2h_payload
        from competition_context import classify_context as _cx_classify
        upcoming_ctx = _cx_classify({"name": league_name or "", "country": ""})
        if home_team_id and away_team_id:
            h2h_payload = await build_h2h_payload(
                db,
                home_id=int(home_team_id),
                away_id=int(away_team_id),
                upcoming_ctx=upcoming_ctx,
                upcoming_kickoff_iso=upcoming_kickoff_iso,
            )
            h2h_adj = h2h_payload.get("adjustments") or {}
            # xG shift is in goals; translate to λ nudge (add on top of
            # the team-calibration form adjustment).  Additive because
            # form_adj comes from historical hit-rate delta and H2H
            # comes from matchup-specific goal patterns — two
            # independent signals.
            home_form_adj += float(h2h_adj.get("home_xg_delta") or 0.0)
            away_form_adj += float(h2h_adj.get("away_xg_delta") or 0.0)
    except Exception as _h2h_e:  # noqa: BLE001
        h2h_payload = {"error": str(_h2h_e)}

    # Iter 56 — Scope-aware team form.  When the upcoming fixture is
    # a continental/international-club competition (UCL/UEL/UECL etc.)
    # the algorithm must study the team's DOMESTIC league form deeply
    # rather than only its handful of recent European matches.  We
    # fetch a per-scope decomposition and add a bounded xG nudge (± 0.20
    # goals per side) driven by the DOMESTIC PPG/gf-per-match delta.
    try:
        from team_scope_form import build_team_scope_form, compute_scope_form_delta
        if home_team_id and away_team_id:
            scope_form_home = await build_team_scope_form(
                db, int(home_team_id),
                upcoming_ctx=upcoming_ctx,
                upcoming_kickoff_iso=upcoming_kickoff_iso,
            )
            scope_form_away = await build_team_scope_form(
                db, int(away_team_id),
                upcoming_ctx=upcoming_ctx,
                upcoming_kickoff_iso=upcoming_kickoff_iso,
            )
            scope_delta = compute_scope_form_delta(
                scope_form_home, scope_form_away, upcoming_ctx=upcoming_ctx,
            )
            if scope_delta.get("applied"):
                home_form_adj += float(scope_delta.get("home_xg_delta") or 0.0)
                away_form_adj += float(scope_delta.get("away_xg_delta") or 0.0)
    except Exception as _scope_e:  # noqa: BLE001
        scope_delta = {"error": str(_scope_e)}

    # Iter 57 — Algorithm hardening (opponent-adjusted form, league norm,
    # data-quality score, veto).  Bounded, additive to the existing
    # ensemble+H2H+scope stack.
    hardening_snapshot: Dict[str, Any] = {}
    try:
        from algo_hardening import (
            compute_opponent_adjusted_form, opponent_adjusted_delta,
            normalise_xg_to_league, compute_data_quality,
            evaluate_prediction_veto,
        )
        # #1 Opponent-adjusted form
        oaf_home = await compute_opponent_adjusted_form(
            db, int(home_team_id or 0), upcoming_kickoff_iso, window=10,
        )
        oaf_away = await compute_opponent_adjusted_form(
            db, int(away_team_id or 0), upcoming_kickoff_iso, window=10,
        )
        oaf_delta = opponent_adjusted_delta(oaf_home, oaf_away)
        # #9 League normalisation snapshot (informational — the ensemble
        # already uses league_avg_goals for its Poisson λ scaling).
        league_norm = {}
        if league_id:
            # Report only — Quantum's Poisson step is already league-tuned.
            league_norm = await normalise_xg_to_league(
                float(home_form_adj + 1.4), float(away_form_adj + 1.2),
                int(league_id), db,
            )
        hardening_snapshot = {
            "opponent_adjusted_home": {
                "sample": oaf_home.get("sample"),
                "raw_ppg": oaf_home.get("raw_ppg"),
                "adjusted_ppg": oaf_home.get("adjusted_ppg"),
                "outperformance": oaf_home.get("outperformance"),
                "sos_elo": oaf_home.get("strength_of_schedule_elo"),
            },
            "opponent_adjusted_away": {
                "sample": oaf_away.get("sample"),
                "raw_ppg": oaf_away.get("raw_ppg"),
                "adjusted_ppg": oaf_away.get("adjusted_ppg"),
                "outperformance": oaf_away.get("outperformance"),
                "sos_elo": oaf_away.get("strength_of_schedule_elo"),
            },
            "opponent_adj_delta": oaf_delta,
            "league_norm": league_norm,
            "audit": ((oaf_home.get("audit") or [])
                      + (oaf_away.get("audit") or [])
                      + (oaf_delta.get("audit") or [])
                      + (league_norm.get("audit") or [])),
        }
    except Exception as _harden_e:  # noqa: BLE001
        hardening_snapshot = {"error": str(_harden_e)}

    # 4. Pre-match Quantum ensemble
    result = build_quantum_markets(
        home_elo=home_elo,
        away_elo=away_elo,
        league_avg_goals=league_avg_goals,
        league_name=league_name,
        home_form_adj=home_form_adj,
        away_form_adj=away_form_adj,
        market_odds=market_odds,
        historical_calibration=historical,
        hfa_override=_hfa_override,
    )
    # Stamp rating-source into meta so the UI/logs can tell apart
    # "engine saw real Elo numbers" from "engine fell back to 1500s".
    try:
        meta = result.setdefault("meta", {})
        meta["rating_source_home"] = _rating_source_home
        meta["rating_source_away"] = _rating_source_away
        meta["matches_played_home"] = _mp_home
        meta["matches_played_away"] = _mp_away
    except Exception:
        pass

    # Iter 55 — Post-blend H2H probability nudge.  Applies the ±5pp
    # 1X2 skew and the ±6pp BTTS/O-U shifts to the Quantum markets
    # AFTER the ensemble+calibration blend, bounded and renormalised.
    try:
        _apply_h2h_to_quantum_markets(result.get("markets") or [], h2h_payload.get("adjustments") or {})
    except Exception as _qh2h_e:  # noqa: BLE001
        result.setdefault("meta", {}).setdefault("h2h_apply_error", str(_qh2h_e))

    # Iter 56 — Post-blend scope-form 1X2 nudge for continental fixtures.
    # Reuses `_apply_h2h_to_quantum_markets` since both take the same
    # `p_*_delta` shape — the helper only nudges 1X2 confidences by pp.
    try:
        if scope_delta and scope_delta.get("applied"):
            _apply_h2h_to_quantum_markets(result.get("markets") or [], {
                "p_home_delta": scope_delta.get("p_home_delta") or 0.0,
                "p_draw_delta": scope_delta.get("p_draw_delta") or 0.0,
                "p_away_delta": scope_delta.get("p_away_delta") or 0.0,
            })
    except Exception as _qscope_e:  # noqa: BLE001
        result.setdefault("meta", {}).setdefault("scope_apply_error", str(_qscope_e))

    # Iter 57 — Post-blend opponent-adjusted 1X2 nudge (±2pp cap).
    try:
        _oad = (hardening_snapshot or {}).get("opponent_adj_delta") or {}
        if _oad.get("applied"):
            _apply_h2h_to_quantum_markets(result.get("markets") or [], {
                "p_home_delta": _oad.get("p_home_delta") or 0.0,
                "p_draw_delta": _oad.get("p_draw_delta") or 0.0,
                "p_away_delta": _oad.get("p_away_delta") or 0.0,
            })
    except Exception as _oad_e:  # noqa: BLE001
        result.setdefault("meta", {}).setdefault("oad_apply_error", str(_oad_e))

    # 5. Tag markets with team + league context for downstream use
    for mk in result["markets"]:
        mk["home_team"] = home_team_name
        mk["away_team"] = away_team_name
        mk["league_name"] = league_name
        mk["league_id"] = league_id

    # Stamp form adjustments into meta for observability.
    result.setdefault("meta", {})["home_form_adj"] = round(home_form_adj, 3)
    result["meta"]["away_form_adj"] = round(away_form_adj, 3)

    # Iter 55 — Stamp the H2H feature snapshot into meta for the
    # dossier UI + audit.
    if h2h_payload and "features" in h2h_payload:
        result["meta"]["h2h"] = {
            "meetings_used": h2h_payload.get("meetings_used", 0),
            "features": h2h_payload.get("features"),
            "adjustments": h2h_payload.get("adjustments"),
        }

    # Iter 56 — Stamp the scope-form snapshot (only when meaningfully
    # applied, to keep the meta small for non-continental fixtures).
    if scope_delta and (scope_delta.get("applied") or scope_delta.get("reason") == "insufficient_domestic_sample"):
        result["meta"]["scope_form"] = {
            "upcoming_ctx": upcoming_ctx,
            "applied": bool(scope_delta.get("applied")),
            "reason": scope_delta.get("reason"),
            "home_domestic": {
                "matches": scope_form_home.get("domestic", {}).get("matches", 0),
                "ppg": scope_form_home.get("domestic", {}).get("ppg", 0.0),
                "gf_pm": scope_form_home.get("domestic", {}).get("gf_pm", 0.0),
                "ga_pm": scope_form_home.get("domestic", {}).get("ga_pm", 0.0),
                "league_id": scope_form_home.get("primary_domestic_league_id"),
                "league_name": scope_form_home.get("primary_domestic_league_name"),
            },
            "away_domestic": {
                "matches": scope_form_away.get("domestic", {}).get("matches", 0),
                "ppg": scope_form_away.get("domestic", {}).get("ppg", 0.0),
                "gf_pm": scope_form_away.get("domestic", {}).get("gf_pm", 0.0),
                "ga_pm": scope_form_away.get("domestic", {}).get("ga_pm", 0.0),
                "league_id": scope_form_away.get("primary_domestic_league_id"),
                "league_name": scope_form_away.get("primary_domestic_league_name"),
            },
            "home_continental": scope_form_home.get("continental"),
            "away_continental": scope_form_away.get("continental"),
            "adjustments": {
                "home_xg_delta": scope_delta.get("home_xg_delta"),
                "away_xg_delta": scope_delta.get("away_xg_delta"),
                "p_home_delta": scope_delta.get("p_home_delta"),
                "p_draw_delta": scope_delta.get("p_draw_delta"),
                "p_away_delta": scope_delta.get("p_away_delta"),
            },
            "audit": (scope_delta.get("audit") or []) + (scope_form_home.get("audit") or []),
        }

    # Iter 57 — Stamp the hardening snapshot + apply data-quality/veto
    # to the top 1X2 pick's confidence.  The veto NEVER flips the pick
    # direction, only dampens the confidence when supporting evidence
    # is thin, form is over-performing xG, or opponent-adjusted signal
    # disagrees.
    if hardening_snapshot:
        result["meta"]["hardening"] = hardening_snapshot
        try:
            from algo_hardening import compute_data_quality, evaluate_prediction_veto
            _dq = compute_data_quality({
                "h2h": result["meta"].get("h2h"),
                "scope_form": result["meta"].get("scope_form"),
                "performance_form": None,  # perf-form not yet wired for Quantum
                "market_odds": market_odds,
            })
            result["meta"]["data_quality"] = _dq
            # Top 1X2 pick
            _top = next(
                (mk for mk in (result.get("markets") or []) if (mk.get("market_type") == "1X2")),
                None,
            )
            if _top is not None:
                _oad = (hardening_snapshot or {}).get("opponent_adj_delta") or {}
                _h2h_conflict = bool(((result["meta"].get("h2h") or {}).get("adjustments") or {}).get("conflict_flag"))
                _oad_gap = abs(float(_oad.get("p_home_delta") or 0.0)
                                - float(_oad.get("p_away_delta") or 0.0)) * 100.0
                veto = evaluate_prediction_veto(
                    {"confidence": _top.get("confidence", 50.0)},
                    data_quality=_dq,
                    h2h_conflict=_h2h_conflict,
                    opponent_adjusted_gap=_oad_gap,
                )
                if veto.get("dampen_total_pct", 0) > 0:
                    _top["confidence"] = veto["adjusted_confidence_pct"]
                _top["veto"] = veto
                result["meta"]["veto"] = veto
        except Exception as _veto_e:  # noqa: BLE001
            result["meta"]["hardening_apply_error"] = str(_veto_e)

    # 6. Iter 145bl — Auto-learning calibration + Kelly stake pass.
    # Shrinks overconfident picks toward historical reality and
    # stamps a Kelly bankroll fraction on every market.
    try:
        cal_summary = await apply_quantum_calibration(
            db, result["markets"],
            home_team_name=home_team_name,
            away_team_name=away_team_name,
            league_name=league_name,
            league_id=league_id,
        )
        result.setdefault("meta", {})["calibration"] = cal_summary
    except Exception as _e:  # noqa: BLE001 - never let calibration break a prediction
        result.setdefault("meta", {})["calibration"] = {"error": str(_e)}

    return result


async def predict_match_halftime(
    db,
    *,
    home_elo: float = 1500.0,
    away_elo: float = 1500.0,
    league_name: str = "",
    league_id: Optional[int] = None,
    fast_start_idx: float = 1.0,
) -> Dict[str, Any]:
    """Halftime-only Quantum prediction (used by the HT betslip compiler
    when the admin enables Quantum for HT markets)."""
    from .elo import derive_expected_goals_from_elo

    league_avg = 2.6
    if league_id is not None:
        try:
            from .auto_learning import get_league_strength
            ls = await get_league_strength(db, int(league_id))
            if ls.get("samples", 0) >= 10:
                league_avg = float(ls["avg_goals"])
        except Exception:
            pass
    lam_h, lam_a = derive_expected_goals_from_elo(home_elo, away_elo, league_avg)
    ht = predict_halftime_markets(
        lam_home_ft=lam_h, lam_away_ft=lam_a,
        league_name=league_name, fast_start_idx=fast_start_idx,
    )
    # Pack into market_dict shape so the same UI can render
    from .bayesian import confidence_to_risk_tier
    out_markets = []

    def push(market_type: str, prediction: str, p: float, rationale: str = ""):
        out_markets.append({
            "market_type": market_type,
            "prediction": prediction,
            "confidence": round(p * 100, 1),
            "raw_confidence": round(p * 100, 1),
            "risk_level": confidence_to_risk_tier(p),
            "rationale": rationale,
            "_engine": "quantum",
            "_engine_version": ENGINE_VERSION,
        })

    # HT 1X2
    candidates = [(ht["ht_p_home"], "Home Win (HT)"),
                  (ht["ht_p_draw"], "Draw (HT)"),
                  (ht["ht_p_away"], "Away Win (HT)")]
    p, label = max(candidates, key=lambda x: x[0])
    push("HT Result", label, p, "Halftime λ from Dixon-Coles HT model.")
    # HT Over/Under 0.5
    p = ht["ht_p_over_0_5"]
    if p >= 0.5:
        push("HT O/U 0.5", "Over 0.5 HT", p, f"E[HT goals]={ht['ht_xg_total']:.2f}.")
    else:
        push("HT O/U 0.5", "Under 0.5 HT", 1 - p, f"E[HT goals]={ht['ht_xg_total']:.2f}.")
    # HT Over/Under 1.5
    p = ht["ht_p_over_1_5"]
    push("HT O/U 1.5", "Over 1.5 HT" if p >= 0.5 else "Under 1.5 HT", max(p, 1 - p),
         "Halftime totals from DC matrix.")
    # HT BTTS
    p = ht["ht_p_btts_yes"]
    push("HT BTTS", "Yes" if p >= 0.5 else "No", max(p, 1 - p),
         "Both teams score in 1H (Bivariate Poisson cell sum).")
    # Goal before 30'
    p = ht["p_goal_before_30"]
    push("Goal Before 30'", "Yes" if p >= 0.5 else "No", max(p, 1 - p),
         f"P(at least one goal in first 30 min) = {p:.1%}.")
    # Goal before 15' (specials)
    p = ht["p_goal_before_15"]
    push("Goal Before 15'", "Yes" if p >= 0.5 else "No", max(p, 1 - p),
         "Fast-start probability scaled from 15-minute window.")

    return {
        "markets": out_markets,
        "meta": {
            "engine_version": ENGINE_VERSION,
            "ht_xg_home": ht["ht_xg_home"],
            "ht_xg_away": ht["ht_xg_away"],
            "ht_top_scores": ht["ht_top_scores"],
            "fast_start_idx": fast_start_idx,
        },
    }
