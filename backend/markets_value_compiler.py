"""
Iter 204d — Daily/weekly slate compilers for the Asian Handicap and
Goal Timing value engines.

Mirrors the proven `halftime_betslip_compiler` / `double_chance_compiler`
shape so the UI can reuse Day-strip / Week / Week-best surfaces.

For every fixture on `date_str`:

  1. Derive `λ_home` / `λ_away` from `predicted_score` (preferred) or
     fall back to `expected_goals` / 1X2 win-probabilities.
  2. Run the configured value engine (AH or Goal Timing).
  3. Pick a per-fixture "headline" play (AH: best fair-line by
     model-pricing; GT: most-likely market across HT + SH).
  4. Rank fixtures, take TOP_N (default 25), persist to a dated slate
     collection so subsequent requests are O(1).

This compiler intentionally does NOT score market edge — we don't have
synced bookmaker odds for every fixture.  The "headline" is the
engine's most confident analytical pick for that fixture; users still
get edge scoring on the per-fixture analyse pages by pasting odds.
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

TOP_N = 25
MIN_LAMBDA = 0.4
MAX_LAMBDA = 4.5


def _today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _is_kickoff_on_date(kickoff: Optional[str], date_str: str) -> bool:
    if not kickoff:
        return False
    return kickoff.startswith(date_str)


def _is_upcoming(kickoff: Optional[str]) -> bool:
    if not kickoff:
        return True
    try:
        ts = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
        return ts > datetime.now(timezone.utc) - timedelta(minutes=5)
    except Exception:
        return True


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _derive_lambdas(pred: Dict[str, Any], match: Dict[str, Any]
                    ) -> Optional[Tuple[float, float]]:
    """Best-effort λ_home / λ_away extraction.

    Priority:
      1. ``pred.model_info.lambda_home/lambda_away`` — already-computed
         Poisson rates from the master prediction engine.
      2. ``match.predicted_score`` or ``match.expected_goals``.
      3. ``pred.expected_goals_home/_away``.
      4. 1X2 fallback (league-average total split by win-prob ratio).
    """
    mi = (pred.get("model_info") or {}) if isinstance(pred, dict) else {}
    lh = _safe_float(mi.get("lambda_home"))
    la = _safe_float(mi.get("lambda_away"))
    # ``model_info`` occasionally carries blown-up rates from edge-case
    # priors (e.g. 8.79 for a thrashing) — clamp to a sensible band.
    if lh > 0 and la > 0:
        lh = max(MIN_LAMBDA, min(lh, MAX_LAMBDA))
        la = max(MIN_LAMBDA, min(la, MAX_LAMBDA))
        return lh, la
    src = match or {}
    eg = src.get("predicted_score") or src.get("expected_goals")
    if isinstance(eg, dict):
        lh = _safe_float(eg.get("home"))
        la = _safe_float(eg.get("away"))
        if MIN_LAMBDA <= lh <= MAX_LAMBDA and MIN_LAMBDA <= la <= MAX_LAMBDA:
            return lh, la
    lh = _safe_float(pred.get("expected_goals_home"))
    la = _safe_float(pred.get("expected_goals_away"))
    if MIN_LAMBDA <= lh <= MAX_LAMBDA and MIN_LAMBDA <= la <= MAX_LAMBDA:
        return lh, la
    p_h = _safe_float(pred.get("p_home_win") or pred.get("home_win_prob"))
    p_a = _safe_float(pred.get("p_away_win") or pred.get("away_win_prob"))
    if p_h > 0 and p_a > 0:
        total = 2.6
        ratio = (p_h + 0.1) / (p_h + p_a + 0.2)
        return ratio * total, (1 - ratio) * total
    return None


async def _gather_fixtures(db, date_str: str, include_past: bool
                           ) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Return list of (prediction, match) tuples for `date_str` (UTC)."""
    try:
        yest = (datetime.fromisoformat(date_str) - timedelta(days=1)).strftime("%Y-%m-%d")
    except Exception:
        yest = date_str
    keys = [f"predictions_today_{date_str}", f"predictions_tomorrow_{yest}"]
    seen = set()
    out: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for k in keys:
        cache = await db.prediction_cache.find_one({"cache_key": k}, {"_id": 0, "predictions": 1})
        for p in (cache or {}).get("predictions") or []:
            m = p.get("match") or {}
            fid = m.get("fixture_id") or m.get("id")
            if not fid or fid in seen:
                continue
            kickoff = m.get("date") or m.get("kickoff")
            if not _is_kickoff_on_date(kickoff, date_str):
                continue
            if not include_past and not _is_upcoming(kickoff):
                continue
            seen.add(fid)
            out.append((p, m))
    if out:
        return out
    # Fallback: db.predictions + db.matches.
    matches: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find({"date": {"$regex": f"^{date_str}"}}, {"_id": 0}):
        fid = m.get("fixture_id")
        if fid:
            matches[int(fid)] = m
    if not matches:
        return []
    async for pred in db.predictions.find({"fixture_id": {"$in": list(matches.keys())}}, {"_id": 0}):
        fid = int(pred["fixture_id"])
        if fid in seen:
            continue
        m = matches.get(fid) or {}
        kickoff = m.get("date")
        if not _is_kickoff_on_date(kickoff, date_str):
            continue
        if not include_past and not _is_upcoming(kickoff):
            continue
        seen.add(fid)
        out.append((pred, m))
    return out


def _league_block(match: Dict[str, Any]) -> Dict[str, Any]:
    lg = match.get("league") or {}
    return {"id": lg.get("id"), "name": lg.get("name"),
            "country": lg.get("country"), "logo": lg.get("logo"), "flag": lg.get("flag")}


def _team_block(match: Dict[str, Any], side: str) -> Dict[str, Any]:
    t = (match.get(f"{side}_team") or {}) if isinstance(match.get(f"{side}_team"), dict) else {}
    return {"id": t.get("id"), "name": t.get("name"), "logo": t.get("logo")}


# ── Slate-level analytical tier / confidence (Iter 204d.2) ──────────────
#
# The per-fixture value engines correctly return ``risk_tier="NO BET"`` and
# heavily-damped confidence whenever no market odds are supplied — they're
# *value* engines, and without odds you can't price an edge.
#
# The daily slate, however, is computed in batch with no synced odds (by
# design — we don't have a bookmaker feed for every league we cover).
# In that context, the user wants a ranking by **analytical strength**:
# how decisive is the goal-difference signal, how confident is the
# headline pick.  These helpers recompute confidence + tier from the
# headline's signal magnitude so the slate UI surfaces meaningful tiers
# (A+/A/B+/B/C) instead of universal "NO BET".

