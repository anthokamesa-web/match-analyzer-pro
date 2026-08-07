"""Iter 145bt — Double Chance Daily Betslip compiler.

Mirrors `halftime_betslip_compiler.py` but specialised for the
Double Chance market (DC) — historically the platform's strongest
market at ~70% hit-rate over thousands of settled picks.

Generates a 25-pick daily slate of the highest-conviction Double Chance
predictions across every league running today.  Each pick combines:

  1) The model's pre-match DC probability (from prediction_cache or
     db.predictions).
  2) Composite score = raw confidence (DC is already self-calibrated so
     we don't need the HT-reputation layer).

Persisted to `db.double_chance_daily` keyed by date.  Auto-graded once
games complete via `settle_double_chance_for_date`.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

TOP_N = 25
MIN_BASE_CONFIDENCE = 55.0

# DC tokens we accept on the slate.
DC_MARKET_TOKENS = (
    "double chance",
    "dc",
)


def _is_dc_market(market_type: str, prediction: str = "") -> bool:
    mt = (market_type or "").lower().strip()
    if mt == "dc" or "double chance" in mt:
        return True
    pr = (prediction or "").lower()
    return any(tok in pr for tok in ("1x or", "x2 or", "12 or"))  # safety net


def _classify_dc_pick(prediction: str) -> Optional[str]:
    """Canonical DC code (1X / X2 / 12) extracted from a prediction string.

    Predictions come in two flavours:
      • Short codes: "1X", "X2", "12"
      • Natural language: "Home Win or Draw", "Away Win or Draw",
        "Home or Away Win", "Home/Away Win", etc.
    """
    p = (prediction or "").upper()
    # Short-code path first.
    compact = p.replace(" ", "")
    if "1X" in compact and "X2" not in compact:
        return "1X"
    if "X2" in compact and "1X" not in compact:
        return "X2"
    # Natural-language path.
    has_home = "HOME" in p
    has_away = "AWAY" in p
    has_draw = "DRAW" in p
    if has_home and has_draw and not has_away:
        return "1X"
    if has_away and has_draw and not has_home:
        return "X2"
    if has_home and has_away and not has_draw:
        return "12"
    # Last-ditch numeric.
    if "12" in compact:
        return "12"
    return None


def _parse_iso(d: Optional[str]) -> Optional[datetime]:
    if not d or not isinstance(d, str):
        return None
    try:
        return datetime.fromisoformat(d.replace("Z", "+00:00"))
    except Exception:
        return None


def _is_kickoff_on_date(kickoff: Optional[str], date_str: str) -> bool:
    dt = _parse_iso(kickoff)
    if not dt:
        return False
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d") == date_str


def _is_upcoming(kickoff: Optional[str]) -> bool:
    dt = _parse_iso(kickoff)
    if not dt:
        return False
    return dt.astimezone(timezone.utc) >= datetime.now(timezone.utc) - timedelta(minutes=5)


def _grade_dc(dc_code: Optional[str], gh: Optional[int], ga: Optional[int]) -> Optional[str]:
    """Return 'hit' / 'miss' if both score and code are present, else None."""
    if dc_code is None or gh is None or ga is None:
        return None
    if gh > ga:
        result = "1"
    elif gh < ga:
        result = "2"
    else:
        result = "X"
    return "hit" if result in dc_code else "miss"


async def compile_double_chance_betslip(
    db,
    date_str: Optional[str] = None,
    *,
    include_past_kickoffs: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build (or rebuild) the Double Chance slate for `date_str` (UTC).

    Auto-mode (`include_past_kickoffs=None`): keep history for today /
    past dates, drop past kickoffs only for future dates.
    """
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if include_past_kickoffs is None:
        try:
            target = datetime.fromisoformat(date_str).date()
            today = datetime.now(timezone.utc).date()
            include_past_kickoffs = target <= today
        except Exception:
            include_past_kickoffs = False

    # 3-tier source: prediction_cache → daily_archive → db.predictions
    try:
        yest = (datetime.fromisoformat(date_str) - timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        yest = date_str
    keys = [f"predictions_today_{date_str}", f"predictions_tomorrow_{yest}"]

    raw: List[Dict[str, Any]] = []
    seen_fids = set()
    for k in keys:
        cache = await db.prediction_cache.find_one({"cache_key": k}, {"_id": 0, "predictions": 1})
        for p in (cache or {}).get("predictions") or []:
            m = p.get("match") or {}
            fid = m.get("fixture_id") or m.get("id")
            if not fid or fid in seen_fids:
                continue
            kickoff = m.get("date") or m.get("kickoff")
            if not _is_kickoff_on_date(kickoff, date_str):
                continue
            if not include_past_kickoffs and not _is_upcoming(kickoff):
                continue
            seen_fids.add(fid)
            raw.append(p)

    # Fallback to db.predictions joined with db.matches.
    if not raw:
        fixture_docs: Dict[int, Dict[str, Any]] = {}
        async for m in db.matches.find(
            {"date": {"$regex": f"^{date_str}"}}, {"_id": 0},
        ):
            fid = m.get("fixture_id")
            if fid is None:
                continue
            fixture_docs[int(fid)] = m
        if fixture_docs:
            async for pred in db.predictions.find(
                {"fixture_id": {"$in": list(fixture_docs.keys())}}, {"_id": 0},
            ):
                fid = int(pred["fixture_id"])
                if fid in seen_fids:
                    continue
                m = fixture_docs.get(fid)
                if not m:
                    continue
                kickoff = m.get("date")
                if not _is_kickoff_on_date(kickoff, date_str):
                    continue
                if not include_past_kickoffs and not _is_upcoming(kickoff):
                    continue
                raw.append({
                    "match": {
                        "fixture_id": fid,
                        "id": m.get("id") or fid,
                        "date": kickoff,
                        "home_team": m.get("home_team") or {},
                        "away_team": m.get("away_team") or {},
                        "league": m.get("league") or {},
                    },
                    "top_predictions": pred.get("markets") or pred.get("top_predictions") or [],
                })
                seen_fids.add(fid)

    # For each fixture, pick its single highest-conviction DC market.
    # Iter 275j — Betway-only league gate (same rule as x5 / Top 20 /
    # Easy Wins / Slips / Digest / Halftime).
    try:
        from betway_league_filter import is_league_betway_eligible as _is_betway
    except Exception:
        _is_betway = None
    picks: List[Dict[str, Any]] = []
    for p in raw:
        m = p.get("match") or {}
        if _is_betway is not None:
            _lg = m.get("league") or {}
            if not _is_betway(_lg.get("name"), _lg.get("country")):
                continue
        markets = p.get("top_predictions") or p.get("markets") or []
        if not isinstance(markets, list):
            continue
        best = None
        for mk in markets:
            mt = mk.get("market_type") or mk.get("market") or ""
            pr = mk.get("prediction") or mk.get("pick") or ""
            if not _is_dc_market(mt, pr):
                continue
            conf = mk.get("confidence")
            if conf is None or conf < MIN_BASE_CONFIDENCE:
                continue
            cand = {
                "market_type": mt or "Double Chance",
                "prediction": pr,
                "dc_code": _classify_dc_pick(pr),
                "confidence": float(conf),
                "risk_level": mk.get("risk_level"),
                "edge": float(mk.get("edge") or 0.0),
                "score": float(conf),  # DC is well-calibrated — confidence IS the score
                "rationale": mk.get("rationale"),
            }
            if best is None or cand["score"] > best["score"]:
                best = cand
        if not best:
            continue

        league = m.get("league") or {}
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        picks.append({
            "fixture_id": m.get("fixture_id") or m.get("id"),
            "kickoff": m.get("date") or m.get("kickoff"),
            "league": {
                "id": league.get("id"),
                "name": league.get("name"),
                "country": league.get("country"),
                "logo": league.get("logo"),
                "flag": league.get("flag"),
            },
            "home_team": {"id": home.get("id"), "name": home.get("name"), "logo": home.get("logo")},
            "away_team": {"id": away.get("id"), "name": away.get("name"), "logo": away.get("logo")},
            "pick": best,
        })

    picks.sort(key=lambda p: -(p["pick"]["score"]))
    picks = picks[:TOP_N]

    # Preserve prior outcomes if rebuilding.
    prior = await db.double_chance_daily.find_one(
        {"date": date_str}, {"_id": 0, "picks": 1},
    )
    prior_by_fid: Dict[Any, Dict[str, Any]] = {}
    for pp in (prior or {}).get("picks") or []:
        prior_by_fid[pp.get("fixture_id")] = pp
    for p in picks:
        ppick = prior_by_fid.get(p["fixture_id"]) or {}
        if ppick.get("outcome") and ppick["outcome"] != "pending":
            p["outcome"] = ppick["outcome"]
        if ppick.get("actual_score"):
            p["actual_score"] = ppick["actual_score"]

    summary = None
    if picks:
        hit = sum(1 for p in picks if p.get("outcome") == "hit")
        miss = sum(1 for p in picks if p.get("outcome") == "miss")
        void = sum(1 for p in picks if p.get("outcome") == "void")
        graded = hit + miss
        summary = {
            "hit": hit,
            "miss": miss,
            "pending": len(picks) - graded - void,
            "void": void,
            "graded": graded,
            "hit_rate": round((hit / graded * 100), 1) if graded else None,
        }

    doc = {
        "date": date_str,
        "n_picks": len(picks),
        "picks": picks,
        "summary": summary,
        "settled": False,
        "compiled_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.double_chance_daily.update_one(
        {"date": date_str}, {"$set": doc}, upsert=True,
    )

    # Opportunistic settle for past/today slates.
    if include_past_kickoffs:
        try:
            await settle_double_chance_for_date(db, date_str)
            doc = await db.double_chance_daily.find_one({"date": date_str}, {"_id": 0}) or doc
        except Exception as e:
            logger.debug("[dc-slip] opportunistic settle failed for %s: %s", date_str, e)
    return doc


async def compile_double_chance_week(db, days: int = 7) -> List[Dict[str, Any]]:
    """Pre-compile today + the next `days-1` UTC days."""
    today_utc = datetime.now(timezone.utc).date()
    out: List[Dict[str, Any]] = []
    for delta in range(0, max(1, int(days))):
        d = (today_utc + timedelta(days=delta)).isoformat()
        doc = await compile_double_chance_betslip(db, d, include_past_kickoffs=None)
        out.append({
            "date": d,
            "n_picks": doc.get("n_picks", 0),
            "summary": doc.get("summary"),
            "settled": doc.get("settled", False),
        })
    return out


async def compile_dc_week_best(
    db,
    week_start: Optional[str] = None,
    top_per_day: int = 5,
) -> Dict[str, Any]:
    """Iter 145bt — Mon→Sun top-N DC picks per day (parallel of HT
    week-best).  Each day surfaces `top_per_day` highest-confidence DC
    picks; week-level summary aggregates outcomes."""
    today_utc = datetime.now(timezone.utc).date()
    if week_start:
        try:
            anchor = datetime.fromisoformat(week_start).date()
        except Exception:
            anchor = today_utc
    else:
        anchor = today_utc
    monday = anchor - timedelta(days=anchor.weekday())
    sunday = monday + timedelta(days=6)
    top_per_day = max(1, min(int(top_per_day or 5), 25))

    day_dates = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    weekday_names = ["Monday", "Tuesday", "Wednesday", "Thursday",
                     "Friday", "Saturday", "Sunday"]

    docs_by_date: Dict[str, Dict[str, Any]] = {}
    async for d in db.double_chance_daily.find(
        {"date": {"$in": day_dates}}, {"_id": 0},
    ):
        docs_by_date[d["date"]] = d

    days_out: List[Dict[str, Any]] = []
    agg_hit = agg_miss = agg_void = agg_pending = 0
    for i, d in enumerate(day_dates):
        doc = docs_by_date.get(d)
        picks = (doc or {}).get("picks") or []
        top = picks[:top_per_day]
        hit = sum(1 for p in top if p.get("outcome") == "hit")
        miss = sum(1 for p in top if p.get("outcome") == "miss")
        void = sum(1 for p in top if p.get("outcome") == "void")
        graded = hit + miss
        pending = len(top) - graded - void
        agg_hit += hit
        agg_miss += miss
        agg_void += void
        agg_pending += pending
        days_out.append({
            "date": d,
            "weekday": weekday_names[i],
            "n_picks": len(top),
            "n_available": len(picks),
            "summary": {
                "hit": hit, "miss": miss, "void": void,
                "pending": pending, "graded": graded,
                "hit_rate": round((hit / graded * 100), 1) if graded else None,
            },
            "picks": top,
        })

    agg_graded = agg_hit + agg_miss
    return {
        "week_start": monday.isoformat(),
        "week_end": sunday.isoformat(),
        "top_per_day": top_per_day,
        "days": days_out,
        "summary": {
            "n_picks": sum(d["n_picks"] for d in days_out),
            "hit": agg_hit, "miss": agg_miss, "void": agg_void,
            "pending": agg_pending, "graded": agg_graded,
            "hit_rate": round((agg_hit / agg_graded * 100), 1) if agg_graded else None,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


async def get_double_chance_week(db, days: int = 7) -> Dict[str, Any]:
    """N-day overview strip.

    Iter 275f — mirrors the halftime week window logic: short
    requests (≤7d) keep the day-picker layout (yesterday + today +
    upcoming); longer requests tilt backwards so the archived hit-
    tracker shows real history.
    """
    today_utc = datetime.now(timezone.utc).date()
    n = max(1, int(days))
    if n <= 7:
        offsets = [-1, 0] + list(range(1, n - 1)) if n >= 2 else [0]
    else:
        past = n - 2 if n > 2 else n - 1
        offsets = list(range(-past, 0)) + [0, 1]
    target_dates = [(today_utc + timedelta(days=delta)).isoformat() for delta in offsets]

    existing: Dict[str, Dict[str, Any]] = {}
    async for d in db.double_chance_daily.find(
        {"date": {"$in": target_dates}},
        {"_id": 0, "date": 1, "n_picks": 1, "summary": 1, "settled": 1},
    ):
        existing[d["date"]] = d

    # Fixtures-scheduled hint per day.
    fixtures_scheduled: Dict[str, int] = {}
    for ds in target_dates:
        fixtures_scheduled[ds] = await db.matches.count_documents(
            {"date": {"$regex": f"^{ds}"}}
        )

    out: List[Dict[str, Any]] = []
    for ds in target_dates:
        slot = existing.get(ds) or {}
        out.append({
            "date": ds,
            "n_picks": slot.get("n_picks", 0),
            "summary": slot.get("summary"),
            "settled": slot.get("settled", False),
            "fixtures_scheduled": fixtures_scheduled.get(ds, 0),
        })
    return {
        "today": today_utc.isoformat(),
        "days": out,
    }


async def settle_double_chance_for_date(db, date_str: str) -> Dict[str, Any]:
    """Grade every DC pick on the slate against the final result.

    Reads `db.matches.goals_home / goals_away`, writes `outcome` and
    `actual_score` per pick, and a daily `summary` block."""
    doc = await db.double_chance_daily.find_one({"date": date_str}, {"_id": 0})
    if not doc:
        return {"updated": False, "reason": "no slip for date"}

    picks = doc.get("picks") or []
    fids = [p.get("fixture_id") for p in picks if p.get("fixture_id")]
    if not fids:
        return {"updated": False, "reason": "no fixtures on slip"}

    matches_by_fid: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "goals_home": 1, "goals_away": 1, "status": 1},
    ):
        matches_by_fid[m["fixture_id"]] = m

    _FINAL_STATUSES = {"FT", "AET", "PEN", "AWD"}
    hit = miss = void = pending = 0
    for p in picks:
        fid = p.get("fixture_id")
        row = matches_by_fid.get(fid) or {}
        status = (row.get("status") or "").upper()
        gh = row.get("goals_home")
        ga = row.get("goals_away")
        if status not in _FINAL_STATUSES or gh is None or ga is None:
            # Keep prior outcome if already graded.
            existing = p.get("outcome")
            if existing in ("hit", "miss", "void"):
                if existing == "hit":
                    hit += 1
                elif existing == "miss":
                    miss += 1
                else:
                    void += 1
            else:
                pending += 1
                p["outcome"] = "pending"
            continue
        if status == "AWD":
            p["outcome"] = "void"
            void += 1
            continue
        dc_code = (p.get("pick") or {}).get("dc_code") or _classify_dc_pick(
            (p.get("pick") or {}).get("prediction") or ""
        )
        graded = _grade_dc(dc_code, gh, ga)
        if graded == "hit":
            hit += 1
            p["outcome"] = "hit"
        elif graded == "miss":
            miss += 1
            p["outcome"] = "miss"
        else:
            void += 1
            p["outcome"] = "void"
        p["actual_score"] = f"{gh}-{ga}"

    graded_n = hit + miss
    summary = {
        "hit": hit, "miss": miss, "void": void,
        "pending": pending, "graded": graded_n,
        "hit_rate": round((hit / graded_n * 100), 1) if graded_n else None,
    }
    await db.double_chance_daily.update_one(
        {"date": date_str},
        {"$set": {
            "picks": picks,
            "summary": summary,
            "settled": pending == 0,
            "settled_at": datetime.now(timezone.utc).isoformat(),
        }},
    )
    return {"updated": True, "summary": summary}
