"""Iter 145x — Halftime Daily Betslip compiler.

Generates a 25-pick daily slate of the highest-conviction HALFTIME-ONLY
predictions across every league running today.  Each pick combines:

  1) The model's pre-match HT-market probability (from prediction_cache).
  2) A league-reputation multiplier (some leagues consistently produce
     HT goals, others are notoriously goalless until late).
  3) A team-pair reputation multiplier (HT scored / conceded rates).
  4) A composite score that prioritises high-conviction AND
     reputation-aligned picks — not just blind confidence.

Persisted to `db.halftime_betslip_daily` keyed by date.  Auto-graded once
games complete via `_settle_halftime_betslip_for_date` (matches the
existing daily-slip settlement pattern).
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional
from hidden_picks import is_hidden, refresh as refresh_hidden

from halftime_reputation import (
    compute_ht_reputation,
    league_alignment,
    team_alignment,
)

logger = logging.getLogger(__name__)

TOP_N = 25
MIN_BASE_CONFIDENCE = 55.0  # below this the model isn't sure enough

# HT-specific market tokens we accept on the slate.
HT_MARKET_TOKENS = (
    "ht btts",
    "halftime btts",
    "ht o/u 0.5",
    "ht over 0.5",
    "ht o/u 1.5",
    "ht over 1.5",
    "ht result",
    "halftime result",
    "1st half",
)


def _is_ht_market(market_type: str, prediction: str = "") -> bool:
    text = f"{(market_type or '').lower()} {(prediction or '').lower()}"
    return any(tok in text for tok in HT_MARKET_TOKENS)


def _classify_market(market_type: str, prediction: str) -> str:
    """Canonical short label for grouping + UI badge colour."""
    mt = (market_type or "").lower()
    pr = (prediction or "").lower()
    if "btts" in mt:
        return "HT BTTS"
    if "result" in mt or "1x2" in mt:
        return "HT Result"
    if "1.5" in (mt + " " + pr):
        return "HT O/U 1.5"
    return "HT O/U 0.5"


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
    """True iff the kickoff is now or in the future (UTC).  Used so we
    don't litter today's slate with already-played fixtures."""
    dt = _parse_iso(kickoff)
    if not dt:
        return False
    return dt.astimezone(timezone.utc) >= datetime.now(timezone.utc) - timedelta(minutes=5)


async def compile_halftime_betslip(
    db,
    date_str: Optional[str] = None,
    *,
    include_past_kickoffs: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build (or rebuild) the HT betslip for `date_str` (UTC).

    `include_past_kickoffs`:
      - `None` (default) — auto: keep past kickoffs when `date_str` is
        today UTC or earlier, drop them only for future days.  Means
        historical slates can be rebuilt without losing every pick the
        moment kickoffs roll into the past.
      - `True`  — always keep past kickoffs (backfill/archive paths).
      - `False` — always drop past kickoffs (live-only filtering).
    """
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if include_past_kickoffs is None:
        try:
            target = datetime.fromisoformat(date_str).date()
            today = datetime.now(timezone.utc).date()
            # Past or today: keep history.  Only future days strip past
            # kickoffs (none exist for future days, so this is a no-op
            # there but keeps the contract symmetric).
            include_past_kickoffs = target <= today
        except Exception:
            include_past_kickoffs = False
    ht_rep = await compute_ht_reputation(db)
    await refresh_hidden(db)

    # Pull every prediction the engine has computed for `date_str` —
    # dual-key (today/tomorrow) lookup matches the shock-games pattern.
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

    # Iter 145ah — fallback to db.daily_archive when prediction_cache
    # has rotated out (caches only keep today/tomorrow; rebuilding a
    # historical slate previously yielded 0 picks).  daily_archive
    # holds full prediction snapshots per day with same market schema.
    if not raw:
        arch = await db.daily_archive.find_one(
            {"date": date_str}, {"_id": 0, "predictions": 1}
        )
        # If multiple snapshots exist for the date, pick the richest.
        if not arch or not (arch.get("predictions") or []):
            best = None
            best_n = -1
            async for d in db.daily_archive.find(
                {"date": date_str}, {"_id": 0, "predictions": 1}
            ):
                n = len(d.get("predictions") or [])
                if n > best_n:
                    best_n = n
                    best = d
            arch = best
        for ap in (arch or {}).get("predictions") or []:
            fid = ap.get("fixture_id")
            if not fid or fid in seen_fids:
                continue
            kickoff = ap.get("kickoff")
            if not _is_kickoff_on_date(kickoff, date_str):
                continue
            if not include_past_kickoffs and not _is_upcoming(kickoff):
                continue
            # Normalise daily_archive's flat shape into the prediction_
            # cache shape the loop below expects.
            normalised = {
                "match": {
                    "fixture_id": fid,
                    "id": ap.get("match_id") or fid,
                    "date": kickoff,
                    "home_team": {"name": ap.get("home_team"), "logo": ap.get("home_logo")},
                    "away_team": {"name": ap.get("away_team"), "logo": ap.get("away_logo")},
                    "league": {
                        "name": ap.get("league_name"),
                        "country": ap.get("league_country"),
                    },
                },
                "top_predictions": ap.get("markets") or [],
            }
            seen_fids.add(fid)
            raw.append(normalised)

    # Iter 145br — Final fallback: hydrate from `db.predictions` joined
    # with `db.matches`.  Schedule's `weekly_predictor` pre-compiles
    # every fixture in the next 7 days into `db.predictions` (one doc
    # per fixture with the full `markets` list), so the HT week
    # compiler can borrow the same data for any future day that the
    # 2-day prediction_cache hasn't reached yet.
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
                normalised = {
                    "match": {
                        "fixture_id": fid,
                        "id": m.get("id") or fid,
                        "date": kickoff,
                        "home_team": m.get("home_team") or {},
                        "away_team": m.get("away_team") or {},
                        "league": m.get("league") or {},
                    },
                    "top_predictions": pred.get("markets") or pred.get("top_predictions") or [],
                }
                seen_fids.add(fid)
                raw.append(normalised)

    # For every fixture, pick its highest-conviction HT market (one per
    # fixture max — keeps the slate balanced).
    # Iter 275j — Betway-only league gate (same rule as x5 / Top 20 /
    # Easy Wins / Slips / Digest).  Applied at the start of the loop so
    # scoring, ranking and admission logic downstream is untouched.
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
        ht_candidates = []
        for mk in markets:
            mt = mk.get("market_type") or mk.get("market") or ""
            pr = mk.get("prediction") or mk.get("pick") or ""
            if not _is_ht_market(mt, pr) or is_hidden(mt, pr):
                continue
            conf = mk.get("confidence")
            if conf is None or conf < MIN_BASE_CONFIDENCE:
                continue
            ht_candidates.append(mk)
        if not ht_candidates:
            continue

        # Score each candidate market for this fixture.
        # Iter 145af — Use the SAME math the rest of the platform uses
        # for ranking predictions: the model's own bivariate-Poisson +
        # ELO confidence (from prediction_cache, populated by
        # advanced_prediction_engine.py) is the ONLY thing that picks
        # the slate.  Reputation analytics are surfaced as intel notes
        # so the user can see WHY the pick is convincing, but they no
        # longer modify the score — that would diverge from the
        # platform algorithm.
        league = m.get("league") or {}
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        best = None
        for mk in ht_candidates:
            mt = mk.get("market_type") or mk.get("market") or ""
            pr = mk.get("prediction") or mk.get("pick") or ""
            base_conf = float(mk.get("confidence") or 0.0)

            # Surface reputation reasoning to the UI but DON'T let it
            # alter the rank — these are observational notes, not score
            # modifiers.
            _, la_reason = league_alignment(mt, pr, ht_rep, league.get("id"))
            _, ta_reason = team_alignment(mt, pr, ht_rep, home.get("id"), away.get("id"))

            edge = mk.get("edge")
            if not isinstance(edge, (int, float)):
                edge = 0.0
            # Composite score matches the rest-of-platform ranking:
            # confidence is the dominant signal, with a modest edge
            # boost so two equal-confidence picks tilt toward the one
            # with more value vs the market line.
            score = base_conf + (0.6 * float(edge))
            cand = {
                "market": mt,
                "market_short": _classify_market(mt, pr),
                "prediction": pr,
                "base_confidence": round(base_conf, 1),
                # Kept for backward-compat with the existing UI badge —
                # equal to base_confidence now that we no longer scale
                # by reputation.
                "adjusted_confidence": round(base_conf, 1),
                "league_factor": 1.0,
                "team_factor": 1.0,
                "edge": round(float(edge), 1),
                "intel_notes": [n for n in (la_reason, ta_reason) if n],
                "score": round(score, 2),
                "rationale": mk.get("rationale"),
            }
            if best is None or cand["score"] > best["score"]:
                best = cand

        if not best:
            continue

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
            "home_team": {"id": home.get("id"), "name": home.get("name") or m.get("home_team_name"), "logo": home.get("logo")},
            "away_team": {"id": away.get("id"), "name": away.get("name") or m.get("away_team_name"), "logo": away.get("logo")},
            "pick": best,
        })

    # Rank and truncate.
    picks.sort(key=lambda p: -(p["pick"]["score"]))
    picks = picks[:TOP_N]

    # Iter 145ah — preserve settlement state from the prior compile so
    # rebuilding a slate (e.g. admin regenerate, historical backfill)
    # doesn't blow away outcome/actual_ht for picks that survived the
    # re-rank.  Only carry over outcomes for fixtures still in the new
    # slate.
    prior = await db.halftime_betslip_daily.find_one(
        {"date": date_str}, {"_id": 0, "picks": 1, "summary": 1, "settled": 1}
    )
    prior_by_fid: Dict[Any, Dict[str, Any]] = {}
    for pp in (prior or {}).get("picks") or []:
        prior_by_fid[pp.get("fixture_id")] = pp
    for p in picks:
        ppick = prior_by_fid.get(p["fixture_id"]) or {}
        if ppick.get("outcome") and ppick["outcome"] != "pending":
            p["outcome"] = ppick["outcome"]
        if ppick.get("actual_ht"):
            p["actual_ht"] = ppick["actual_ht"]

    # Recompute summary from carried-over outcomes (settle cron will
    # overwrite this on its next pass anyway).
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
            "hit_rate": round(100.0 * hit / graded, 1) if graded else None,
        }

    doc = {
        "date": date_str,
        "picks": picks,
        "n_picks": len(picks),
        "n_candidates": len(raw),
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "settled": bool(summary and summary["pending"] == 0),
        "summary": summary,
    }
    await db.halftime_betslip_daily.update_one(
        {"date": date_str}, {"$set": doc}, upsert=True,
    )
    logger.info(
        "[ht-slip] %s: compiled %d picks from %d candidates (top score=%s)",
        date_str, len(picks), len(raw),
        picks[0]["pick"]["score"] if picks else 0,
    )
    return doc


