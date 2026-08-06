"""
Iter 145av — Mirror Halftime-Betslip + Daily-Double picks into
`db.prediction_results` so they participate in:

  - Accuracy-by-league rollups (`rebuild_accuracy_summary`)
  - Self-learning calibration table (`rebuild_calibration_table`)
  - Public Track Record / share / digests

Picks are already settled in their own collections (`halftime_betslip_daily`,
`daily_double_slip`).  We don't move them — we ADD them to the canonical
`prediction_results.results[]` array so the existing accuracy/calibration
code keeps working with zero schema changes.

Each mirrored row carries `_source` ∈ {"ht_betslip", "daily_double"} for
debuggability and so we never duplicate a mirror on subsequent settles.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


def _parse_actual_ht(s: Optional[str]) -> Optional[Dict[str, int]]:
    """Parse strings like '1-2', 'HT 1-2', '1-2 (HT 0-1)' into {home, away}."""
    if not s:
        return None
    try:
        import re
        m = re.search(r"HT\s+(\d+)\s*-\s*(\d+)", str(s))
        if m:
            return {"home": int(m.group(1)), "away": int(m.group(2))}
        m = re.match(r"\s*(\d+)\s*-\s*(\d+)", str(s))
        if m:
            return {"home": int(m.group(1)), "away": int(m.group(2))}
    except Exception:
        pass
    return None


async def _has_existing_mirror(
    db, fid: Any, source: str, market_type: str, prediction: str
) -> bool:
    """Idempotency guard — avoid stamping the same mirror row twice."""
    norm_pred = (prediction or "").lower()
    doc = await db.prediction_results.find_one(
        {"fixture_id": fid}, {"_id": 0, "results": 1}
    )
    if not doc:
        return False
    for r in doc.get("results") or []:
        if (
            r.get("_source") == source
            and (r.get("market_type") or "") == market_type
            and (r.get("prediction") or "").lower() == norm_pred
        ):
            return True
    return False


async def mirror_ht_betslip_to_prediction_results(
    db, date_str: str
) -> Dict[str, int]:
    """Mirror every settled Halftime-Betslip pick for `date_str` into
    `db.prediction_results`.

    Only picks with outcome ∈ {hit, miss} are mirrored (voids/pendings are
    skipped — they don't carry a signal).  Idempotent: a second run on the
    same slate is a no-op."""
    slip = await db.halftime_betslip_daily.find_one(
        {"date": date_str}, {"_id": 0}
    )
    if not slip:
        return {"mirrored": 0, "skipped_existing": 0, "skipped_pending": 0}

    mirrored = 0
    skipped_existing = 0
    skipped_pending = 0

    for pick in slip.get("picks") or []:
        outcome_str = pick.get("outcome")
        if outcome_str not in ("hit", "miss"):
            skipped_pending += 1
            continue
        fid = pick.get("fixture_id")
        if fid is None:
            continue
        pk = pick.get("pick") or {}
        market_type = pk.get("market") or pk.get("market_short") or ""
        prediction = pk.get("prediction") or ""
        if not market_type or not prediction:
            continue

        if await _has_existing_mirror(db, fid, "ht_betslip", market_type, prediction):
            skipped_existing += 1
            continue

        league = pick.get("league") or {}
        home = pick.get("home_team") or {}
        away = pick.get("away_team") or {}
        confidence = pk.get("adjusted_confidence") or pk.get("base_confidence") or 0

        market_result = {
            "market_type": market_type,
            "prediction": prediction,
            "confidence": float(confidence),
            "risk_level": pk.get("risk_level") or "Medium",
            "outcome": outcome_str == "hit",
            "league_name": league.get("name") or "Unknown",
            "league_id": league.get("id"),
            "country": league.get("country") or "",
            "home_team_id": home.get("id"),
            "away_team_id": away.get("id"),
            "home_team_name": home.get("name"),
            "away_team_name": away.get("name"),
            "_source": "ht_betslip",
        }

        # Upsert: ensure the fixture-level metadata is present, then push the
        # mirrored market result.  Conditional $setOnInsert on context fields
        # so we don't overwrite richer data the main settle path put there.
        actual_ht = _parse_actual_ht(pick.get("actual_ht"))
        set_on_insert: Dict[str, Any] = {
            "fixture_id": fid,
            "league_name": market_result["league_name"],
            "league_id": market_result["league_id"],
            "country": market_result["country"],
            "home_team_id": market_result["home_team_id"],
            "away_team_id": market_result["away_team_id"],
            "settled_at": datetime.now(timezone.utc).isoformat(),
        }
        if actual_ht:
            set_on_insert["actual_ht_score"] = actual_ht

        await db.prediction_results.update_one(
            {"fixture_id": fid},
            {
                "$setOnInsert": set_on_insert,
                "$push": {"results": market_result},
            },
            upsert=True,
        )
        mirrored += 1

    if mirrored:
        logger.info(
            "[mirror] %s HT-betslip → prediction_results: mirrored=%d skipped_existing=%d skipped_pending=%d",
            date_str, mirrored, skipped_existing, skipped_pending,
        )
    return {
        "mirrored": mirrored,
        "skipped_existing": skipped_existing,
        "skipped_pending": skipped_pending,
    }


async def mirror_daily_double_to_prediction_results(
    db, date_str: str
) -> Dict[str, int]:
    """Mirror every settled Daily-Double leg for `date_str` into
    `db.prediction_results`.  Only hit/miss legs are mirrored.  Idempotent."""
    slip = await db.daily_double_slip.find_one(
        {"date": date_str}, {"_id": 0}
    )
    if not slip:
        return {"mirrored": 0, "skipped_existing": 0, "skipped_pending": 0}

    mirrored = 0
    skipped_existing = 0
    skipped_pending = 0

    for leg in slip.get("legs") or []:
        outcome_str = leg.get("outcome")
        if outcome_str not in ("hit", "miss"):
            skipped_pending += 1
            continue
        fid = leg.get("fixture_id")
        if fid is None:
            continue
        market_type = leg.get("market") or ""
        prediction = leg.get("prediction") or ""
        if not market_type or not prediction:
            continue

        if await _has_existing_mirror(db, fid, "daily_double", market_type, prediction):
            skipped_existing += 1
            continue

        league = leg.get("league") or {}
        home = leg.get("home_team") or {}
        away = leg.get("away_team") or {}
        confidence = leg.get("confidence") or 0

        market_result = {
            "market_type": market_type,
            "prediction": prediction,
            "confidence": float(confidence),
            "risk_level": leg.get("risk_level") or "Medium",
            "outcome": outcome_str == "hit",
            "league_name": league.get("name") or "Unknown",
            "league_id": league.get("id"),
            "country": league.get("country") or "",
            "home_team_id": home.get("id"),
            "away_team_id": away.get("id"),
            "home_team_name": home.get("name"),
            "away_team_name": away.get("name"),
            "odds": leg.get("odds"),
            "bookmaker": leg.get("bookmaker"),
            "_source": "daily_double",
        }

        set_on_insert: Dict[str, Any] = {
            "fixture_id": fid,
            "league_name": market_result["league_name"],
            "league_id": market_result["league_id"],
            "country": market_result["country"],
            "home_team_id": market_result["home_team_id"],
            "away_team_id": market_result["away_team_id"],
            "settled_at": datetime.now(timezone.utc).isoformat(),
        }
        actual_ht = _parse_actual_ht(leg.get("actual"))
        if actual_ht:
            set_on_insert["actual_ht_score"] = actual_ht

        await db.prediction_results.update_one(
            {"fixture_id": fid},
            {
                "$setOnInsert": set_on_insert,
                "$push": {"results": market_result},
            },
            upsert=True,
        )
        mirrored += 1

    if mirrored:
        logger.info(
            "[mirror] %s daily-double → prediction_results: mirrored=%d skipped_existing=%d skipped_pending=%d",
            date_str, mirrored, skipped_existing, skipped_pending,
        )
    return {
        "mirrored": mirrored,
        "skipped_existing": skipped_existing,
        "skipped_pending": skipped_pending,
    }


async def mirror_all_for_date(db, date_str: str) -> Dict[str, Any]:
    """Convenience wrapper used by settle jobs + admin endpoint."""
    ht = await mirror_ht_betslip_to_prediction_results(db, date_str)
    dd = await mirror_daily_double_to_prediction_results(db, date_str)
    return {"date": date_str, "ht_betslip": ht, "daily_double": dd}


async def backfill_all_history(
    db, days: int = 90, include_today: bool = True
) -> Dict[str, Any]:
    """One-shot backfill: walk every dated slip in both collections and
    mirror them in.  Idempotent — safe to run repeatedly.  Used by the
    admin endpoint to populate historical signal."""
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    dates_set: set = set()
    cur = db.halftime_betslip_daily.find({}, {"_id": 0, "date": 1}).limit(days * 4)
    async for d in cur:
        if d.get("date"):
            dates_set.add(d["date"])
    cur = db.daily_double_slip.find({}, {"_id": 0, "date": 1}).limit(days * 4)
    async for d in cur:
        if d.get("date"):
            dates_set.add(d["date"])

    if not include_today:
        today = now.strftime("%Y-%m-%d")
        dates_set.discard(today)

    # Bound to the lookback window.
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    dates: List[str] = sorted([d for d in dates_set if d >= cutoff])

    totals = {"ht_mirrored": 0, "dd_mirrored": 0, "dates": len(dates)}
    for d in dates:
        out = await mirror_all_for_date(db, d)
        totals["ht_mirrored"] += out["ht_betslip"]["mirrored"]
        totals["dd_mirrored"] += out["daily_double"]["mirrored"]
    return totals