def _ah_slate_confidence(xgd: float, headline_cover: Optional[float],
                         lambda_home: Optional[float] = None,
                         lambda_away: Optional[float] = None) -> float:
    """Model-only confidence (0–100) for an AH slate pick.

    Combines |xGD| magnitude (signal strength) with how far the headline
    cover probability sits above coin-flip.  λ clamped to the
    [MIN_LAMBDA, MAX_LAMBDA] boundary lowers confidence because clamped
    rates usually reflect missing-data fallbacks, not true blowouts.
    """
    abs_g = abs(xgd)
    # Reward the sweet-spot |xGD| 0.7–2.5; flatten extreme values that
    # are usually clamp artefacts (e.g. λ_h=4.5 vs λ_a=0.4 → xGD=4.1).
    if abs_g <= 2.5:
        sig = min(35.0, abs_g * 18.0)
    else:
        sig = max(15.0, 35.0 - (abs_g - 2.5) * 8.0)
    cov = 0.0
    if headline_cover is not None:
        cov = min(15.0, max(0.0, (headline_cover - 0.50) * 100.0))
    base = 50.0 + sig + cov
    # λ-clamp penalty — both rates hugging a boundary ⇒ unreliable.
    if lambda_home is not None and lambda_away is not None:
        at_floor = lambda_home <= MIN_LAMBDA + 0.05 or lambda_away <= MIN_LAMBDA + 0.05
        at_cap   = lambda_home >= MAX_LAMBDA - 0.10 or lambda_away >= MAX_LAMBDA - 0.10
        if at_floor and at_cap:
            base -= 12.0
    return round(min(95.0, max(35.0, base)), 1)


def _ah_slate_tier(xgd: float, headline_cover: Optional[float],
                   lambda_home: Optional[float] = None,
                   lambda_away: Optional[float] = None) -> str:
    """Analytical tier for AH slate picks (no market odds context).

    The tier reflects how decisive the goal-difference signal is, with
    a penalty when both Poisson rates sit at the clamp boundary
    (unreliable fallback).
    """
    abs_g = abs(xgd)
    clamp_artefact = False
    if lambda_home is not None and lambda_away is not None:
        at_floor = lambda_home <= MIN_LAMBDA + 0.05 or lambda_away <= MIN_LAMBDA + 0.05
        at_cap   = lambda_home >= MAX_LAMBDA - 0.10 or lambda_away >= MAX_LAMBDA - 0.10
        clamp_artefact = at_floor and at_cap

    if clamp_artefact and abs_g >= 3.0:
        # Mismatched fixtures hitting both clamps — almost certainly a
        # data gap, not a genuine 4-goal favourite.  Demote to C.
        return "C"
    if abs_g >= 1.5:
        return "A+"
    if abs_g >= 1.0:
        return "A"
    if abs_g >= 0.7:
        return "B+"
    if abs_g >= 0.4:
        return "B"
    if abs_g >= 0.2:
        return "C"
    return "NO BET"


def _gt_slate_confidence(fair_prob: Optional[float],
                         quarter_sharpness: float) -> float:
    """Model-only confidence (0–100) for a Goal Timing slate pick.

    Combines headline fair-probability lift above 50% with how sharply
    one quarter dominates the timing distribution.  The fp bonus is
    intentionally linear up to the high end so fp=0.85 and fp=0.92
    yield visibly different confidences.
    """
    fp_bonus = 0.0
    if fair_prob is not None:
        fp_bonus = min(42.0, max(0.0, (fair_prob - 0.50) * 100.0))
    sharp_bonus = min(8.0, quarter_sharpness * 25.0)
    return round(min(95.0, max(35.0, 50.0 + fp_bonus + sharp_bonus)), 1)


def _gt_slate_tier(fair_prob: Optional[float]) -> str:
    if fair_prob is None:
        return "NO BET"
    if fair_prob >= 0.88:
        return "A+"
    if fair_prob >= 0.80:
        return "A"
    if fair_prob >= 0.72:
        return "B+"
    if fair_prob >= 0.64:
        return "B"
    if fair_prob >= 0.55:
        return "C"
    return "NO BET"


def _quarter_sharpness(quarter_probs: Dict[str, float]) -> float:
    """Entropy-derived sharpness in [0, 1] for the GT quarter distribution.

    1.0 ⇒ one quarter dominates (perfectly sharp); 0.0 ⇒ flat.
    """
    vals = [v / 100.0 for v in (quarter_probs or {}).values() if v > 0]
    if not vals:
        return 0.0
    s = sum(vals)
    if s <= 0:
        return 0.0
    vals = [v / s for v in vals]
    entropy = -sum(v * math.log(v) for v in vals)
    max_entropy = math.log(len(vals))
    if max_entropy <= 0:
        return 0.0
    return max(0.0, min(1.0, 1.0 - entropy / max_entropy))


# ── Asian Handicap daily slate ──────────────────────────────────────────

async def compile_ah_daily(db, date_str: Optional[str] = None,
                           *, include_past_kickoffs: Optional[bool] = None
                           ) -> Dict[str, Any]:
    from asian_handicap_value_engine import AsianHandicapValueEngine
    date_str = date_str or _today_str()
    if include_past_kickoffs is None:
        try:
            target = datetime.fromisoformat(date_str).date()
            today = datetime.now(timezone.utc).date()
            include_past_kickoffs = target <= today
        except Exception:
            include_past_kickoffs = False

    # Iter 204e — Read self-calibrated thresholds (defaults if unset).
    all_thresholds = await _load_thresholds(db)
    global_ah = all_thresholds["ah"]
    per_league_ah = all_thresholds["ah_by_league"]

    fixtures = await _gather_fixtures(db, date_str, include_past_kickoffs)
    if not fixtures:
        doc = {"date": date_str, "n_picks": 0, "picks": [], "summary": None,
               "compiled_at": datetime.now(timezone.utc).isoformat(),
               "engine_version": "ah-value-v1.0.0"}
        await db.ah_daily_slate.update_one({"date": date_str}, {"$set": doc}, upsert=True)
        return doc

    engine = AsianHandicapValueEngine(mc_iterations=1500)
    picks: List[Dict[str, Any]] = []
    for pred, match in fixtures:
        lam = _derive_lambdas(pred, match)
        if not lam:
            continue
        lh, la = lam
        try:
            a = engine.analyse(
                home_team=(match.get("home_team") or {}).get("name", "Home") if isinstance(match.get("home_team"), dict) else str(match.get("home_team") or "Home"),
                away_team=(match.get("away_team") or {}).get("name", "Away") if isinstance(match.get("away_team"), dict) else str(match.get("away_team") or "Away"),
                league=(match.get("league") or {}).get("name", "Unknown") if isinstance(match.get("league"), dict) else str(match.get("league") or "Unknown"),
                lambda_home=lh, lambda_away=la,
            )
        except Exception as e:
            logger.debug(f"AH compile skip {match.get('fixture_id')}: {e}")
            continue

        # Headline play — fair line that sits closest to a 0.55 cover
        # probability for the favoured side (best balance of value +
        # signal strength).  Skip "0.0" lines for non-trivial favourites.
        headline_side = "home" if a.expected_goal_difference > 0 else "away"
        candidates = [e for e in a.line_evaluations
                      if e.side == headline_side and 0.50 <= e.cover_probability <= 0.62]
        candidates.sort(key=lambda e: abs(e.cover_probability - 0.55))
        headline = candidates[0] if candidates else None

        # Slate-level (model-only) confidence / tier — the value engine
        # returns "NO BET" + damped confidence because no odds were
        # supplied; for the batch slate we want analytical signal
        # strength instead (see _ah_slate_tier docstring).
        headline_cover = headline.cover_probability if headline else None
        slate_conf = _ah_slate_confidence(a.expected_goal_difference, headline_cover,
                                          lambda_home=lh, lambda_away=la)
        # Iter 204f — per-league threshold resolution: a league with its
        # own tuned thresholds takes precedence over the global block.
        league_block = _league_block(match)
        league_name = (league_block or {}).get("name")
        thresholds = _effective_thresholds(global_ah, per_league_ah, league_name)
        # Use resolved (per-league or global) thresholds.
        clamp_artefact = (
            lh <= MIN_LAMBDA + 0.05 or la <= MIN_LAMBDA + 0.05
        ) and (
            lh >= MAX_LAMBDA - 0.10 or la >= MAX_LAMBDA - 0.10
        )
        slate_tier = _ah_tier_from_thresholds(
            a.expected_goal_difference, thresholds, clamp_artefact,
        )

        score = abs(a.expected_goal_difference) * 30 + slate_conf
        picks.append({
            "fixture_id": match.get("fixture_id") or match.get("id"),
            "kickoff": match.get("date") or match.get("kickoff"),
            "league": league_block,
            "home_team": _team_block(match, "home"),
            "away_team": _team_block(match, "away"),
            "lambda_home": a.lambda_home,
            "lambda_away": a.lambda_away,
            "expected_goal_difference": a.expected_goal_difference,
            "most_likely_margin": a.most_likely_margin,
            "fair_handicap_line": a.fair_handicap_line,
            "headline_pick": {
                "line": headline.line if headline else a.fair_handicap_line,
                "side": headline.side if headline else headline_side,
                "cover_probability": headline.cover_probability if headline else None,
                "fair_odds": headline.fair_odds if headline else None,
            } if headline or a.fair_handicap_line is not None else None,
            "confidence_pct": slate_conf,
            "risk_tier": slate_tier,
            "score": round(score, 2),
        })

    picks.sort(key=lambda p: -p["score"])
    picks = picks[:TOP_N]
    doc = {
        "date": date_str,
        "n_picks": len(picks),
        "picks": picks,
        "summary": None,                       # auto-grading TBD (Iter 204e).
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "engine_version": "ah-value-v1.0.0",
    }
    await db.ah_daily_slate.update_one({"date": date_str}, {"$set": doc}, upsert=True)
    return doc


