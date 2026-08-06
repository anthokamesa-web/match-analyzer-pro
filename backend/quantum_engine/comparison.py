"""Side-by-side comparison layer — pairs Classic + Quantum predictions
for the same fixture and computes:
  * agreement score (per-market overlap)
  * divergence map (markets where the engines disagree most)
  * historical trustworthiness per (engine, market)
  * final recommendation: safe pick / value pick / high-risk pick

Storage:
  * `db.quantum_predictions` — Quantum engine output keyed by fixture_id
  * `db.engine_comparison_log` — every comparison run (for backtesting)
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def _normalise_pred(p: str) -> str:
    """Make 'Home Win (Draw Refunded)' compare equal to 'Home Win'."""
    if not p:
        return ""
    return (
        p.lower()
         .replace(" - both teams will score", "")
         .replace(" - both teams won't score", "")
         .replace(" (draw refunded)", "")
         .replace(" (ht)", "")
         .strip()
    )


def _normalise_mt(mt: str) -> str:
    """Bring Classic's market_type labels into alignment with Quantum's.

    Classic uses things like 'Over/Under 2.5 Goals' vs Quantum's
    'Over/Under 2.5'; align them on a canonical form so the pair-up
    surfaces real agreement instead of false 'single-engine-only'.
    """
    if not mt:
        return ""
    s = mt.strip()
    # Strip trailing " Goals"
    if s.endswith(" Goals"):
        s = s[: -len(" Goals")]
    # Both engines have these
    s = s.replace("Both Teams to Score (BTTS)", "BTTS")
    s = s.replace("Both Teams To Score", "BTTS")
    s = s.replace("Draw No Bet (DNB)", "DNB")
    s = s.replace("Draw No Bet", "DNB")
    return s.strip()


def compare_predictions(
    classic_markets: List[Dict[str, Any]],
    quantum_markets: List[Dict[str, Any]],
    market_trust: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, Any]:
    """Side-by-side compare two engines' market lists.  Returns:
      * `pairs`: list[{market_type, classic, quantum, agree, conf_delta, value_edge_delta}]
      * `agreement_score`: 0..1 fraction of markets where engines pick the same side
      * `divergence_score`: 1 - agreement_score, weighted by confidence gap
      * `recommendation`: {safe, value, high_risk} → market dicts
    """
    by_mt_classic: Dict[str, Dict[str, Any]] = {}
    by_mt_classic_label: Dict[str, str] = {}
    for m in classic_markets:
        key = _normalise_mt(m.get("market_type") or "")
        if key:
            by_mt_classic[key] = m
            by_mt_classic_label[key] = m.get("market_type") or key
    by_mt_quantum: Dict[str, Dict[str, Any]] = {}
    by_mt_quantum_label: Dict[str, str] = {}
    for m in quantum_markets:
        key = _normalise_mt(m.get("market_type") or "")
        if key:
            by_mt_quantum[key] = m
            by_mt_quantum_label[key] = m.get("market_type") or key
    all_mts = sorted(set(by_mt_classic.keys()) | set(by_mt_quantum.keys()))

    pairs: List[Dict[str, Any]] = []
    agree_count = 0
    disagree_weighted = 0.0
    total = 0

    for mt in all_mts:
        c = by_mt_classic.get(mt)
        q = by_mt_quantum.get(mt)
        if not c or not q:
            pairs.append({
                "market_type": mt,
                "classic": c,
                "quantum": q,
                "agree": None,
                "single_engine_only": True,
            })
            continue
        agree = _normalise_pred(c.get("prediction") or "") == _normalise_pred(q.get("prediction") or "")
        c_conf = float(c.get("confidence") or 0)
        q_conf = float(q.get("confidence") or 0)
        c_edge = float(c.get("value_edge") or 0)
        q_edge = float(q.get("value_edge") or 0)
        pairs.append({
            "market_type": mt,
            "classic": c,
            "quantum": q,
            "agree": agree,
            "conf_delta": round(q_conf - c_conf, 2),
            "value_edge_delta": round(q_edge - c_edge, 2),
            "trusted_engine": _pick_trusted(mt, market_trust),
        })
        total += 1
        if agree:
            agree_count += 1
        else:
            disagree_weighted += abs(c_conf - q_conf) / 100.0

    agreement_score = (agree_count / total) if total > 0 else 0.0
    divergence_score = (disagree_weighted / total) if total > 0 else 0.0

    # Final recommendation — pick the highest-confidence row from EACH
    # engine, then the one with highest value-edge across both.
    recommendation = _build_recommendation(classic_markets, quantum_markets, market_trust)

    return {
        "pairs": pairs,
        "agreement_score": round(agreement_score, 3),
        "divergence_score": round(divergence_score, 3),
        "n_markets": total,
        "recommendation": recommendation,
    }


def _pick_trusted(market_type: str, market_trust: Optional[Dict[str, Dict[str, float]]]) -> str:
    """Per-market trust based on rolling ROI tables; returns 'classic',
    'quantum', or 'either'."""
    if not market_trust:
        return "either"
    c = market_trust.get("classic", {}).get(market_type)
    q = market_trust.get("quantum", {}).get(market_type)
    if c is None and q is None:
        return "either"
    c_roi = (c or {}).get("est_roi", -999)
    q_roi = (q or {}).get("est_roi", -999)
    if c_roi == -999:
        return "quantum"
    if q_roi == -999:
        return "classic"
    if q_roi > c_roi + 0.02:
        return "quantum"
    if c_roi > q_roi + 0.02:
        return "classic"
    return "either"


def _build_recommendation(
    classic: List[Dict[str, Any]],
    quantum: List[Dict[str, Any]],
    market_trust: Optional[Dict[str, Dict[str, float]]],
) -> Dict[str, Any]:
    """Produce safe / value / high-risk recommendations from both lists."""
    all_picks = list(classic or []) + list(quantum or [])
    safe = next((m for m in sorted(all_picks, key=lambda x: float(x.get("confidence") or 0), reverse=True)
                 if float(m.get("confidence") or 0) >= 80), None)
    value = next((m for m in sorted(all_picks, key=lambda x: float(x.get("value_edge") or 0), reverse=True)
                  if float(m.get("value_edge") or 0) > 3), None)
    high = next((m for m in sorted(all_picks, key=lambda x: float(x.get("confidence") or 0))
                 if 50 <= float(m.get("confidence") or 0) < 65), None)
    return {
        "safe": _slim(safe),
        "value": _slim(value),
        "high_risk": _slim(high),
    }


def _slim(m: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not m:
        return None
    return {
        "market_type": m.get("market_type"),
        "prediction": m.get("prediction"),
        "confidence": m.get("confidence"),
        "value_edge": m.get("value_edge"),
        "engine": m.get("_engine") or "classic",
    }


async def log_comparison(
    db, fixture_id: int, summary: Dict[str, Any],
) -> None:
    """Persist a comparison summary for later backtesting."""
    try:
        await db.engine_comparison_log.insert_one({
            "fixture_id": int(fixture_id),
            "logged_at": datetime.now(timezone.utc).isoformat(),
            "agreement_score": summary.get("agreement_score"),
            "divergence_score": summary.get("divergence_score"),
            "n_markets": summary.get("n_markets"),
            "recommendation": summary.get("recommendation"),
        })
    except Exception:
        pass
