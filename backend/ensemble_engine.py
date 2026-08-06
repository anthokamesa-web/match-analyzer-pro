"""
Iter 249 · Phase A/B — Ensemble prediction engine.

Combines four sub-models into one probability per market, with
per-league adaptive weights (LeagueWeights) and Elo ratings sourced
from the Mongo-persisted TeamRatingStore.

Sub-models
----------
    rule     — the existing Classic rule-based scorer (form, momentum, H2H)
    poisson  — closed-form Poisson from home_xg / away_xg
    elo      — Elo-implied 1X2 (drawn from `expected_score` + a draw prior)
    market   — vig-normalised bookmaker implied probabilities

Output contract
---------------
    {
      "market":         "1X2" | "BTTS" | ...,
      "prediction":     "Home Win" | "Yes" | ...,
      "probability":    0..1 (ensemble probability of the CHOSEN outcome),
      "confidence":     0..100 (calibrated),
      "sub_probs":      { "rule": .., "poisson": .., "elo": .., "market": .. },
      "weights":        { same keys → normalized weights used },
      "edge":           model_prob - market_prob  (nullable if market missing),
      "top_factors":    [ { name, impact, direction }, ... ] top 3
      "uncertainty":    0..1 (std-dev across sub-models — high = disagree)
      "publishable":    bool (edge >= 3pp threshold OR market missing)
    }

Feature flag
------------
The engine is *additive* — it appends its result to
`predictions.ensemble` and never overwrites the existing markets.  A
Mongo-backed toggle (`system_config.ensemble.engine.enabled`) gates
whether the payload is emitted at all.
"""
from __future__ import annotations

import logging
import math
import statistics
from typing import Dict, List, Optional, Tuple

from dynamic_ratings import expected_score, ELO_BASE
from league_weights import LeagueWeights, DEFAULT_WEIGHTS
from prediction_math import over_under_probs, btts_probs

logger = logging.getLogger("ensemble_engine")

# Publishing threshold — |ensemble_prob - market_prob| must exceed this
# to keep a prediction.  Iter 249 default 0.03 (3pp) per user config.
EDGE_MIN_PP = 0.03


def _draw_prior_from_elo(elo_diff: float) -> float:
    """
    Empirically-calibrated draw prior as a function of |Elo diff|.
    Balanced teams → ~0.28.  200-point mismatch → ~0.16.  500+ → ~0.09.
    """
    x = abs(elo_diff)
    return max(0.09, 0.28 - x * 0.00035)


def _elo_1x2(elo_home: float, elo_away: float) -> Tuple[float, float, float]:
    """
    Convert an Elo pair to a full (home, draw, away) triple using an
    empirically-tuned draw prior.
    """
    e_h = expected_score(elo_home, elo_away)  # already includes home adv
    p_d = _draw_prior_from_elo(elo_home - elo_away)
    # Distribute the non-draw mass between home/away in proportion to e_h
    non_draw = 1.0 - p_d
    p_h = non_draw * e_h
    p_a = non_draw * (1.0 - e_h)
    return p_h, p_d, p_a


def _market_1x2(odds: Optional[Dict]) -> Optional[Tuple[float, float, float]]:
    if not odds or odds.get("source") != "api-sports":
        return None
    o = odds.get("1X2_odds") or {}
    oh, od, oa = o.get("home_win"), o.get("draw"), o.get("away_win")
    if not (oh and od and oa):
        return None
    imp_h, imp_d, imp_a = 1 / oh, 1 / od, 1 / oa
    s = imp_h + imp_d + imp_a
    return imp_h / s, imp_d / s, imp_a / s


def _market_binary(odds: Optional[Dict], key_yes: str, key_no: str) -> Optional[Tuple[float, float]]:
    if not odds:
        return None
    block = odds.get(key_yes.split(".")[0]) if "." in key_yes else odds
    try:
        oy = block.get(key_yes.split(".")[-1]) if block else None
        on = block.get(key_no.split(".")[-1]) if block else None
    except AttributeError:
        return None
    if not (oy and on):
        return None
    imp_y, imp_n = 1 / oy, 1 / on
    s = imp_y + imp_n
    return imp_y / s, imp_n / s


def _weighted_mean(subs: Dict[str, float], weights: Dict[str, float]) -> float:
    """
    Weighted average of sub-model probabilities, ignoring sub-models
    with a None value.  Renormalises the weights over the present keys.
    """
    active = {k: v for k, v in subs.items() if v is not None}
    if not active:
        return 0.0
    w_used = {k: weights.get(k, 0.0) for k in active}
    s = sum(w_used.values())
    if s <= 0:
        # equal weight fallback
        return sum(active.values()) / len(active)
    return sum(active[k] * w_used[k] for k in active) / s