async def get_ah_week(db, days: int = 7) -> Dict[str, Any]:
    today = datetime.now(timezone.utc).date()
    out: List[Dict[str, Any]] = []
    for delta in range(max(1, days)):
        d = (today + timedelta(days=delta)).isoformat()
        doc = await db.ah_daily_slate.find_one({"date": d}, {"_id": 0})
        if not doc:
            doc = await compile_ah_daily(db, d, include_past_kickoffs=None)
        out.append({"date": d, "n_picks": doc.get("n_picks", 0)})
    return {"days": out, "total_days": len(out)}


# ── Cache-first slate accessors (Iter 204d — idempotency fix) ───────────

# Re-compile today's slate if the cache is older than this many seconds —
# keeps the data fresh as new model predictions land throughout the day
# while still serving back-to-back requests from cache in O(1).
_TODAY_TTL_SECONDS = 3600  # 1 hour


def _cache_is_fresh_for_today(doc: Dict[str, Any]) -> bool:
    """True iff the cached slate's `compiled_at` is younger than the TTL."""
    raw = doc.get("compiled_at")
    if not raw:
        return False
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:
        return False
    age = (datetime.now(timezone.utc) - ts).total_seconds()
    return age < _TODAY_TTL_SECONDS


async def get_ah_daily(db, date_str: Optional[str] = None,
                       *, force: bool = False) -> Dict[str, Any]:
    """Read-through accessor for the AH daily slate.

    Past / future dates are served from the cached collection whenever
    available; today is served from cache for up to ``_TODAY_TTL_SECONDS``.
    Pass ``force=True`` to bypass the cache and recompile.

    Iter 204f — Settled outcomes from the lifetime ledger are overlaid
    on every read so HIT / MISS chips survive any cache TTL recompile.
    """
    date_str = date_str or _today_str()
    doc: Optional[Dict[str, Any]] = None
    if not force:
        cached = await db.ah_daily_slate.find_one({"date": date_str}, {"_id": 0})
        if cached:
            if date_str != _today_str() or _cache_is_fresh_for_today(cached):
                doc = cached
    if doc is None:
        doc = await compile_ah_daily(db, date_str)
    return await _overlay_ah_outcomes(db, doc, date_str)


async def get_goal_timing_daily(db, date_str: Optional[str] = None,
                                *, force: bool = False) -> Dict[str, Any]:
    """Read-through accessor for the Goal Timing daily slate (see get_ah_daily)."""
    date_str = date_str or _today_str()
    doc: Optional[Dict[str, Any]] = None
    if not force:
        cached = await db.goal_timing_daily_slate.find_one({"date": date_str}, {"_id": 0})
        if cached:
            if date_str != _today_str() or _cache_is_fresh_for_today(cached):
                doc = cached
    if doc is None:
        doc = await compile_goal_timing_daily(db, date_str)
    return await _overlay_gt_outcomes(db, doc, date_str)


# ── Outcome overlay (Iter 204f) ─────────────────────────────────────────

async def _overlay_ah_outcomes(db, doc: Dict[str, Any], date_str: str) -> Dict[str, Any]:
    """Merge settled outcomes from ``ah_slate_hits`` onto the slate
    response.  The lifetime ledger is the source of truth — slate
    recompiles wipe in-pick outcomes, but the ledger persists, so we
    re-hydrate the response on every read.

    Also recomputes ``settlement_summary`` and ``settled`` flags."""
    picks = doc.get("picks") or []
    if not picks:
        return doc
    fids = [p.get("fixture_id") for p in picks if p.get("fixture_id")]
    hits: Dict[int, Dict[str, Any]] = {}
    async for h in db[AH_HITS_COL].find(
        {"date": date_str, "fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "outcome": 1,
         "actual_home_goals": 1, "actual_away_goals": 1},
    ):
        hits[h["fixture_id"]] = h

    hit_w = miss_w = void_w = 0.0
    n_pending = 0
    for p in picks:
        h = hits.get(p.get("fixture_id"))
        if h:
            p["outcome"] = h.get("outcome") or p.get("outcome") or "pending"
            if "actual_home_goals" in h and "actual_away_goals" in h:
                p["actual_score"] = f"{h['actual_home_goals']}-{h['actual_away_goals']}"
        bucket = p.get("outcome") or "pending"
        if bucket == "pending":
            n_pending += 1
            continue
        hw, mw, vw = _outcome_weight(bucket)
        hit_w += hw
        miss_w += mw
        void_w += vw

    graded_units = hit_w + miss_w
    summary = {
        "hit": round(hit_w, 2),
        "miss": round(miss_w, 2),
        "void": round(void_w, 2),
        "pending": n_pending,
        "graded": round(graded_units, 2),
        "hit_rate": round(hit_w * 100.0 / graded_units, 1) if graded_units > 0 else None,
    }
    doc["picks"] = picks
    doc["settlement_summary"] = summary
    doc["settled"] = n_pending == 0 and any(p.get("outcome") not in (None, "pending") for p in picks)
    return doc