async def get_halftime_betslip_for_date(db, date_str: Optional[str] = None) -> Dict[str, Any]:
    """Read or lazy-build the daily HT betslip.

    Iter 145aa — also opportunistically settle the slate when:
    - It exists,
    - It has at least one pending pick, AND
    - The date is today or yesterday (UTC).
    Ensures the user never sees a stale PENDING badge once the fixture
    has finished and ht_home/ht_away have landed in `db.matches`,
    even between scheduled settle-cron ticks.
    """
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.halftime_betslip_daily.find_one({"date": date_str}, {"_id": 0})
    if not doc:
        doc = await compile_halftime_betslip(db, date_str)
    # Opportunistic re-settle.
    summary = (doc or {}).get("summary") or {}
    n_pending = int(summary.get("pending") or 0)
    has_picks = bool((doc or {}).get("picks"))
    if has_picks and (n_pending > 0 or not doc.get("settled")):
        try:
            today_utc = datetime.now(timezone.utc).date()
            target_date = datetime.fromisoformat(date_str).date()
            if (today_utc - target_date).days in (0, 1):
                await settle_halftime_betslip_for_date(db, date_str)
                # Re-read the freshly graded doc.
                doc = await db.halftime_betslip_daily.find_one({"date": date_str}, {"_id": 0})
        except Exception as e:
            logger.debug("[ht-slip] opportunistic settle failed for %s: %s", date_str, e)
    return doc


