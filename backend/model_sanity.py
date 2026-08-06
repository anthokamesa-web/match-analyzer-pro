"""
Model sanity check — scan today's stored predictions and flag any where the
internal xG expectation contradicts the published 1X2 prediction by more
than a configured margin.

This surfaces future regressions of the kind that caused the April 2026
probability-axes-swapped bug (where xG said "home scores 3.3" but the
probability picked Away).

Persistence
-----------
Flags are written to `model_sanity_flags` with the shape:
    {
      id, match_id, fixture_id, league, kickoff_utc,
      predicted: { market: "1X2 Match Result", prediction, confidence },
      expected_side: "Home Win" | "Draw" | "Away Win",
      lambda_home, lambda_away, delta_pp,
      reason: str, created_at
    }

Old flags (> 14 days) are purged at the start of each run.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)

LAMBDA_RE = re.compile(r"λ[:\s]*([\d.]+)\s*[-/x]\s*([\d.]+)", re.IGNORECASE)
DISAGREE_THRESHOLD_PP = 20.0  # flag when stored confidence for a non-favoured side >= this


def _extract_lambdas(rationale: str) -> Optional[Tuple[float, float]]:
    """Find 'λ: 1.29-1.87' (or similar) in the rationale string."""
    if not rationale:
        return None
    m = LAMBDA_RE.search(rationale)
    if not m:
        return None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None


def _expected_side(lh: float, la: float, draw_band: float = 0.3) -> str:
    if lh - la > draw_band:
        return "Home Win"
    if la - lh > draw_band:
        return "Away Win"
    return "Draw"


async def run_model_sanity_check(db) -> Dict[str, Any]:
    """Scan today's 1X2 predictions and write disagreement flags.

    Returns a compact summary dict for cron status.
    """
    now = datetime.now(timezone.utc)
    cutoff_old = now - timedelta(days=14)
    purged = await db.model_sanity_flags.delete_many({"created_at": {"$lt": cutoff_old.isoformat()}})

    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_end = today_start + timedelta(days=2)

    # Join predictions with their matches for kickoff filtering.
    cursor = db.predictions.find({}, {"_id": 0}).sort("generated_at", -1).limit(500)
    scanned = 0
    flagged_ids = []

    async for pred in cursor:
        scanned += 1
        match = await db.matches.find_one(
            {"id": pred.get("match_id")}, {"_id": 0, "league": 1, "home_team": 1, "away_team": 1, "date": 1}
        )
        if not match:
            continue
        kickoff = match.get("date")
        try:
            ko_dt = datetime.fromisoformat(str(kickoff).replace("Z", "+00:00")) if kickoff else None
        except Exception:
            ko_dt = None
        if ko_dt is not None and not (today_start <= ko_dt <= tomorrow_end):
            continue  # only today/tomorrow

        one_x_two = next(
            (m for m in (pred.get("markets") or []) if "1X2" in (m.get("market_type") or "")),
            None,
        )
        if not one_x_two:
            continue

        rationale = one_x_two.get("rationale") or ""
        lambdas = _extract_lambdas(rationale)
        if not lambdas:
            continue  # nothing to compare against
        lh, la = lambdas

        prediction = one_x_two.get("prediction") or ""
        confidence = float(one_x_two.get("confidence") or 0)
        expected = _expected_side(lh, la)

        if prediction == expected:
            continue  # all good

        # Disagreement. Only flag if the picked side has non-trivial confidence.
        if confidence < DISAGREE_THRESHOLD_PP:
            continue

        flag_id = str(uuid.uuid4())
        flag = {
            "id": flag_id,
            "match_id": pred.get("match_id"),
            "fixture_id": pred.get("fixture_id"),
            "league": (match.get("league") or {}).get("name"),
            "home_team": (match.get("home_team") or {}).get("name"),
            "away_team": (match.get("away_team") or {}).get("name"),
            "kickoff_utc": kickoff,
            "predicted": {
                "market": one_x_two.get("market_type"),
                "prediction": prediction,
                "confidence": confidence,
            },
            "expected_side": expected,
            "lambda_home": lh,
            "lambda_away": la,
            "delta_pp": round(confidence, 2),
            "reason": (
                f"xG expects {expected} (λ {lh:.2f} vs {la:.2f}) but model published "
                f"{prediction} at {confidence:.1f}% confidence."
            ),
            "created_at": now.isoformat(),
        }
        # Upsert — don't pile flags for the same prediction across runs
        await db.model_sanity_flags.update_one(
            {"match_id": pred.get("match_id"), "predicted.market": one_x_two.get("market_type")},
            {"$set": flag},
            upsert=True,
        )
        flagged_ids.append(flag_id)

    return {
        "scanned": scanned,
        "flagged": len(flagged_ids),
        "purged_old": purged.deleted_count,
        "threshold_pp": DISAGREE_THRESHOLD_PP,
    }