async def _overlay_gt_outcomes(db, doc: Dict[str, Any], date_str: str) -> Dict[str, Any]:
    picks = doc.get("picks") or []
    if not picks:
        return doc
    fids = [p.get("fixture_id") for p in picks if p.get("fixture_id")]
    hits: Dict[int, Dict[str, Any]] = {}
    async for h in db[GT_HITS_COL].find(
        {"date": date_str, "fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "outcome": 1,
         "actual_home_goals": 1, "actual_away_goals": 1},
    ):
        hits[h["fixture_id"]] = h

    hit_n = miss_n = void_n = 0
    n_pending = 0
    for p in picks:
        h = hits.get(p.get("fixture_id"))
        if h:
            p["outcome"] = h.get("outcome") or p.get("outcome") or "pending"
            if "actual_home_goals" in h and "actual_away_goals" in h:
                p["actual_score"] = f"{h['actual_home_goals']}-{h['actual_away_goals']}"
        outcome = p.get("outcome") or "pending"
        if outcome == "pending":
            n_pending += 1
        elif outcome == "hit":
            hit_n += 1
        elif outcome == "miss":
            miss_n += 1
        else:
            void_n += 1

    graded = hit_n + miss_n
    summary = {
        "hit": hit_n, "miss": miss_n, "void": void_n,
        "pending": n_pending, "graded": graded,
        "hit_rate": round(hit_n * 100.0 / graded, 1) if graded > 0 else None,
    }
    doc["picks"] = picks
    doc["settlement_summary"] = summary
    doc["settled"] = n_pending == 0 and any(p.get("outcome") not in (None, "pending") for p in picks)
    return doc


# ── Goal Timing daily slate ─────────────────────────────────────────────

async def compile_goal_timing_daily(db, date_str: Optional[str] = None,
                                    *, include_past_kickoffs: Optional[bool] = None
                                    ) -> Dict[str, Any]:
    from goal_timing_engine import GoalTimingEngine
    date_str = date_str or _today_str()
    if include_past_kickoffs is None:
        try:
            target = datetime.fromisoformat(date_str).date()
            today = datetime.now(timezone.utc).date()
            include_past_kickoffs = target <= today
        except Exception:
            include_past_kickoffs = False

    # Iter 204e — Read self-calibrated thresholds (defaults if unset).
    all_thresholds = await _load_thresholds(db)
    global_gt = all_thresholds["gt"]
    per_league_gt = all_thresholds["gt_by_league"]

    fixtures = await _gather_fixtures(db, date_str, include_past_kickoffs)
    if not fixtures:
        doc = {"date": date_str, "n_picks": 0, "picks": [], "summary": None,
               "compiled_at": datetime.now(timezone.utc).isoformat(),
               "engine_version": "goal-timing-v1.0.0"}
        await db.goal_timing_daily_slate.update_one(
            {"date": date_str}, {"$set": doc}, upsert=True)
        return doc

    engine = GoalTimingEngine(mc_iterations=1500)
    picks: List[Dict[str, Any]] = []
    for pred, match in fixtures:
        lam = _derive_lambdas(pred, match)
        if not lam:
            continue
        lh, la = lam
        try:
            a = engine.analyse(
                home_team=(match.get("home_team") or {}).get("name", "Home") if isinstance(match.get("home_team"), dict) else str(match.get("home_team") or "Home"),
                away_team=(match.get("away_team") or {}).get("name", "Away") if isinstance(match.get("away_team"), dict) else str(match.get("away_team") or "Away"),
                league=(match.get("league") or {}).get("name", "Unknown") if isinstance(match.get("league"), dict) else str(match.get("league") or "Unknown"),
                lambda_home=lh, lambda_away=la,
            )
        except Exception as e:
            logger.debug(f"GT compile skip {match.get('fixture_id')}: {e}")
            continue

        # Headline: highest-probability HT or SH market that isn't
        # tautological — viable band lifted to 0.92 so we surface a wider
        # spread of fair probabilities (avoids every pick landing in the
        # 0.80-0.85 "Over 0.5 SH" plateau).  Tier thresholds below then
        # promote only the genuinely sharp signals to A+.
        all_markets = a.ht_markets + a.sh_markets
        viable = [m for m in all_markets if 0.55 <= m.fair_probability <= 0.92]
        viable.sort(key=lambda m: -m.fair_probability)
        headline = viable[0] if viable else None

        # Slate-level (model-only) confidence / tier (Iter 204d.2) — see
        # _gt_slate_tier docstring; the value engine returns "NO BET"
        # without odds, but the slate ranks by analytical strength.
        headline_fp = headline.fair_probability if headline else None
        sharpness = _quarter_sharpness(a.quarter_probabilities)
        slate_conf = _gt_slate_confidence(headline_fp, sharpness)
        # Iter 204f — per-league threshold resolution.
        league_block_gt = _league_block(match)
        league_name_gt = (league_block_gt or {}).get("name")
        thresholds = _effective_thresholds(global_gt, per_league_gt, league_name_gt)
        slate_tier = _gt_tier_from_thresholds(headline_fp, thresholds)

        # Score: pick-quality + quarter-distribution sharpness.
        score = (headline.fair_probability * 80 if headline else 30) + slate_conf * 0.4
        picks.append({
            "fixture_id": match.get("fixture_id") or match.get("id"),
            "kickoff": match.get("date") or match.get("kickoff"),
            "league": league_block_gt,
            "home_team": _team_block(match, "home"),
            "away_team": _team_block(match, "away"),
            "lambda_home": a.lambda_home,
            "lambda_away": a.lambda_away,
            "first_half_expected_goals": a.first_half_expected_goals,
            "second_half_expected_goals": a.second_half_expected_goals,
            "most_dangerous_quarter": a.quarter_ranking[0] if a.quarter_ranking else None,
            "highest_scoring_half": a.highest_scoring_half,
            "headline_pick": {
                "market": headline.market, "selection": headline.selection,
                "fair_probability": headline.fair_probability,
                "fair_odds": headline.fair_odds,
            } if headline else None,
            "confidence_pct": slate_conf,
            "risk_tier": slate_tier,
            "score": round(score, 2),
        })

    picks.sort(key=lambda p: -p["score"])
    picks = picks[:TOP_N]
    doc = {
        "date": date_str,
        "n_picks": len(picks),
        "picks": picks,
        "summary": None,
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "engine_version": "goal-timing-v1.0.0",
    }
    await db.goal_timing_daily_slate.update_one(
        {"date": date_str}, {"$set": doc}, upsert=True)
    return doc


async def get_goal_timing_week(db, days: int = 7) -> Dict[str, Any]:
    today = datetime.now(timezone.utc).date()
    out: List[Dict[str, Any]] = []
    for delta in range(max(1, days)):
        d = (today + timedelta(days=delta)).isoformat()
        doc = await db.goal_timing_daily_slate.find_one({"date": d}, {"_id": 0})
        if not doc:
            doc = await compile_goal_timing_daily(db, d, include_past_kickoffs=None)
        out.append({"date": d, "n_picks": doc.get("n_picks", 0)})
    return {"days": out, "total_days": len(out)}