async def compile_halftime_betslip_week(db, days: int = 7) -> List[Dict[str, Any]]:
    """Pre-compile today + the next `days-1` UTC days so the UI can
    jump between days instantly without paying the lazy-compile latency
    on every selection.

    Iter 145br — Use `include_past_kickoffs=None` (auto-mode) so today's
    already-kicked-off picks are preserved (auto keeps history for
    target<=today).  Future days are still pristine since no kickoff has
    happened yet."""
    today_utc = datetime.now(timezone.utc).date()
    out: List[Dict[str, Any]] = []
    for delta in range(0, max(1, int(days))):
        d = (today_utc + timedelta(days=delta)).isoformat()
        doc = await compile_halftime_betslip(db, d, include_past_kickoffs=None)
        out.append({
            "date": d,
            "n_picks": doc.get("n_picks", 0),
            "summary": doc.get("summary"),
            "settled": doc.get("settled", False),
        })
    return out


async def compile_week_best_picks(
    db,
    week_start: Optional[str] = None,
    top_per_day: int = 5,
) -> Dict[str, Any]:
    """Iter 145bs — Week's Best slate: top-N picks per day, Mon→Sun.

    For each of the seven UTC days in the week containing or starting at
    `week_start`, pulls the compiled `halftime_betslip_daily` slate,
    takes the highest-`score` picks (already sorted by the compiler),
    and stitches them into a single grouped result.

    Args:
      `week_start`: optional ISO date (`YYYY-MM-DD`).  If omitted, the
        Monday of the current UTC week is used.
      `top_per_day`: how many picks to surface per day (default 5).

    Returns:
      {
        "week_start": "YYYY-MM-DD",         # Monday
        "week_end":   "YYYY-MM-DD",         # Sunday
        "top_per_day": int,
        "days": [
          {
            "date": "YYYY-MM-DD",
            "weekday": "Monday"...,
            "n_picks": int,                 # count returned for this day
            "summary": {hit, miss, pending, void, graded, hit_rate},
            "picks": [...],                 # top-N picks (with outcomes)
          }, ...
        ],
        "summary": {hit, miss, pending, void, graded, hit_rate, n_picks},
      }
    """
    today_utc = datetime.now(timezone.utc).date()
    # Resolve Monday of the target week.
    if week_start:
        try:
            anchor = datetime.fromisoformat(week_start).date()
        except Exception:
            anchor = today_utc
    else:
        anchor = today_utc
    monday = anchor - timedelta(days=anchor.weekday())  # weekday(): Mon=0
    sunday = monday + timedelta(days=6)
    top_per_day = max(1, min(int(top_per_day or 5), 25))

    day_dates = [(monday + timedelta(days=i)).isoformat() for i in range(7)]
    weekday_names = ["Monday", "Tuesday", "Wednesday", "Thursday",
                     "Friday", "Saturday", "Sunday"]

    # Pull every existing slate for the week in a single query.
    docs_by_date: Dict[str, Dict[str, Any]] = {}
    async for d in db.halftime_betslip_daily.find(
        {"date": {"$in": day_dates}}, {"_id": 0},
    ):
        docs_by_date[d["date"]] = d

    days_out: List[Dict[str, Any]] = []
    agg_hit = agg_miss = agg_void = agg_pending = 0
    for i, d in enumerate(day_dates):
        doc = docs_by_date.get(d)
        picks = (doc or {}).get("picks") or []
        # Iter 275m — Defensive Betway-only gate on the read path.  New
        # slates compiled after Iter 275j are already filtered, but old
        # cached slates may still hold non-Betway picks — strip them here
        # so Week at a Glance stays consistent.
        try:
            from betway_league_filter import is_league_betway_eligible
            picks = [
                p for p in picks
                if is_league_betway_eligible(
                    ((p.get("league") or {}).get("name")),
                    ((p.get("league") or {}).get("country")),
                )
            ]
        except Exception:
            pass
        # Picks are already sorted by score DESC at compile time.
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
        day_summary = {
            "hit": hit,
            "miss": miss,
            "void": void,
            "pending": pending,
            "graded": graded,
            "hit_rate": round((hit / graded * 100), 1) if graded else None,
        }
        days_out.append({
            "date": d,
            "weekday": weekday_names[i],
            "n_picks": len(top),
            "n_available": len(picks),
            "summary": day_summary,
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
            "hit": agg_hit,
            "miss": agg_miss,
            "void": agg_void,
            "pending": agg_pending,
            "graded": agg_graded,
            "hit_rate": round((agg_hit / agg_graded * 100), 1) if agg_graded else None,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


async def get_halftime_betslip_week(db, days: int = 7) -> Dict[str, Any]:
    """Return an N-day overview — used by the day-picker strip.

    Iter 145ah — the strip now includes YESTERDAY (UTC-1) so users can
    see the prior day's settled hit-rate without having to know a URL
    parameter.  Yesterday is the proof point — having it on-screen
    next to today is the strongest trust signal we can offer.

    For each day:
    - `n_picks`: real count if compiled, else 0.
    - `predictions_available`: True iff `predictions_today_<d>` OR
      `predictions_tomorrow_<d-1>` exists in `prediction_cache`.  Lets
      the UI distinguish "no fixtures yet" from "ready to compile".
    - `fixtures_scheduled`: count of fixtures in `db.matches` for that
      UTC date.  Gives the UI an honest "N matches scheduled" hint
      when picks aren't compiled yet.
    """
    today_utc = datetime.now(timezone.utc).date()
    overview: List[Dict[str, Any]] = []
    n = max(1, int(days))
    # Iter 275f — historical days on tap.
    # When callers ask for the classic short window (n ≤ 7) we keep
    # the day-picker UX: yesterday + today + next few days.
    # When they ask for a longer window (n > 7) they want the archived
    # hit-tracker, so tilt the window heavily backwards: last (n-2)
    # past days + today + tomorrow.  Prevents the historical wins
    # sitting in `db.halftime_betslip_daily` from being invisible.
    if n <= 7:
        offsets = [-1, 0] + list(range(1, n - 1)) if n >= 2 else [0]
    else:
        past = n - 2 if n > 2 else n - 1
        offsets = list(range(-past, 0)) + [0, 1]
    target_dates = [(today_utc + timedelta(days=delta)).isoformat() for delta in offsets]
    existing: Dict[str, Dict[str, Any]] = {}
    async for d in db.halftime_betslip_daily.find(
        {"date": {"$in": target_dates}},
        {"_id": 0, "date": 1, "n_picks": 1, "summary": 1, "settled": 1},
    ):
        existing[d["date"]] = d

    pred_keys = set(await db.prediction_cache.distinct("cache_key"))

    for d in target_dates:
        doc = existing.get(d) or {"date": d, "n_picks": 0, "summary": None, "settled": False}
        yest = (datetime.fromisoformat(d) - timedelta(days=1)).strftime("%Y-%m-%d")
        doc["predictions_available"] = (
            f"predictions_today_{d}" in pred_keys
            or f"predictions_tomorrow_{yest}" in pred_keys
        )
        doc["fixtures_scheduled"] = await db.matches.count_documents(
            {"date": {"$regex": f"^{d}"}}
        )
        # Iter 145an — lazy-compile any FUTURE day in the window that
        # has predictions_available but no compiled slip yet, so the
        # day-picker shows real counts without waiting for the 23:30
        # UTC precompile cron.  Past + today aren't lazy-compiled here
        # to avoid hot-path latency — they go through the dedicated
        # compile_halftime_betslip cron at 06:45 UTC.
        d_date = datetime.fromisoformat(d).date()
        if (
            d_date > today_utc
            and (doc.get("n_picks") or 0) == 0
            and doc["predictions_available"]
        ):
            try:
                fresh = await compile_halftime_betslip(db, d, include_past_kickoffs=False)
                doc["n_picks"] = fresh.get("n_picks", 0)
                doc["summary"] = fresh.get("summary")
                doc["settled"] = fresh.get("settled", False)
                doc["lazy_compiled"] = True
            except Exception as e:
                logger.debug("[ht-slip] lazy-compile %s failed: %s", d, e)
        overview.append(doc)
    return {"days": overview, "today": today_utc.isoformat()}


async def settle_halftime_betslip_for_date(db, date_str: str) -> Dict[str, Any]:
    """Grade every pick on the slate against the actual HT outcome.

    Reads `db.matches.ht_home / ht_away` (now persisted by fixtures_sync
    iter 145w) and writes outcome=hit|miss|pending to each pick, plus a
    daily `summary` block (hit_rate, hit, miss, pending).

    Iter 145an — when a pick's fixture is final (FT/AET/PEN/AWD) but
    its `ht_home`/`ht_away` are missing (or the fixture row itself is
    missing from `db.matches`), per-fixture re-fetches from API-Sports
    backfill the row so the grading never gets stuck on a data gap.
    """
    import os
    doc = await db.halftime_betslip_daily.find_one({"date": date_str}, {"_id": 0})
    if not doc:
        return {"updated": False, "reason": "no slip for date"}

    picks = doc.get("picks") or []
    fids = [p.get("fixture_id") for p in picks if p.get("fixture_id")]
    if not fids:
        return {"updated": False, "reason": "no fixtures on slip"}

    matches_by_fid: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "ht_home": 1, "ht_away": 1, "status": 1},
    ):
        matches_by_fid[m["fixture_id"]] = m

    # Iter 145an — backfill any fixture row that's missing OR finalized
    # but has a null HT score.  One per-fixture API-Sports call per gap.
    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    _FINAL_STATUSES = {"FT", "AET", "PEN", "AWD"}
    _POST_HT_STATUSES = {"HT", "2H", "BT", "P", "ET", "AET", "PEN", "FT", "AWD"}
    backfills_attempted = 0
    backfills_succeeded = 0
    if api_key:
        from fixtures_sync import _fetch_fixture_by_id
        for fid in fids:
            row = matches_by_fid.get(fid)
            status = ((row or {}).get("status") or "").upper()
            ht_h = (row or {}).get("ht_home")
            ht_a = (row or {}).get("ht_away")
            # Backfill conditions:
            #   * Row missing entirely, OR
            #   * Row is past 1st half but HT score is null.
            needs_backfill = (
                row is None
                or (status in _POST_HT_STATUSES and (ht_h is None or ht_a is None))
            )
            if not needs_backfill:
                continue
            backfills_attempted += 1
            try:
                fx = await _fetch_fixture_by_id(api_key, int(fid))
            except Exception as e:
                logger.debug("[ht-slip] fixture %s backfill error: %s", fid, e)
                continue
            if not fx:
                continue
            new_status = ((fx.get("fixture") or {}).get("status") or {}).get("short", "")
            goals = fx.get("goals") or {}
            ht = (fx.get("score") or {}).get("halftime") or {}
            update_doc = {
                "fixture_id": int(fid),
                "status": new_status,
                "goals_home": goals.get("home"),
                "goals_away": goals.get("away"),
                "ht_home": ht.get("home"),
                "ht_away": ht.get("away"),
            }
            # Preserve enough metadata so downstream reads don't crash.
            teams = fx.get("teams") or {}
            league = fx.get("league") or {}
            if row is None:
                update_doc.update({
                    "home_team": {
                        "id": (teams.get("home") or {}).get("id"),
                        "name": (teams.get("home") or {}).get("name"),
                    },
                    "away_team": {
                        "id": (teams.get("away") or {}).get("id"),
                        "name": (teams.get("away") or {}).get("name"),
                    },
                    "league": {
                        "id": league.get("id"),
                        "name": league.get("name"),
                        "country": league.get("country"),
                    },
                    "date": (fx.get("fixture") or {}).get("date"),
                })
            # Iter 145ay — `id` is a UUID string everywhere else in the
            # codebase; never write an int here or downstream Pydantic
            # validators (FixtureDTO.match_id: str) blow up.
            import uuid as _uuid
            await db.matches.update_one(
                {"fixture_id": int(fid)},
                {"$set": update_doc, "$setOnInsert": {"id": str(_uuid.uuid4())}},
                upsert=True,
            )
            matches_by_fid[int(fid)] = {
                **(row or {}),
                **update_doc,
            }
            backfills_succeeded += 1
    if backfills_attempted:
        logger.info(
            "[ht-slip] %s backfilled %d/%d gap fixtures from API-Sports",
            date_str, backfills_succeeded, backfills_attempted,
        )

    hits = misses = pendings = voids = 0
    now_utc = datetime.now(timezone.utc)
    for p in picks:
        fid = p.get("fixture_id")
        match = matches_by_fid.get(fid) or {}
        ht_h = match.get("ht_home")
        ht_a = match.get("ht_away")
        status = (match.get("status") or "").upper()
        # Iter 145an — "void" terminal outcome for unrecoverable picks.
        # A pick is void when its kickoff is >24h in the past AND
        # either (a) the fixture is in a no-grade terminal state
        # (POSTP/CANC/ABD/AWD with no HT) or (b) we still can't get a
        # HT score despite the API backfill above.  Voids aren't
        # counted in graded/hit-rate but they DO let the slate's
        # `settled=True` flag flip true so the UI stops badging it.
        ko_iso = p.get("kickoff") or ""
        ko_far_past = False
        try:
            if ko_iso:
                ko_dt = datetime.fromisoformat(ko_iso.replace("Z", "+00:00"))
                ko_far_past = (now_utc - ko_dt).total_seconds() > 24 * 3600
        except Exception:
            ko_far_past = False
        terminal_no_grade = status in ("POSTP", "CANC", "ABD", "INT", "WO", "SUSP")

        if ht_h is None or ht_a is None or status in ("", "NS", "TBD", "POSTP", "CANC", "1H"):
            if ko_far_past and (terminal_no_grade or ht_h is None or ht_a is None):
                # Iter 145ap — capture a human-friendly reason on the
                # pick so the UI can surface a "Why void?" tooltip
                # instead of silently dropping the pick.
                _VOID_REASONS = {
                    "POSTP": "Match postponed by league",
                    "CANC": "Match cancelled",
                    "ABD": "Match abandoned before HT",
                    "INT": "Match interrupted before HT",
                    "WO": "Awarded by walk-over — no HT played",
                    "SUSP": "Match suspended before HT",
                }
                if status in _VOID_REASONS:
                    reason = _VOID_REASONS[status]
                elif status == "":
                    reason = "No fixture data available from provider"
                else:
                    reason = "HT score unavailable from data provider"
                p["outcome"] = "void"
                p["void_reason"] = reason
                voids += 1
            else:
                p["outcome"] = "pending"
                # Clear any stale void_reason a prior pass may have set.
                p.pop("void_reason", None)
                pendings += 1
            continue
        # Match has gradable data — wipe any prior void_reason so a
        # late-arriving score correctly flips void → hit/miss.
        p.pop("void_reason", None)

        pk = p.get("pick") or {}
        mt_short = (pk.get("market_short") or "").upper()
        pr = (pk.get("prediction") or "").lower()
        ht_total = int(ht_h) + int(ht_a)
        result_won: Optional[bool] = None

        if mt_short == "HT BTTS":
            both = int(ht_h) >= 1 and int(ht_a) >= 1
            result_won = both if pr.startswith("yes") else (not both)
        elif mt_short == "HT O/U 0.5":
            result_won = (ht_total > 0) if pr.startswith("over") else (ht_total == 0)
        elif mt_short == "HT O/U 1.5":
            result_won = (ht_total > 1) if pr.startswith("over") else (ht_total <= 1)
        elif mt_short == "HT RESULT":
            if "home" in pr or pr == "1":
                result_won = int(ht_h) > int(ht_a)
            elif "away" in pr or pr == "2":
                result_won = int(ht_a) > int(ht_h)
            else:
                result_won = int(ht_h) == int(ht_a)

        if result_won is True:
            p["outcome"] = "hit"
            hits += 1
        elif result_won is False:
            p["outcome"] = "miss"
            misses += 1
        else:
            p["outcome"] = "pending"
            pendings += 1

        p["actual_ht"] = f"{ht_h}-{ht_a}"

    graded = hits + misses
    summary = {
        "hit": hits,
        "miss": misses,
        "pending": pendings,
        "void": voids,
        "graded": graded,
        "hit_rate": round(100.0 * hits / graded, 1) if graded else None,
    }
    settled = pendings == 0

    await db.halftime_betslip_daily.update_one(
        {"date": date_str},
        {"$set": {
            "picks": picks,
            "summary": summary,
            "settled": settled,
            "settled_at": datetime.now(timezone.utc).isoformat() if settled else None,
        }},
    )
    logger.info("[ht-slip] %s settled: hit=%d miss=%d pending=%d", date_str, hits, misses, pendings)

    # Iter 145av — Mirror every newly-settled pick into
    # `db.prediction_results` so accuracy-by-league + self-learning
    # calibration include HT-betslip outcomes. Idempotent.
    mirror_stats: Dict[str, Any] = {}
    try:
        from accuracy_mirror import mirror_ht_betslip_to_prediction_results
        mirror_stats = await mirror_ht_betslip_to_prediction_results(db, date_str)
    except Exception as e:
        logger.warning("[ht-slip] %s mirror to prediction_results failed: %s", date_str, e)

    return {
        "updated": True,
        "summary": summary,
        "settled": settled,
        "backfills": {"attempted": backfills_attempted, "succeeded": backfills_succeeded},
        "mirror": mirror_stats,
    }
