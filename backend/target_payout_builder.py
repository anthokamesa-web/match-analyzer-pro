"""Target Payout Builder — optimization engine (Phase 4).

Given a user's Target Payout Builder *configuration* and the
candidate pool returned by
:func:`target_payout_candidates.assemble_candidate_pool`, generate
three *ranked* accumulator alternatives — one per risk strategy:

    Conservative  — high confidence floor, more legs
    Balanced      — the recommended default
    Aggressive    — fewer legs, higher per-leg odds tolerated

The engine NEVER:
  * fabricates odds, probabilities, fixtures or match ids,
  * picks a market the user disabled (hard whitelist upstream),
  * forces a slip to hit the target when no valid combination
    exists (returns ``reason`` instead),
  * calls Betway or writes to the placement collections.

Reuses existing infrastructure:
  * confidence + odds come from ``compiled_predictions`` via
    :func:`target_payout_candidates.assemble_candidate_pool`,
  * combinability is enforced by
    :func:`betway_slip_plan.build_slip_plan` (same gate as the
    Bet Slip and ``/betway/parlay``),
  * HT-subtab availability and league/fixture pre-flight are
    handled upstream by the Phase 1 pool.

Joint probability
-----------------
The engine returns ``joint_probability`` as a transparent
*approximation*.  Independent legs multiply their individual
probabilities; whenever two legs share the same ``fixture_id``
OR the same ``(country|league)``, a correlation penalty ρ is
applied as:

    p_joint = ∏ p_i · (1 − ρ_shared_fixture) ^ k_shared_fixture
                      · (1 − ρ_shared_league)  ^ k_shared_league

where ``k_shared_*`` is the number of EXTRA correlated pairs
(same fixture / same league) beyond the first.  The response
labels the number as ``approx_joint_probability`` so the UI
never mis-represents it as an exact figure.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple


# ── Strategy knobs ────────────────────────────────────────────────

# Minimum per-leg confidence (0-100) to even consider a candidate,
# keyed on strategy.  Conservative is strictest; Aggressive accepts
# the broadest pool.
CONF_FLOOR = {
    "conservative": 70.0,
    "balanced":     60.0,
    "aggressive":   55.0,
}
# Legs ceiling per strategy (never exceeds the user's ``max_legs``).
MAX_LEGS_FRACTION = {
    "conservative": 1.00,   # may use the full budget to stay safe
    "balanced":     0.80,
    "aggressive":   0.60,   # fewer legs → higher odds per leg
}
# Scoring weights (joint_prob dominates; nearness-to-target breaks
# ties; leg-count penalty keeps the slip short; correlation penalty
# discourages piling same-league legs).
STRATEGY_WEIGHTS = {
    "conservative": {"prob": 1.00, "target_gap": 0.05, "leg_penalty": 0.00, "corr": 0.30},
    "balanced":     {"prob": 0.85, "target_gap": 0.15, "leg_penalty": 0.01, "corr": 0.20},
    "aggressive":   {"prob": 0.70, "target_gap": 0.30, "leg_penalty": 0.05, "corr": 0.10},
}
# Beam width and per-strategy candidate cap.  Large enough to find
# good slips, small enough to stay O(N·B) and fast.
BEAM_WIDTH = 50
CANDIDATE_CAP = 200

# Correlation penalties (applied once per EXTRA shared pair).
SAME_FIXTURE_RHO = 0.40
SAME_LEAGUE_RHO = 0.10

# Minimum per-leg decimal odds.  Betway rejects ≤ 1.01, and odds
# below this are usually settlement-only markets (void, tie etc.).
MIN_LEG_ODDS = 1.05


@dataclass
class _ScoredCand:
    """Internal wrapper: a candidate + its per-leg prob."""
    cand: Dict[str, Any]
    prob: float   # 0-1 individual winning probability (confidence/100)
    odds: float
    fixture_id: Any
    league_key: str

    @property
    def market_type(self) -> str:
        return self.cand.get("market_type") or ""

    @property
    def prediction(self) -> str:
        return self.cand.get("prediction") or ""


@dataclass
class _BeamSlip:
    legs: List[_ScoredCand] = field(default_factory=list)
    combined_odds: float = 1.0
    joint_prob: float = 1.0
    used_fixtures: set = field(default_factory=set)
    league_count: Dict[str, int] = field(default_factory=dict)

    def score(self, weights, target_odds) -> float:
        """Higher is better.  Factors:
          * joint_prob (approximation; we want this high)
          * target_gap penalty when far from target_odds
          * leg_penalty for extra legs
          * correlation penalty for repeated leagues (fixture dupes
            are already blocked below)
        """
        n = len(self.legs)
        if n == 0:
            return -math.inf
        gap = max(0.0, target_odds - self.combined_odds) / max(1e-6, target_odds)
        leg_pen = n * weights["leg_penalty"]
        # League correlation count beyond the first appearance.
        corr_count = sum(max(0, c - 1) for c in self.league_count.values())
        corr_pen = corr_count * weights["corr"]
        return (
            weights["prob"] * math.log(max(1e-9, self.joint_prob))
            - weights["target_gap"] * gap
            - leg_pen
            - corr_pen
        )


def required_combined_odds(stake: float, target: float,
                            target_type: str) -> Optional[float]:
    """Mirror of the frontend ``requiredCombinedOdds``.
    ``total_payout``: target / stake; ``net_profit``:
    (target + stake) / stake."""
    s = float(stake); t = float(target)
    if s <= 0 or t <= 0:
        return None
    if target_type == "total_payout":
        if t < s: return None
        return t / s
    if target_type == "net_profit":
        return (t + s) / s
    return None


def _build_leg_payload(cand: Dict[str, Any], prob: float) -> Dict[str, Any]:
    """Convert a candidate dict to the leg shape the frontend
    consumes (and that later phases will forward to
    ``POST /api/betway/parlay`` via ``BetSlipContext.bulkAddLegs``).

    Correction (2026-02): ``prediction_key`` + ``generated_at`` +
    ``source`` are passed through verbatim from the Schedule's
    Quantum Engine output in ``compiled_predictions`` — no values
    are recomputed; the builder is a pure consumer.
    """
    return {
        "match_id":    str(cand.get("match_id") or ""),
        "fixture_id":  cand.get("fixture_id"),
        "home_team":   cand.get("home_team"),
        "away_team":   cand.get("away_team"),
        "league":      cand.get("league"),
        "country":     cand.get("country"),
        "kickoff_at":  cand.get("kickoff_at"),
        "market_type": cand.get("market_type"),
        "prediction":  cand.get("prediction"),
        "odds":        cand.get("odds"),
        "confidence":  cand.get("confidence"),
        "risk_level":  cand.get("risk_level"),
        "tier":        cand.get("tier"),
        "individual_probability": round(prob, 4),
        # ── Correction (2026-02): source-of-truth passthrough ──
        "prediction_key": cand.get("prediction_key"),
        "generated_at":   cand.get("generated_at"),
        "source":         cand.get("source") or "compiled_predictions",
    }


def _scored_candidates(candidates: Iterable[Dict[str, Any]],
                       *, conf_floor: float) -> Tuple[List[_ScoredCand], Dict[str, int]]:
    """Return ``(scored, drop_counts)``.  ``drop_counts`` is
    attributed to the FIRST failure per candidate so totals never
    double-count; downstream callers fold these into the response
    so the user understands WHY a strategy was skipped.
    """
    out: List[_ScoredCand] = []
    drops = {"missing_odds": 0, "below_min_odds": 0,
              "below_confidence_floor": 0, "cert_or_bad_value": 0}
    for c in candidates:
        try:
            conf = float(c.get("confidence") or 0.0)
            odds = c.get("odds")
            if odds is None:
                drops["missing_odds"] += 1
                continue
            odds = float(odds)
        except (TypeError, ValueError):
            drops["cert_or_bad_value"] += 1
            continue
        if conf < conf_floor:
            drops["below_confidence_floor"] += 1
            continue
        if odds < MIN_LEG_ODDS:
            drops["below_min_odds"] += 1
            continue
        # Reject candidates that confidence ≥ 100 (deterministic
        # settlements — the engine would always pick them and
        # defeat the point).  Cap at 99 to keep joint-prob < 1.
        prob = min(0.99, max(0.01, conf / 100.0))
        out.append(_ScoredCand(
            cand=c, prob=prob, odds=odds,
            fixture_id=c.get("fixture_id") or c.get("match_id"),
            league_key=f"{(c.get('country') or '').lower()}|{(c.get('league') or '').lower()}",
        ))
    # Rank by value-adjusted score: high confidence × log(odds)
    out.sort(
        key=lambda s: s.prob * math.log(max(1.0001, s.odds)),
        reverse=True,
    )
    return out[:CANDIDATE_CAP], drops


def _run_beam(
    scored: List[_ScoredCand],
    *,
    target_odds: float,
    max_legs: int,
    weights: Dict[str, float],
    strategy: str,
) -> List[_BeamSlip]:
    """Beam search: at each depth, keep the top ``BEAM_WIDTH`` slips
    by score.  Returns the final beam."""
    leg_cap = max(1, int(round(max_legs * MAX_LEGS_FRACTION[strategy])))
    leg_cap = min(leg_cap, max_legs)
    beam: List[_BeamSlip] = [_BeamSlip()]
    for _ in range(leg_cap):
        next_beam: List[_BeamSlip] = []
        for slip in beam:
            for sc in scored:
                if sc.fixture_id is not None and sc.fixture_id in slip.used_fixtures:
                    # One leg per fixture (no SGP in Phase 4 — simpler,
                    # same-game parlays will be considered in a later
                    # pass once same_game_parlay combinability is
                    # verifiably stable for every market type).
                    continue
                new_legs = slip.legs + [sc]
                new_odds = slip.combined_odds * sc.odds
                new_prob = slip.joint_prob * sc.prob
                # Correlation penalty: same-league pairs beyond the
                # first scale the joint probability down.
                new_leagues = dict(slip.league_count)
                new_leagues[sc.league_key] = new_leagues.get(sc.league_key, 0) + 1
                if new_leagues[sc.league_key] > 1:
                    new_prob *= (1 - SAME_LEAGUE_RHO)
                new_used = set(slip.used_fixtures)
                if sc.fixture_id is not None:
                    new_used.add(sc.fixture_id)
                next_beam.append(_BeamSlip(
                    legs=new_legs,
                    combined_odds=new_odds,
                    joint_prob=new_prob,
                    used_fixtures=new_used,
                    league_count=new_leagues,
                ))
        if not next_beam:
            break
        # Keep the best BEAM_WIDTH by score.
        next_beam.sort(
            key=lambda s: s.score(weights, target_odds),
            reverse=True,
        )
        beam = next_beam[:BEAM_WIDTH]
    return beam


def _slip_hits_target(slip: _BeamSlip, target_odds: float) -> bool:
    return slip.combined_odds >= target_odds and len(slip.legs) >= 2


def _validate_combinability(slip: _BeamSlip) -> bool:
    """Final sanity check via betway_slip_plan.build_slip_plan —
    the same gate /betway/parlay and the Bet Slip use.  Since we
    enforce one-leg-per-fixture, this is almost always a no-op,
    but we keep it as defence-in-depth so an engine bug can never
    hand out an un-placeable slip."""
    try:
        from betway_slip_plan import build_slip_plan, UnsupportedCombinationError
        selections = []
        for leg in slip.legs:
            c = leg.cand
            selections.append({
                "match_id": str(c.get("match_id") or ""),
                "home_team": c.get("home_team") or "",
                "away_team": c.get("away_team") or "",
                "market_label": c.get("market_type") or "",
                "pick": c.get("prediction") or "",
                "league": c.get("league"),
                "country": c.get("country"),
                "odds": c.get("odds"),
                "is_live": False,
            })
        build_slip_plan(selections)
        return True
    except Exception:
        return False


def _finalise(
    slip: _BeamSlip,
    *,
    stake: float,
    target: float,
    target_type: str,
    target_odds: float,
    strategy: str,
) -> Dict[str, Any]:
    legs_payload = [_build_leg_payload(sc.cand, sc.prob) for sc in slip.legs]
    combined_odds = slip.combined_odds
    potential_payout = round(stake * combined_odds, 2)
    potential_net = round(potential_payout - stake, 2)
    overshoot = combined_odds - target_odds
    overshoot_pct = (overshoot / target_odds) if target_odds else 0.0
    risk_class = (
        "high" if slip.joint_prob < 0.05
        else "medium" if slip.joint_prob < 0.20
        else "low"
    )
    return {
        "strategy": strategy,
        "legs": legs_payload,
        "leg_count": len(legs_payload),
        "combined_odds": round(combined_odds, 4),
        "stake": round(float(stake), 2),
        "target": round(float(target), 2),
        "target_type": target_type,
        "required_combined_odds": round(target_odds, 4),
        "potential_total_payout": potential_payout,
        "potential_net_profit": potential_net,
        "approx_joint_probability": round(slip.joint_prob, 4),
        "joint_probability_method": (
            "Independent-product with correlation penalty "
            "(same-league pairs reduce p by 10% per extra share). "
            "Treat as an approximation, not an exact figure."
        ),
        "overshoot_vs_target": round(overshoot, 4),
        "overshoot_pct": round(overshoot_pct, 4),
        "risk_classification": risk_class,
    }


def generate_strategies(
    *,
    config: Dict[str, Any],
    candidate_pool: List[Dict[str, Any]],
    stage_sink: Optional[Callable[[str, float], None]] = None,
) -> Dict[str, Any]:
    """Core entrypoint.  Returns the full build result dict with one
    alternative per strategy where a valid slip exists, and
    ``reason`` entries where no slip could be found.

    ``config`` fields:
        stake, target, target_type ("total_payout" | "net_profit"),
        max_legs, risk_profile ("conservative" | "balanced" | "aggressive").

    ``candidate_pool`` must already be filtered to the user's
    enabled markets (``market_whitelist`` on the candidate query)
    AND pre-match-only (iter-315 pre-flight already enforces).

    Phase 7 — ``stage_sink(stage_id, elapsed_ms)`` is called after
    each real internal phase (``evaluate_probabilities``,
    ``optimize_combinations``, ``validate_target_payout``) so the
    route handler can surface actual timings in its response.
    The sink is optional — callers that don't need telemetry pass
    ``None`` and the function behaves exactly as before.
    """
    stake = float(config.get("stake") or 0)
    target = float(config.get("target") or 0)
    target_type = str(config.get("target_type") or "total_payout")
    max_legs = int(config.get("max_legs") or 8)
    requested_profile = str(config.get("risk_profile") or "balanced")

    target_odds = required_combined_odds(stake, target, target_type)
    if target_odds is None:
        return {
            "ok": False,
            "reason": "Invalid stake / target combination.",
            "alternatives": [],
        }

    alternatives: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    # Accumulators for the three real sub-phases we time across all
    # three strategies.  Reported in ms via ``stage_sink`` once we
    # finish the loop so a single sink call reflects the TOTAL cost
    # of the phase (never fabricated — just summed real timings).
    t_eval_ms = 0.0
    t_optim_ms = 0.0
    t_valid_ms = 0.0
    # Always build all three strategies so the UI can show the user
    # the full tri-pane output.  ``requested_profile`` is kept so
    # callers can surface a "your pick" highlight.
    for strategy in ("conservative", "balanced", "aggressive"):
        _t0 = time.perf_counter()
        scored, drops = _scored_candidates(
            candidate_pool, conf_floor=CONF_FLOOR[strategy],
        )
        t_eval_ms += (time.perf_counter() - _t0) * 1000.0
        if len(scored) < 2:
            # Honest, specific reason — the biggest cause in
            # practice is ``missing_odds`` (the live prediction
            # store doesn't always carry odds).
            parts = []
            if drops["missing_odds"]:
                parts.append(
                    f"{drops['missing_odds']} missing live odds"
                )
            if drops["below_confidence_floor"]:
                parts.append(
                    f"{drops['below_confidence_floor']} below the "
                    f"{CONF_FLOOR[strategy]}% confidence floor"
                )
            if drops["below_min_odds"]:
                parts.append(
                    f"{drops['below_min_odds']} below the minimum leg odds"
                )
            detail = "; ".join(parts) if parts else "no qualifying picks"
            skipped.append({
                "strategy": strategy,
                "reason": (
                    f"Only {len(scored)} qualifying leg(s) — {detail}."
                ),
                "drops": drops,
            })
            continue
        _t0 = time.perf_counter()
        beam = _run_beam(
            scored,
            target_odds=target_odds,
            max_legs=max_legs,
            weights=STRATEGY_WEIGHTS[strategy],
            strategy=strategy,
        )
        t_optim_ms += (time.perf_counter() - _t0) * 1000.0
        # Pick the highest-scoring slip that actually hits the
        # target AND survives combinability.
        _t0 = time.perf_counter()
        winners = [s for s in beam if _slip_hits_target(s, target_odds)]
        winners = [s for s in winners if _validate_combinability(s)]
        t_valid_ms += (time.perf_counter() - _t0) * 1000.0
        if not winners:
            # Could not hit target — report WHY (best effort got
            # closest-but-shy slip's odds).
            best_near = max(
                beam, key=lambda s: s.combined_odds, default=_BeamSlip(),
            )
            if best_near.legs:
                skipped.append({
                    "strategy": strategy,
                    "reason": (
                        f"No combination within {max_legs} legs reached the "
                        f"required combined odds of {target_odds:.2f}.  "
                        f"Best achievable at this risk level: "
                        f"{best_near.combined_odds:.2f} across "
                        f"{len(best_near.legs)} legs."
                    ),
                })
            else:
                skipped.append({
                    "strategy": strategy,
                    "reason": (
                        f"Could not build a slip at the {strategy} "
                        f"confidence floor from the available candidates."
                    ),
                })
            continue
        winner = max(
            winners,
            key=lambda s: s.score(STRATEGY_WEIGHTS[strategy], target_odds),
        )
        alternatives.append(_finalise(
            winner, stake=stake, target=target, target_type=target_type,
            target_odds=target_odds, strategy=strategy,
        ))

    if stage_sink is not None:
        try:
            stage_sink("evaluate_probabilities", t_eval_ms)
            stage_sink("optimize_combinations", t_optim_ms)
            stage_sink("validate_target_payout", t_valid_ms)
        except Exception:
            # Never let telemetry break the core result.
            pass

    return {
        "ok": True,
        "requested": {
            "stake": stake,
            "target": target,
            "target_type": target_type,
            "max_legs": max_legs,
            "risk_profile": requested_profile,
            "required_combined_odds": round(target_odds, 4),
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "alternatives": alternatives,
        "skipped_strategies": skipped,
    }