# ── Iter 204e — Settlement + lifetime hit-tracking + self-calibration ────
#
# Each daily slate is auto-graded once its fixtures finish:
#
#   1. `settle_ah_slate_for_date(db, date_str)` walks `ah_daily_slate`
#      for the date, reads `db.matches.goals_home/away/status` per
#      pick, grades with `settle_ah_bet(...)`, and tags each pick with
#      `outcome` ∈ {hit, miss, half_won, half_lost, push, pending}.
#      Settled picks are also appended to `ah_slate_hits` for lifetime
#      stats, by-tier breakdowns, and tier recalibration.
#   2. Mirror for Goal Timing via `settle_goal_timing_slate_for_date`.
#
# Self-calibration:
#
#   `recalibrate_market_tiers(db, market, days=90)` reads the last
#   `days` of settled slate hits and computes realised hit rate per
#   tier.  When realised vs expected drift exceeds `±5pp` for ≥ 25
#   samples in that tier, we shift the tier threshold by `±0.02`
#   (AH |xGD|) or `±0.01` (GT fair_prob) until the next nightly run
#   refines it further.  Tuned thresholds persist on
#   `db.system_config._id="market_calibration_thresholds"` and are
#   read by the slate compilers on every recompile.

_FINAL_STATUSES = {"FT", "AET", "PEN", "AWD"}
# Iter 209e — match statuses that should void a pick rather than leave
# it stuck pending forever.  Without these the slate compiler would
# leave postponed/cancelled games as "pending" indefinitely.
_VOID_STATUSES = {"PST", "CANC", "ABD", "SUSP", "WO", "INT"}

AH_HITS_COL = "ah_slate_hits"
GT_HITS_COL = "goal_timing_slate_hits"
THRESHOLDS_DOC_ID = "market_calibration_thresholds"

# Expected hit rate per tier (the model's promise; calibration error =
# realised − expected).
TIER_EXPECTED_HIT_RATE = {
    "A+": 75.0,
    "A":  65.0,
    "B+": 58.0,
    "B":  52.0,
    "C":  48.0,
    "NO BET": 0.0,
}


# ── Threshold persistence ───────────────────────────────────────────────

_DEFAULT_AH_THRESHOLDS = {
    "ap_min_xgd": 1.50, "a_min_xgd": 1.00,
    "bp_min_xgd": 0.70, "b_min_xgd": 0.40, "c_min_xgd": 0.20,
}
_DEFAULT_GT_THRESHOLDS = {
    "ap_min_fp": 0.88, "a_min_fp": 0.80,
    "bp_min_fp": 0.72, "b_min_fp": 0.64, "c_min_fp": 0.55,
}


async def _load_thresholds(db) -> Dict[str, Any]:
    """Returns calibrated thresholds with per-league overrides.

    Shape:
        {
            "ah":           {<global AH thresholds>},
            "gt":           {<global GT thresholds>},
            "ah_by_league": {league_name: {<override>}, ...},
            "gt_by_league": {league_name: {<override>}, ...},
        }
    """
    doc = await db.system_config.find_one({"_id": THRESHOLDS_DOC_ID}, {"_id": 0}) or {}
    return {
        "ah": {**_DEFAULT_AH_THRESHOLDS, **(doc.get("ah") or {})},
        "gt": {**_DEFAULT_GT_THRESHOLDS, **(doc.get("gt") or {})},
        "ah_by_league": dict(doc.get("ah_by_league") or {}),
        "gt_by_league": dict(doc.get("gt_by_league") or {}),
    }


