"""
Daily Prediction Compiler.

Pre-compiles 5 tiers (Diamond, Platinum, Gold, Silver, Bronze) for today and
tomorrow, and stores them in db.compiled_predictions.

Tiers are formed from a single source: the same predictions list used by
/api/predictions/top15. This keeps formats consistent with the frontend and
guarantees the daily compiler doesn't drift from live predictions.
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Callable, Awaitable

logger = logging.getLogger(__name__)


# League IDs we treat as "big leagues" for the Platinum tier.
BIG_LEAGUE_IDS = {
    2, 3,        # UEFA CL, UEFA EL
    39, 40,      # Premier League, Championship
    61,          # Ligue 1
    78,          # Bundesliga
    135,         # Serie A
    140,         # La Liga
    253,         # MLS
    # Iter 145u — Russia (235) removed per user request — no daily-slip inclusion.
    71, 128, 94, 88, 144, 203, 341,  # Brasileirão, Argentina, Portugal, Eredivisie, Belgium, Turkey, Colombia
}


def _avg_confidence(item: Dict) -> float:
    tps = item.get("top_predictions", []) or []
    if not tps:
        return 0.0
    return sum(tp.get("confidence", 0) for tp in tps) / len(tps)


class DailyPredictionCompiler:
    def __init__(self, db, get_predictions_for_day: Callable[[str], Awaitable[List[Dict]]]):
        """
        get_predictions_for_day(day) -> coroutine returning list of prediction items
        in the same shape as /api/predictions/top15.
        """
        self.db = db
        self._get_predictions = get_predictions_for_day

    async def compile_daily_predictions(self) -> Dict:
        results = {
            "today": await self._compile_for_day("today"),
            "tomorrow": await self._compile_for_day("tomorrow"),
            "compiled_at": datetime.now(timezone.utc).isoformat(),
        }
        logger.info(
            f"Daily compile done. today={list(results['today'].keys())} "
            f"tomorrow={list(results['tomorrow'].keys())}"
        )
        return results

    async def _compile_for_day(self, day: str) -> Dict:
        try:
            preds = await self._get_predictions(day)
        except Exception as e:
            logger.error(f"Failed to fetch predictions for {day}: {e}")
            preds = []

        if not preds:
            logger.warning(f"No predictions to compile for {day}")
            return {}

        # Sort by avg confidence desc
        sorted_all = sorted(preds, key=_avg_confidence, reverse=True)

        big_league = [
            p for p in sorted_all
            if p.get("match", {}).get("league", {}).get("id") in BIG_LEAGUE_IDS
        ]

        tiers = {
            "diamond":  ("💎 Top 10 highest confidence",   sorted_all[:10]),
            "platinum": ("🏆 Top 15 from major leagues",   big_league[:15]),
            "gold":     ("🥇 Top 20 balanced predictions", sorted_all[:20]),
            "silver":   ("🥈 Top 25 solid predictions",    sorted_all[:25]),
            "bronze":   ("🥉 Top 30 decent predictions",   sorted_all[:30]),
        }

        if day == "today":
            base = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            base = (datetime.now(timezone.utc) + timedelta(days=1)).replace(
                hour=0, minute=0, second=0, microsecond=0
            )

        out = {}
        for tier_name, (description, tier_preds) in tiers.items():
            doc = {
                "day": day,
                "tier": tier_name,
                "date": base.isoformat(),
                "predictions": tier_preds,
                "stats": {
                    "total": len(tier_preds),
                    "tier": tier_name.capitalize(),
                    "description": description,
                    "avg_confidence": round(
                        sum(_avg_confidence(p) for p in tier_preds) / max(len(tier_preds), 1), 1
                    ),
                },
                "compiled_at": datetime.now(timezone.utc).isoformat(),
                "expires_at": (base + timedelta(days=2)).isoformat(),
            }
            await self.db.compiled_predictions.update_one(
                {"day": day, "tier": tier_name},
                {"$set": doc},
                upsert=True,
            )
            out[tier_name] = {
                "predictions": tier_preds,
                "stats": doc["stats"],
            }
            logger.info(f"  {tier_name.upper()} ({day}): {len(tier_preds)} predictions")

        return out


def get_compiler(db, get_predictions_for_day):
    return DailyPredictionCompiler(db, get_predictions_for_day)