def _uncertainty(subs: Dict[str, float]) -> float:
    """Population stdev across sub-model probabilities (∈ [0, ~0.5])."""
    vals = [v for v in subs.values() if v is not None]
    if len(vals) < 2:
        return 0.0
    try:
        return round(statistics.pstdev(vals), 4)
    except statistics.StatisticsError:
        return 0.0


def _top_factors_1x2(
    subs: Dict[str, float],
    weights: Dict[str, float],
    ensemble: float,
    label: str,
) -> List[Dict]:
    """
    Return the top 3 sub-models by |contribution to ensemble|.
    Contribution = weight_i * sub_prob_i (relative to the ensemble prob).
    """
    contribs: List[Tuple[str, float]] = []
    for k, p in subs.items():
        if p is None:
            continue
        w = weights.get(k, 0.0)
        contribs.append((k, w * p))
    contribs.sort(key=lambda x: x[1], reverse=True)
    factors = []
    for name, mass in contribs[:3]:
        p = subs.get(name)
        direction = "supports" if p is not None and p >= ensemble else "counters"
        factors.append({
            "name": name,
            "sub_prob": round(p, 3) if p is not None else None,
            "weight": round(weights.get(name, 0.0), 3),
            "contribution": round(mass, 3),
            "direction": direction,
            "label": label,
        })
    return factors