async def _save_thresholds(db, *,
                           ah: Dict[str, float], gt: Dict[str, float],
                           ah_by_league: Optional[Dict[str, Dict[str, float]]] = None,
                           gt_by_league: Optional[Dict[str, Dict[str, float]]] = None,
                           ) -> None:
    update: Dict[str, Any] = {
        "ah": ah, "gt": gt,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if ah_by_league is not None:
        update["ah_by_league"] = ah_by_league
    if gt_by_league is not None:
        update["gt_by_league"] = gt_by_league
    await db.system_config.update_one(
        {"_id": THRESHOLDS_DOC_ID},
        {"$set": update},
        upsert=True,
    )


def _effective_thresholds(global_block: Dict[str, float],
                          per_league: Dict[str, Dict[str, float]],
                          league_name: Optional[str]) -> Dict[str, float]:
    """Resolve thresholds for a single pick: per-league override
    layered on top of the global block."""
    if not league_name:
        return global_block
    override = per_league.get(league_name)
    if not override:
        return global_block
    return {**global_block, **override}


# ── Hit-outcome bucket ──────────────────────────────────────────────────

def _outcome_to_bucket(status: str) -> str:
    """Map AH-engine status to UI bucket.

    AH legs can split (half_won / half_lost / push).  For hit-rate maths
    we treat half_won as 0.5 hit + 0.5 push, half_lost as 0.5 miss +
    0.5 push, push as void.  The UI bucket flattens for chip rendering.
    """
    return {
        "won": "hit",
        "lost": "miss",
        "half_won": "half_won",
        "half_lost": "half_lost",
        "push": "push",
    }.get(status, "pending")


def _outcome_weight(bucket: str) -> Tuple[float, float, float]:
    """(hit_weight, miss_weight, void_weight) for hit-rate aggregation."""
    return {
        "hit":       (1.0, 0.0, 0.0),
        "miss":      (0.0, 1.0, 0.0),
        "half_won":  (0.5, 0.0, 0.5),
        "half_lost": (0.0, 0.5, 0.5),
        "push":      (0.0, 0.0, 1.0),
    }.get(bucket, (0.0, 0.0, 0.0))


# ── AH settlement ───────────────────────────────────────────────────────

async def settle_ah_slate_for_date(db, date_str: str) -> Dict[str, Any]:
    from asian_handicap_value_engine import settle_ah_bet
    doc = await db.ah_daily_slate.find_one({"date": date_str}, {"_id": 0})
    if not doc:
        return {"updated": False, "reason": "no slate for date"}
    picks = doc.get("picks") or []
    if not picks:
        return {"updated": False, "reason": "empty slate"}

    fids = [p.get("fixture_id") for p in picks if p.get("fixture_id")]
    matches: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "goals_home": 1, "goals_away": 1, "status": 1},
    ):
        matches[m["fixture_id"]] = m

    hit_w = miss_w = void_w = 0.0
    n_settled = 0
    n_pending = 0
    for p in picks:
        fid = p.get("fixture_id")
        m = matches.get(fid) or {}
        status = (m.get("status") or "").upper()
        gh = m.get("goals_home")
        ga = m.get("goals_away")
        # Iter 209e — collapse postponed/cancelled/abandoned to push so
        # they stop being "pending" forever.
        if status in _VOID_STATUSES:
            p["outcome"] = "push"
            p["actual_score"] = f"void ({status})"
            void_w += 1.0
            n_settled += 1
            continue
        if status not in _FINAL_STATUSES or gh is None or ga is None:
            if p.get("outcome") not in ("hit", "miss", "half_won", "half_lost", "push"):
                p["outcome"] = "pending"
                n_pending += 1
            else:
                # Already settled — accumulate.
                hw, mw, vw = _outcome_weight(p["outcome"])
                hit_w += hw
                miss_w += mw
                void_w += vw
                n_settled += 1
            continue
        if status == "AWD":
            p["outcome"] = "push"
            p["actual_score"] = f"{gh}-{ga} (awarded)"
            void_w += 1.0
            n_settled += 1
            continue
        hp = p.get("headline_pick") or {}
        line = hp.get("line")
        side = hp.get("side")
        if line is None or side not in ("home", "away"):
            p["outcome"] = "void"
            void_w += 1.0
            n_settled += 1
            continue
        try:
            res = settle_ah_bet(int(gh), int(ga), float(line), side)
        except Exception as e:
            logger.warning(f"AH settle skip fid={fid}: {e}")
            p["outcome"] = "void"
            void_w += 1.0
            n_settled += 1
            continue
        bucket = _outcome_to_bucket(res["status"])
        p["outcome"] = bucket
        p["actual_score"] = f"{gh}-{ga}"
        hw, mw, vw = _outcome_weight(bucket)
        hit_w += hw
        miss_w += mw
        void_w += vw
        n_settled += 1
        # Persist to lifetime ledger (idempotent on fixture_id + date).
        await db[AH_HITS_COL].update_one(
            {"date": date_str, "fixture_id": fid},
            {"$set": {
                "date": date_str,
                "fixture_id": fid,
                "league": (p.get("league") or {}).get("name"),
                "home_team": (p.get("home_team") or {}).get("name"),
                "away_team": (p.get("away_team") or {}).get("name"),
                "headline_line": line,
                "headline_side": side,
                "expected_goal_difference": p.get("expected_goal_difference"),
                "fair_handicap_line": p.get("fair_handicap_line"),
                "confidence_pct": p.get("confidence_pct"),
                "risk_tier": p.get("risk_tier"),
                "actual_home_goals": gh,
                "actual_away_goals": ga,
                "outcome": bucket,
                "settled_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )

    graded_units = hit_w + miss_w
    summary = {
        "hit": round(hit_w, 2),
        "miss": round(miss_w, 2),
        "void": round(void_w, 2),
        "pending": n_pending,
        "graded": round(graded_units, 2),
        "hit_rate": round(hit_w * 100.0 / graded_units, 1) if graded_units > 0 else None,
    }
    await db.ah_daily_slate.update_one(
        {"date": date_str},
        {"$set": {
            "picks": picks,
            "settlement_summary": summary,
            "settled": n_pending == 0,
            "settled_at": datetime.now(timezone.utc).isoformat(),
        }},
    )
    return {"updated": True, "summary": summary}


# ── Goal Timing settlement ──────────────────────────────────────────────

async def settle_goal_timing_slate_for_date(db, date_str: str) -> Dict[str, Any]:
    from goal_timing_engine import settle_goal_timing_bet
    doc = await db.goal_timing_daily_slate.find_one({"date": date_str}, {"_id": 0})
    if not doc:
        return {"updated": False, "reason": "no slate for date"}
    picks = doc.get("picks") or []
    if not picks:
        return {"updated": False, "reason": "empty slate"}

    fids = [p.get("fixture_id") for p in picks if p.get("fixture_id")]
    matches: Dict[int, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "goals_home": 1, "goals_away": 1,
         "status": 1, "ht_score": 1, "ht_goals_home": 1, "ht_goals_away": 1,
         "score": 1},
    ):
        matches[m["fixture_id"]] = m

    hit_n = miss_n = void_n = 0
    n_pending = 0
    for p in picks:
        fid = p.get("fixture_id")
        m = matches.get(fid) or {}
        status = (m.get("status") or "").upper()
        gh = m.get("goals_home")
        ga = m.get("goals_away")
        # Iter 209e — collapse postponed/cancelled/abandoned to void so
        # they stop being "pending" forever.
        if status in _VOID_STATUSES:
            p["outcome"] = "void"
            hit_n += 0; miss_n += 0; void_n += 1
            continue
        if status not in _FINAL_STATUSES or gh is None or ga is None:
            if p.get("outcome") not in ("hit", "miss", "void"):
                p["outcome"] = "pending"
                n_pending += 1
            else:
                if p["outcome"] == "hit":
                    hit_n += 1
                elif p["outcome"] == "miss":
                    miss_n += 1
                else:
                    void_n += 1
            continue
        if status == "AWD":
            p["outcome"] = "void"
            p["actual_score"] = f"{gh}-{ga} (awarded)"
            void_n += 1
            continue
        # Pull HT score — prefer explicit ht_goals_*, then score.halftime,
        # then ht_score "X-Y", finally None.
        htg_h = m.get("ht_goals_home")
        htg_a = m.get("ht_goals_away")
        if htg_h is None or htg_a is None:
            sc = m.get("score") or {}
            ht = (sc.get("halftime") if isinstance(sc, dict) else None) or {}
            if isinstance(ht, dict):
                htg_h = ht.get("home")
                htg_a = ht.get("away")
        if (htg_h is None or htg_a is None) and m.get("ht_score"):
            try:
                a, b = str(m["ht_score"]).split("-")
                htg_h = int(a.strip())
                htg_a = int(b.strip())
            except Exception:
                pass
        if htg_h is None or htg_a is None:
            # No HT score, but some markets settle on FT alone — pass 0/0
            # and let the engine route to FT for non-HT markets.  Mark
            # void otherwise.
            htg_h = htg_h if htg_h is not None else 0
            htg_a = htg_a if htg_a is not None else 0
        hp = p.get("headline_pick") or {}
        market = hp.get("market") or ""
        selection = hp.get("selection") or ""
        if not market or not selection:
            p["outcome"] = "void"
            void_n += 1
            continue
        try:
            outcome = settle_goal_timing_bet(
                market=market, selection=selection, goal_events=[],
                ht_goals_home=int(htg_h), ht_goals_away=int(htg_a),
                ft_goals_home=int(gh), ft_goals_away=int(ga),
            )
        except Exception as e:
            logger.warning(f"GT settle skip fid={fid}: {e}")
            p["outcome"] = "void"
            void_n += 1
            continue
        p["outcome"] = outcome
        p["actual_score"] = f"{gh}-{ga}"
        if outcome == "hit" or outcome == "won":
            p["outcome"] = "hit"
            hit_n += 1
        elif outcome == "lost":
            p["outcome"] = "miss"
            miss_n += 1
        else:
            void_n += 1
        await db[GT_HITS_COL].update_one(
            {"date": date_str, "fixture_id": fid},
            {"$set": {
                "date": date_str, "fixture_id": fid,
                "league": (p.get("league") or {}).get("name"),
                "home_team": (p.get("home_team") or {}).get("name"),
                "away_team": (p.get("away_team") or {}).get("name"),
                "headline_market": market,
                "headline_selection": selection,
                "headline_fair_probability": hp.get("fair_probability"),
                "confidence_pct": p.get("confidence_pct"),
                "risk_tier": p.get("risk_tier"),
                "actual_home_goals": gh,
                "actual_away_goals": ga,
                "ht_goals_home": htg_h,
                "ht_goals_away": htg_a,
                "outcome": p["outcome"],
                "settled_at": datetime.now(timezone.utc).isoformat(),
            }},
            upsert=True,
        )

    graded = hit_n + miss_n
    summary = {
        "hit": hit_n, "miss": miss_n, "void": void_n,
        "pending": n_pending, "graded": graded,
        "hit_rate": round(hit_n * 100.0 / graded, 1) if graded > 0 else None,
    }
    await db.goal_timing_daily_slate.update_one(
        {"date": date_str},
        {"$set": {
            "picks": picks,
            "settlement_summary": summary,
            "settled": n_pending == 0,
            "settled_at": datetime.now(timezone.utc).isoformat(),
        }},
    )
    return {"updated": True, "summary": summary}


# ── Accuracy roll-ups ────────────────────────────────────────────────────

async def get_ah_accuracy(db, days: int = 0, *,
                          include_by_league_tier: bool = False) -> Dict[str, Any]:
    """Lifetime AH slate hit-rate + by-tier + by-league breakdown."""
    match: Dict[str, Any] = {}
    if days:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        match["settled_at"] = {"$gte": cutoff}
    rows = [r async for r in db[AH_HITS_COL].find(match, {"_id": 0})]
    return _accuracy_rollup(rows, settled_for_units=True,
                            include_by_league_tier=include_by_league_tier)


async def get_goal_timing_accuracy(db, days: int = 0, *,
                                   include_by_league_tier: bool = False) -> Dict[str, Any]:
    match: Dict[str, Any] = {}
    if days:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        match["settled_at"] = {"$gte": cutoff}
    rows = [r async for r in db[GT_HITS_COL].find(match, {"_id": 0})]
    return _accuracy_rollup(rows, settled_for_units=False,
                            include_by_league_tier=include_by_league_tier)


def _accuracy_rollup(rows: List[Dict[str, Any]], *,
                     settled_for_units: bool,
                     include_by_league_tier: bool = False) -> Dict[str, Any]:
    """Aggregate hits across tier + league with fractional unit weighting
    (AH legs can half-win)."""
    hit_w = miss_w = void_w = 0.0
    by_tier: Dict[str, Dict[str, float]] = {}
    by_league: Dict[str, Dict[str, float]] = {}
    by_league_tier: Dict[str, Dict[str, Dict[str, float]]] = {}
    recent: List[Dict[str, Any]] = []
    for r in rows:
        outcome = r.get("outcome") or "pending"
        if settled_for_units:
            hw, mw, vw = _outcome_weight(outcome)
        else:
            hw, mw, vw = (1.0, 0.0, 0.0) if outcome == "hit" \
                else (0.0, 1.0, 0.0) if outcome == "miss" \
                else (0.0, 0.0, 1.0)
        hit_w += hw
        miss_w += mw
        void_w += vw
        tier = r.get("risk_tier") or "C"
        slot_t = by_tier.setdefault(tier, {"hit": 0.0, "miss": 0.0, "void": 0.0, "n": 0})
        slot_t["hit"] += hw
        slot_t["miss"] += mw
        slot_t["void"] += vw
        slot_t["n"] += 1
        lg = r.get("league") or "Unknown"
        slot_l = by_league.setdefault(lg, {"hit": 0.0, "miss": 0.0, "void": 0.0, "n": 0})
        slot_l["hit"] += hw
        slot_l["miss"] += mw
        slot_l["void"] += vw
        slot_l["n"] += 1
        if include_by_league_tier:
            lt_block = by_league_tier.setdefault(lg, {})
            lt_slot = lt_block.setdefault(tier, {"hit": 0.0, "miss": 0.0, "void": 0.0, "n": 0})
            lt_slot["hit"] += hw
            lt_slot["miss"] += mw
            lt_slot["void"] += vw
            lt_slot["n"] += 1
        recent.append(r)
    for slot in list(by_tier.values()) + list(by_league.values()):
        graded = slot["hit"] + slot["miss"]
        slot["graded"] = round(graded, 2)
        slot["hit_rate_pct"] = round(slot["hit"] * 100.0 / graded, 1) if graded > 0 else None
    if include_by_league_tier:
        for league_block in by_league_tier.values():
            for slot in league_block.values():
                graded = slot["hit"] + slot["miss"]
                slot["graded"] = round(graded, 2)
                slot["hit_rate_pct"] = round(slot["hit"] * 100.0 / graded, 1) if graded > 0 else None
    graded_total = hit_w + miss_w
    out: Dict[str, Any] = {
        "total_settled": len(rows),
        "hit": round(hit_w, 2),
        "miss": round(miss_w, 2),
        "void": round(void_w, 2),
        "hit_rate_pct": round(hit_w * 100.0 / graded_total, 1) if graded_total > 0 else None,
        "by_tier": by_tier,
        "by_league": dict(sorted(
            by_league.items(),
            key=lambda kv: (-kv[1].get("graded", 0), -kv[1]["n"]),
        )[:25]),
        "recent": sorted(recent, key=lambda r: r.get("settled_at") or "", reverse=True)[:20],
    }
    if include_by_league_tier:
        out["by_league_tier"] = by_league_tier
    return out


# ── Self-calibration ────────────────────────────────────────────────────

async def recalibrate_market_tiers(db, *, days: int = 90,
                                   min_samples_per_tier: int = 25,
                                   tolerance_pp: float = 5.0,
                                   min_league_samples: int = 40,
                                   min_tier_samples_per_league: int = 8,
                                   ) -> Dict[str, Any]:
    """Adjust tier thresholds so realised hit rate matches expected.

    Two phases:

    1. **Global**: for each tier with ≥ ``min_samples_per_tier`` settled
       picks in the last ``days`` and realised vs expected drift
       exceeding ``±tolerance_pp``, shift the boundary by ±0.02 (AH
       |xGD|) / ±0.01 (GT fair_prob).
    2. **Per-league** (Iter 204f): for each league with
       ``≥ min_league_samples`` graded picks in the window, build a
       per-tier drift table and nudge per-league overrides (capped at
       ±0.30 / ±0.10 away from global so a single noisy league cannot
       drift far off the rails).
    """
    ah = await get_ah_accuracy(db, days=days, include_by_league_tier=True)
    gt = await get_goal_timing_accuracy(db, days=days, include_by_league_tier=True)
    thresholds = await _load_thresholds(db)

    ah_global = _adjust_thresholds(
        ah["by_tier"], thresholds["ah"],
        keys=("ap_min_xgd", "a_min_xgd", "bp_min_xgd", "b_min_xgd", "c_min_xgd"),
        tiers=("A+", "A", "B+", "B", "C"),
        step=0.02, lower_bound=0.10, upper_bound=2.5,
        min_samples=min_samples_per_tier, tolerance=tolerance_pp,
    )
    gt_global = _adjust_thresholds(
        gt["by_tier"], thresholds["gt"],
        keys=("ap_min_fp", "a_min_fp", "bp_min_fp", "b_min_fp", "c_min_fp"),
        tiers=("A+", "A", "B+", "B", "C"),
        step=0.01, lower_bound=0.50, upper_bound=0.95,
        min_samples=min_samples_per_tier, tolerance=tolerance_pp,
    )

    # Per-league overrides — only kick in for leagues with enough volume.
    ah_per_league_changes: List[Dict[str, Any]] = []
    ah_per_league_new: Dict[str, Dict[str, float]] = dict(thresholds.get("ah_by_league") or {})
    for league, lt in (ah.get("by_league_tier") or {}).items():
        # league total samples = sum of (hit + miss) across tiers
        total = sum((slot["hit"] + slot["miss"]) for slot in lt.values())
        if total < min_league_samples:
            continue
        base = {**ah_global["new"], **(ah_per_league_new.get(league) or {})}
        adj = _adjust_thresholds(
            lt, base,
            keys=("ap_min_xgd", "a_min_xgd", "bp_min_xgd", "b_min_xgd", "c_min_xgd"),
            tiers=("A+", "A", "B+", "B", "C"),
            step=0.02, lower_bound=0.10, upper_bound=2.5,
            min_samples=min_tier_samples_per_league, tolerance=tolerance_pp,
        )
        # Cap per-league override to ±0.30 from global, per key.
        capped = _cap_overrides(adj["new"], ah_global["new"], max_delta=0.30)
        if any(abs(capped[k] - ah_global["new"][k]) > 1e-9 for k in capped):
            ah_per_league_new[league] = capped
            for ch in adj["changes"]:
                ah_per_league_changes.append({**ch, "league": league})
        else:
            # No meaningful drift ⇒ drop the override so we fall back to global.
            ah_per_league_new.pop(league, None)

    gt_per_league_changes: List[Dict[str, Any]] = []
    gt_per_league_new: Dict[str, Dict[str, float]] = dict(thresholds.get("gt_by_league") or {})
    for league, lt in (gt.get("by_league_tier") or {}).items():
        total = sum((slot["hit"] + slot["miss"]) for slot in lt.values())
        if total < min_league_samples:
            continue
        base = {**gt_global["new"], **(gt_per_league_new.get(league) or {})}
        adj = _adjust_thresholds(
            lt, base,
            keys=("ap_min_fp", "a_min_fp", "bp_min_fp", "b_min_fp", "c_min_fp"),
            tiers=("A+", "A", "B+", "B", "C"),
            step=0.01, lower_bound=0.50, upper_bound=0.95,
            min_samples=min_tier_samples_per_league, tolerance=tolerance_pp,
        )
        capped = _cap_overrides(adj["new"], gt_global["new"], max_delta=0.10)
        if any(abs(capped[k] - gt_global["new"][k]) > 1e-9 for k in capped):
            gt_per_league_new[league] = capped
            for ch in adj["changes"]:
                gt_per_league_changes.append({**ch, "league": league})
        else:
            gt_per_league_new.pop(league, None)

    await _save_thresholds(
        db,
        ah=ah_global["new"], gt=gt_global["new"],
        ah_by_league=ah_per_league_new, gt_by_league=gt_per_league_new,
    )
    return {
        "days": days,
        "ah": ah_global,
        "gt": gt_global,
        "ah_by_league": {"changes": ah_per_league_changes,
                         "leagues_tuned": list(ah_per_league_new.keys())},
        "gt_by_league": {"changes": gt_per_league_changes,
                         "leagues_tuned": list(gt_per_league_new.keys())},
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def _cap_overrides(override: Dict[str, float], base: Dict[str, float],
                   *, max_delta: float) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for k, v in override.items():
        b = base.get(k, v)
        out[k] = max(b - max_delta, min(b + max_delta, v))
    return out


def _adjust_thresholds(by_tier: Dict[str, Dict[str, Any]],
                       current: Dict[str, float], *,
                       keys: Tuple[str, ...], tiers: Tuple[str, ...],
                       step: float, lower_bound: float, upper_bound: float,
                       min_samples: int, tolerance: float) -> Dict[str, Any]:
    new = dict(current)
    changes: List[Dict[str, Any]] = []
    for tier, key in zip(tiers, keys):
        slot = by_tier.get(tier) or {}
        graded = slot.get("graded") or 0
        if graded < min_samples:
            continue
        realised = slot.get("hit_rate_pct")
        expected = TIER_EXPECTED_HIT_RATE.get(tier, 50.0)
        if realised is None:
            continue
        drift = realised - expected
        if abs(drift) < tolerance:
            continue
        # Underperforming ⇒ tighten (raise threshold); overperforming ⇒
        # loosen (lower threshold).
        delta = step if drift < 0 else -step
        new_val = max(lower_bound, min(upper_bound, current[key] + delta))
        if abs(new_val - current[key]) > 1e-9:
            changes.append({
                "tier": tier, "key": key,
                "old": round(current[key], 4),
                "new": round(new_val, 4),
                "drift_pp": round(drift, 1),
                "realised_pct": realised,
                "expected_pct": expected,
                "graded_samples": graded,
            })
            new[key] = new_val
    return {"new": new, "changes": changes, "checked_tiers": list(tiers)}


def _ah_tier_from_thresholds(xgd: float, t: Dict[str, float],
                             clamp_artefact: bool) -> str:
    abs_g = abs(xgd)
    if clamp_artefact and abs_g >= 3.0:
        return "C"
    if abs_g >= t.get("ap_min_xgd", _DEFAULT_AH_THRESHOLDS["ap_min_xgd"]):
        return "A+"
    if abs_g >= t.get("a_min_xgd",  _DEFAULT_AH_THRESHOLDS["a_min_xgd"]):
        return "A"
    if abs_g >= t.get("bp_min_xgd", _DEFAULT_AH_THRESHOLDS["bp_min_xgd"]):
        return "B+"
    if abs_g >= t.get("b_min_xgd",  _DEFAULT_AH_THRESHOLDS["b_min_xgd"]):
        return "B"
    if abs_g >= t.get("c_min_xgd",  _DEFAULT_AH_THRESHOLDS["c_min_xgd"]):
        return "C"
    return "NO BET"


def _gt_tier_from_thresholds(fp: Optional[float], t: Dict[str, float]) -> str:
    if fp is None:
        return "NO BET"
    if fp >= t.get("ap_min_fp", _DEFAULT_GT_THRESHOLDS["ap_min_fp"]):
        return "A+"
    if fp >= t.get("a_min_fp",  _DEFAULT_GT_THRESHOLDS["a_min_fp"]):
        return "A"
    if fp >= t.get("bp_min_fp", _DEFAULT_GT_THRESHOLDS["bp_min_fp"]):
        return "B+"
    if fp >= t.get("b_min_fp",  _DEFAULT_GT_THRESHOLDS["b_min_fp"]):
        return "B"
    if fp >= t.get("c_min_fp",  _DEFAULT_GT_THRESHOLDS["c_min_fp"]):
        return "C"
    return "NO BET"