class EnsembleEngine:
    """
    Orchestrator — one instance shared across the process.  All methods
    are async because we hit Mongo for weights + Elo.
    """

    def __init__(self, db, rating_store, weight_store: Optional[LeagueWeights] = None):
        self.db = db
        self.ratings = rating_store
        self.weights = weight_store or LeagueWeights(db)

    # ─── Iter 254 — Calibration edge boost from market_calibration ──
    # Uses the historical delta between raw model confidence and observed
    # hit-rate (surfaced by GOLD Layer 14). If a league/market/confidence
    # bucket has >= MIN_CALIBRATION_SAMPLES observations of delta_pp, we
    # apply a shift toward observed reality. Guardrails cap the shift so
    # a noisy 3-sample bucket cannot dominate.
    MIN_CALIBRATION_SAMPLES = 10
    MAX_SHIFT_PP = 15.0  # never shift confidence by more than 15pp
    # Map ensemble market codes to the strings stored in market_calibration
    _CALIB_MARKET_MAP = {
        "1X2": "1X2 Match Result",
        "BTTS": "Both Teams to Score (BTTS) - Yes",
        "OU_2_5": "Over/Under 2.5",
    }

    async def _get_calibration_shift(
        self,
        league_id: Optional[int],
        market: str,
        confidence_pct: float,
    ) -> Optional[Dict]:
        """Return {shift_pp, samples, actual_hit_rate, bucket} or None."""
        if not league_id or confidence_pct is None:
            return None
        # Translate league_id → league_name (calibration is keyed by name)
        try:
            m = await self.db["matches"].find_one({"league.id": int(league_id)},
                                                   {"league.name": 1})
            league_name = (m.get("league") or {}).get("name") if m else None
        except Exception:
            league_name = None
        if not league_name:
            return None
        market_type = self._CALIB_MARKET_MAP.get(market)
        if not market_type:
            return None
        # Find the bucket containing this confidence
        try:
            row = await self.db["market_calibration"].find_one({
                "league_name": league_name,
                "market_type": market_type,
                "bucket_low": {"$lte": confidence_pct},
                "bucket_high": {"$gte": confidence_pct},
                "samples": {"$gte": self.MIN_CALIBRATION_SAMPLES},
            })
        except Exception as e:
            logger.warning("[calibration] query fail: %s", e)
            return None
        if not row:
            return None
        delta_pp = float(row.get("delta_pp") or 0.0)
        shift = max(-self.MAX_SHIFT_PP, min(self.MAX_SHIFT_PP, delta_pp))
        return {
            "shift_pp": round(shift, 2),
            "samples": int(row.get("samples") or 0),
            "actual_hit_rate": round(float(row.get("actual_hit_rate") or 0), 1),
            "bucket": f"{row.get('bucket_low')}-{row.get('bucket_high')}",
        }

    def _apply_calibration(self, base_conf: float, shift_pp: float) -> float:
        """Shift confidence, clamped 0..100."""
        return max(0.0, min(100.0, base_conf + shift_pp))

    async def predict(
        self,
        *,
        league_id: Optional[int],
        home_team_id: int,
        away_team_id: int,
        home_xg: Optional[float],
        away_xg: Optional[float],
        rule_probs_1x2: Optional[Tuple[float, float, float]] = None,
        odds: Optional[Dict] = None,
    ) -> Dict:
        """
        Run all four sub-models across supported markets and return the
        combined ensemble payload.  Any argument can be None — missing
        sub-models are silently dropped from the average.
        """
        # ─── Elo ────────────────────────────────────────────────
        elo_home, elo_away = await self.ratings.get_pair(home_team_id, away_team_id)
        elo_h, elo_d, elo_a = _elo_1x2(elo_home, elo_away)

        # ─── Market ─────────────────────────────────────────────
        market_1x2 = _market_1x2(odds)

        # ─── Poisson (xG-driven) ────────────────────────────────
        poisson_1x2: Optional[Tuple[float, float, float]] = None
        p_btts_yes: Optional[float] = None
        p_over_25: Optional[float] = None
        if home_xg and away_xg and home_xg > 0 and away_xg > 0:
            # 1X2 from a Poisson grid (top-level counts):
            #   home_wins = sum(P[i>j]),  draws = sum(P[i=j]),  away_wins = sum(P[j>i])
            grid_h, grid_d, grid_a = 0.0, 0.0, 0.0
            hx = max(0.25, min(4.5, home_xg))
            ax = max(0.25, min(4.5, away_xg))
            for i in range(8):
                pi = math.exp(-hx) * (hx ** i) / math.factorial(i)
                for j in range(8):
                    pj = math.exp(-ax) * (ax ** j) / math.factorial(j)
                    p = pi * pj
                    if i > j:
                        grid_h += p
                    elif j > i:
                        grid_a += p
                    else:
                        grid_d += p
            tot = grid_h + grid_d + grid_a
            if tot > 0:
                poisson_1x2 = (grid_h / tot, grid_d / tot, grid_a / tot)
            p_btts_yes, _ = btts_probs(home_xg, away_xg)
            p_over_25, _ = over_under_probs(home_xg, away_xg, 2.5)

        # ─── Build market payloads ──────────────────────────────
        results = {}

        # ─── 1X2 ────────────────────────────────────────────────
        w_1x2 = await self.weights.get(league_id, "1X2")
        subs_h = {
            "rule": rule_probs_1x2[0] if rule_probs_1x2 else None,
            "poisson": poisson_1x2[0] if poisson_1x2 else None,
            "elo": elo_h,
            "market": market_1x2[0] if market_1x2 else None,
        }
        subs_d = {
            "rule": rule_probs_1x2[1] if rule_probs_1x2 else None,
            "poisson": poisson_1x2[1] if poisson_1x2 else None,
            "elo": elo_d,
            "market": market_1x2[1] if market_1x2 else None,
        }
        subs_a = {
            "rule": rule_probs_1x2[2] if rule_probs_1x2 else None,
            "poisson": poisson_1x2[2] if poisson_1x2 else None,
            "elo": elo_a,
            "market": market_1x2[2] if market_1x2 else None,
        }
        ens_h = _weighted_mean(subs_h, w_1x2)
        ens_d = _weighted_mean(subs_d, w_1x2)
        ens_a = _weighted_mean(subs_a, w_1x2)
        total = ens_h + ens_d + ens_a or 1
        ens_h, ens_d, ens_a = ens_h / total, ens_d / total, ens_a / total

        # Choose pick
        top_label, top_p, top_subs = max(
            [("Home Win", ens_h, subs_h),
             ("Draw", ens_d, subs_d),
             ("Away Win", ens_a, subs_a)],
            key=lambda x: x[1],
        )
        market_prob_for_top = None
        if market_1x2:
            market_prob_for_top = (
                market_1x2[0] if top_label == "Home Win" else
                (market_1x2[1] if top_label == "Draw" else market_1x2[2])
            )
        edge = (top_p - market_prob_for_top) if market_prob_for_top is not None else None
        publishable = (edge is None) or (abs(edge) >= EDGE_MIN_PP)
        base_conf = round(top_p * 100, 1)
        cal = await self._get_calibration_shift(league_id, "1X2", base_conf)
        calibrated_conf = self._apply_calibration(base_conf, cal["shift_pp"]) if cal else base_conf
        results["1X2"] = {
            "market": "1X2",
            "prediction": top_label,
            "probability": round(top_p, 4),
            "confidence": base_conf,
            "calibrated_confidence": round(calibrated_conf, 1),
            "calibration": cal,
            "sub_probs": {k: (round(v, 4) if v is not None else None) for k, v in top_subs.items()},
            "weights": {k: round(v, 3) for k, v in w_1x2.items()},
            "all_outcomes": {
                "home": round(ens_h, 4),
                "draw": round(ens_d, 4),
                "away": round(ens_a, 4),
            },
            "edge": round(edge, 4) if edge is not None else None,
            "top_factors": _top_factors_1x2(top_subs, w_1x2, top_p, top_label),
            "uncertainty": _uncertainty(top_subs),
            "publishable": publishable,
        }

        # ─── BTTS ───────────────────────────────────────────────
        if p_btts_yes is not None:
            w_btts = await self.weights.get(league_id, "BTTS")
            btts_market = _market_binary(odds, "btts.yes", "btts.no") if odds else None
            subs_btts = {
                "rule": None,   # rule-based BTTS is now the Poisson (deprecated boolean gone in iter 248)
                "poisson": p_btts_yes,
                "elo": None,
                "market": btts_market[0] if btts_market else None,
            }
            p_yes = _weighted_mean(subs_btts, w_btts)
            pick = "Yes - Both Teams to Score" if p_yes >= 0.5 else "No - At Least One Team Fails to Score"
            p_top = p_yes if p_yes >= 0.5 else (1.0 - p_yes)
            edge_btts = (p_top - (btts_market[0] if pick.startswith("Yes") else btts_market[1])) if btts_market else None
            base_conf_btts = round(p_top * 100, 1)
            cal_btts = await self._get_calibration_shift(league_id, "BTTS", base_conf_btts)
            calibrated_btts = self._apply_calibration(base_conf_btts, cal_btts["shift_pp"]) if cal_btts else base_conf_btts
            results["BTTS"] = {
                "market": "BTTS",
                "prediction": pick,
                "probability": round(p_top, 4),
                "confidence": base_conf_btts,
                "calibrated_confidence": round(calibrated_btts, 1),
                "calibration": cal_btts,
                "sub_probs": {k: (round(v, 4) if v is not None else None) for k, v in subs_btts.items()},
                "weights": {k: round(v, 3) for k, v in w_btts.items()},
                "edge": round(edge_btts, 4) if edge_btts is not None else None,
                "top_factors": _top_factors_1x2(subs_btts, w_btts, p_top, pick),
                "uncertainty": _uncertainty(subs_btts),
                "publishable": (edge_btts is None) or (abs(edge_btts) >= EDGE_MIN_PP),
            }

        # ─── O/U 2.5 ────────────────────────────────────────────
        if p_over_25 is not None:
            w_ou = await self.weights.get(league_id, "OU_2_5")
            ou_market = _market_binary(odds, "over_under.over_2_5", "over_under.under_2_5") if odds else None
            subs_ou = {
                "rule": None,
                "poisson": p_over_25,
                "elo": None,
                "market": ou_market[0] if ou_market else None,
            }
            p_ovr = _weighted_mean(subs_ou, w_ou)
            pick = "Over 2.5 Goals" if p_ovr >= 0.5 else "Under 2.5 Goals"
            p_top = p_ovr if p_ovr >= 0.5 else (1.0 - p_ovr)
            edge_ou = (p_top - (ou_market[0] if pick.startswith("Over") else ou_market[1])) if ou_market else None
            base_conf_ou = round(p_top * 100, 1)
            cal_ou = await self._get_calibration_shift(league_id, "OU_2_5", base_conf_ou)
            calibrated_ou = self._apply_calibration(base_conf_ou, cal_ou["shift_pp"]) if cal_ou else base_conf_ou
            results["OU_2_5"] = {
                "market": "OU_2_5",
                "prediction": pick,
                "probability": round(p_top, 4),
                "confidence": base_conf_ou,
                "calibrated_confidence": round(calibrated_ou, 1),
                "calibration": cal_ou,
                "sub_probs": {k: (round(v, 4) if v is not None else None) for k, v in subs_ou.items()},
                "weights": {k: round(v, 3) for k, v in w_ou.items()},
                "edge": round(edge_ou, 4) if edge_ou is not None else None,
                "top_factors": _top_factors_1x2(subs_ou, w_ou, p_top, pick),
                "uncertainty": _uncertainty(subs_ou),
                "publishable": (edge_ou is None) or (abs(edge_ou) >= EDGE_MIN_PP),
            }

        # ─── Meta ───────────────────────────────────────────────
        results["_meta"] = {
            "elo": {
                "home": round(elo_home, 1),
                "away": round(elo_away, 1),
                "diff": round(elo_home - elo_away, 1),
            },
            "edge_threshold_pp": EDGE_MIN_PP,
            "engine": "adaptive_ensemble_v1_calibrated",
            "calibration_active": True,
        }
        return results
