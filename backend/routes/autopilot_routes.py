"""Iter 89 — Daily Autopilot routes.

Endpoints (all JWT-protected):
    GET    /api/autopilot/config          # read config
    POST   /api/autopilot/config          # update config
    POST   /api/autopilot/config/enable   # master kill switch on/off
    GET    /api/autopilot/candidates      # dry preview of today's ranked picks
    GET    /api/autopilot/status          # runtime state + today's summary
    POST   /api/autopilot/tick            # manually trigger one tick (admin)
    GET    /api/autopilot/bets            # bets placed by autopilot today

Background loop lives in `autopilot_scheduler.py` and is spawned from
`server.py` on startup.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from auth import build_auth_deps
from autopilot_engine import (
    AutopilotConfig,
    Candidate,
    DEFAULT_ALLOWED_MARKETS,
    rank_candidates,
    select_next,
    select_top_n,
    summarise_day,
    should_stop,
)
from auto_bet_engine import (
    AutoBetConfig,
    AutoBetState,
    SingleBetRequest,
    build_canonical_envelope,
    can_transition,
    dedup_key,
    evaluate_risk_gates,
    new_bet_id,
)
from schedule_routes import get_day_schedule

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _today_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _stake_floor_hint(cfg: "AutopilotConfig") -> Optional[str]:
    """Phase A7 follow-up — kelly_stake() never rounds a sub-minimum raw
    stake up to min_stake, so when min_stake can structurally never be
    reached at ANY edge under this bankroll/kelly_fraction combo, every
    candidate silently gets stake<=0 and is dropped before ranking.
    Returns a human-readable hint when that structural condition holds,
    else None. Shared by the dry-run preview and the real tick skip
    messages so "ranked=0" is never reported without this context when
    it is the actual cause.
    """
    best_case_f_star = (9.0 * 0.999 - 0.001) / 9.0
    best_case_raw = cfg.bankroll * best_case_f_star * cfg.kelly_fraction
    if best_case_raw < cfg.min_stake:
        return (
            f"min_stake (${cfg.min_stake:.2f}) is too high for your bankroll "
            f"(${cfg.bankroll:.2f}) and kelly_fraction ({cfg.kelly_fraction}): "
            "even a near-ideal bet can't size up to it, so every candidate gets "
            "silently skipped. Lower min_stake, or raise bankroll/kelly_fraction, "
            "to see picks."
        )
    return None


async def _load_config(db, user_id: str) -> AutopilotConfig:
    doc = await db.autopilot_config.find_one({"user_id": user_id}, {"_id": 0})
    return AutopilotConfig.from_dict(doc)


async def _save_config(db, user_id: str, cfg: AutopilotConfig) -> None:
    await db.autopilot_config.update_one(
        {"user_id": user_id},
        {"$set": {**cfg.to_dict(), "user_id": user_id, "updated_at": _iso_now()}},
        upsert=True,
    )


async def _load_autobet_config(db, user_id: str) -> AutoBetConfig:
    doc = await db.auto_bet_config.find_one({"user_id": user_id}, {"_id": 0})
    return AutoBetConfig.from_dict(doc)


# 2026-12-III — historical hit-rate cache per (market_type, side).
# Seeded from ``db.prediction_results.results[]``; refreshed at most
# once every 10 minutes.  Shape::
#     {("Over/Under 2.5", "over"): {"hit_rate_pct": 58.2,
#                                     "sample_size": 412}, ...}
_HISTORY_STATS_CACHE: Dict[str, Any] = {"stats": {}, "fetched_at": 0.0}
_HISTORY_STATS_TTL_SEC = 10 * 60


def _history_side_from_prediction(market_type: str,
                                   prediction: Optional[str]) -> Optional[str]:
    """Turn a stored ``prediction`` string into the canonical_side the
    ranker uses (``yes/no/over/under/home/away/draw/1x/x2/12``).
    Pure.  Returns ``None`` when the prediction isn't recognisable —
    the bucket falls back to the ``market_type``-only aggregate.
    """
    if not prediction:
        return None
    p = str(prediction).strip().lower()
    head = p.split()[0].rstrip(",").rstrip("-") if p else ""
    if head in ("yes", "no", "over", "under", "home", "away", "draw"):
        return head
    if head in ("1x", "x2"):
        return head
    if "home or draw" in p:
        return "1x"
    if "draw or away" in p:
        return "x2"
    if "home or away" in p or p == "12":
        return "12"
    return None


async def _load_history_stats(
    db, window_days: int = 90,
) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """Aggregate per-(market_type, side) hit rate from settled
    ``prediction_results``.  Cached for 10 minutes so every tick +
    preview call doesn't re-scan the collection.

    Returns ``{(market_type, canonical_side): {"hit_rate_pct": x,
                                                 "sample_size": n}}``.
    Missing pairs mean "no history" — the ranker falls back to
    confidence-only scoring for those.
    """
    now_ts = time.time()
    if (_HISTORY_STATS_CACHE["stats"]
            and (now_ts - _HISTORY_STATS_CACHE["fetched_at"])
                < _HISTORY_STATS_TTL_SEC):
        return _HISTORY_STATS_CACHE["stats"]
    cutoff_iso = (
        datetime.now(timezone.utc) - timedelta(days=window_days)
    ).isoformat()
    tally: Dict[Tuple[str, str], Dict[str, int]] = {}
    try:
        async for doc in db.prediction_results.find(
            {"settled_at": {"$gte": cutoff_iso}},
            {"_id": 0, "results": 1},
        ):
            for r in (doc.get("results") or []):
                mt = r.get("market_type") or ""
                if not mt:
                    continue
                outcome = r.get("outcome")
                if outcome is None:
                    continue
                side = _history_side_from_prediction(mt, r.get("prediction"))
                if not side:
                    continue
                key = (mt, side)
                bucket = tally.setdefault(key, {"hits": 0, "n": 0})
                bucket["n"] += 1
                if outcome is True:
                    bucket["hits"] += 1
    except Exception as e:
        logger.warning(f"[autopilot-history] load failed: {e}")
        # Soft-fail: keep whatever cache we had.
        return _HISTORY_STATS_CACHE["stats"]
    stats: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for key, b in tally.items():
        if b["n"] <= 0:
            continue
        stats[key] = {
            "hit_rate_pct": round(100.0 * b["hits"] / b["n"], 2),
            "sample_size": b["n"],
        }
    _HISTORY_STATS_CACHE["stats"] = stats
    _HISTORY_STATS_CACHE["fetched_at"] = now_ts
    return stats


async def _sync_autobet_allowed_markets(
    db, user_id: str, autopilot_cfg: AutopilotConfig,
) -> None:
    """2026-12 — Union any newly-enabled canonical market keys from
    the autopilot config into ``auto_bet_config.allowed_markets``.

    ``evaluate_risk_gates`` (auto_bet_engine.py:345) and
    ``parlay_engine`` (L196) key on the AUTO-BET side's allowed
    markets list, and that list is persisted separately.  If a user
    turns ON HT markets or OU 1.5 here but their auto-bet config
    was created before those keys existed, the engine would reject
    every bet with ``market_not_allowed``.

    Rules:
      * ONLY add keys — never remove.  Autobet keeps its existing
        breadth (so power users with a broader list aren't clipped).
      * The needed set is the autopilot's own ``allowed_markets``,
        which is already the "at-least-one-label-enabled" canonical
        set thanks to ``recompute_allowed_markets``.
      * Short-circuit when nothing new is needed.
    """
    needed: Set[str] = set(autopilot_cfg.allowed_markets or [])
    ab = await _load_autobet_config(db, user_id)
    existing = set(ab.allowed_markets or [])
    to_add = needed - existing
    if not to_add:
        return
    merged = list(existing | to_add)
    await db.auto_bet_config.update_one(
        {"user_id": user_id},
        {"$set": {"allowed_markets": merged,
                   "updated_at": _iso_now()}},
        upsert=True,
    )


def _parlay_verdict_message(verdict) -> str:
    """Ticket 314737 — human-readable rejection text for a parlay slip.

    ``ParlayVerdict.reasons`` only carries SLIP-level failures; per-leg
    failures (odds below min_odds, confidence, market) live in
    ``leg_verdicts[i].reasons``.  Joining only the slip-level list gave
    an empty string, so the UI showed the bare word "rejected" with no
    cause.  Include both, prefixing leg reasons with the leg number.
    """
    parts = list(getattr(verdict, "reasons", None) or [])
    for i, lv in enumerate(getattr(verdict, "leg_verdicts", None) or [], 1):
        for r in (getattr(lv, "reasons", None) or []):
            parts.append(f"leg {i}: {r}")
    return "; ".join(parts) or "rejected"


def _odds_in_band(odds, lo: float, hi: float) -> bool:
    """Ticket 314737 — True when a leg's price lies inside the user's
    per-leg band (``AutoBetConfig.min_odds`` .. ``max_odds``), i.e. the
    leg would pass ``parlay_engine._validate_leg``'s odds checks.
    Missing / non-numeric odds are treated as out of band."""
    try:
        o = float(odds or 0.0)
    except (TypeError, ValueError):
        return False
    return lo <= o <= hi


# Ticket 288530-NR — kickoff lead resolver for Name-review retries.
# We re-use the X5 Rollover user config value (0-240 min) because
# that's the "kickoff lead" the user already configures elsewhere.
# Falls back to the X5 engine's MIN_KICKOFF_LEAD_MIN (30) when the
# user hasn't set X5 config yet.
async def _kickoff_lead_min_for_user(db, user_id: str) -> int:
    try:
        from x5_rollover_engine import MIN_KICKOFF_LEAD_MIN
        default_lead = int(MIN_KICKOFF_LEAD_MIN)
    except Exception:
        default_lead = 30
    cfg = await db["x5_rollover_config"].find_one(
        {"user_id": user_id}, {"_id": 0, "kickoff_lead_min": 1},
    )
    try:
        v = int((cfg or {}).get("kickoff_lead_min") or default_lead)
        return max(0, min(240, v))
    except Exception:
        return default_lead


def _parse_ko(ko_iso: Optional[str]) -> Optional[datetime]:
    if not ko_iso:
        return None
    try:
        if ko_iso.endswith("Z"):
            ko_iso = ko_iso.replace("Z", "+00:00")
        dt = datetime.fromisoformat(ko_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _earliest_kickoff_dt(doc: Dict[str, Any], collection_name: str) -> Optional[datetime]:
    """Return the earliest kickoff on a ticket / slip, or None."""
    if collection_name == "auto_bet_tickets":
        req = doc.get("request") or {}
        return _parse_ko(req.get("kickoff_utc"))
    # parlay slip
    kos: List[datetime] = []
    for leg in (doc.get("legs") or doc.get("selections") or []):
        ko = _parse_ko(leg.get("kickoff_utc") or leg.get("kickoff_iso"))
        if ko:
            kos.append(ko)
    return min(kos) if kos else None




async def _bets_today(db, user_id: str, date_str: Optional[str] = None) -> List[Dict[str, Any]]:
    date_str = date_str or _today_utc()
    start_of_day = f"{date_str}T00:00:00+00:00"
    end_of_day = f"{date_str}T23:59:59+00:00"
    cursor = db.auto_bet_tickets.find(
        {
            "user_id": user_id,
            "source": "autopilot",
            "created_at": {"$gte": start_of_day, "$lte": end_of_day},
        },
        {"_id": 0},
    ).sort("created_at", -1)
    singles = [d async for d in cursor]
    # Iter 242 — Count autopilot parlay slips too. Each slip = 1 bet
    # toward the daily cap (`max_bets_per_day`) and feeds the loss/profit
    # tally via its own stake + settlement verdict.
    cursor2 = db.auto_parlay_slips.find(
        {
            "user_id": user_id,
            "source": "autopilot",
            "created_at": {"$gte": start_of_day, "$lte": end_of_day},
        },
        {"_id": 0},
    ).sort("created_at", -1)
    slips = [d async for d in cursor2]
    for s in slips:
        s.setdefault("odds", s.get("combined_odds"))
    return singles + slips


async def _existing_dedup_keys(db, user_id: str, date_str: Optional[str] = None) -> set:
    """Dedup set for TODAY — excludes only outright REJECTED bets so the
    autopilot can retry them later if the user widens guardrails. FAILED
    bets ARE included (same-day retry of a Betway placement failure is
    almost always another failure — the match wasn't findable)."""
    date_str = date_str or _today_utc()
    start_of_day = f"{date_str}T00:00:00+00:00"
    cursor = db.auto_bet_tickets.find(
        {
            "user_id": user_id,
            "created_at": {"$gte": start_of_day},
            "state": {"$nin": [AutoBetState.REJECTED.value]},
        },
        {"_id": 0, "dedup_key": 1},
    )
    return {d.get("dedup_key") async for d in cursor if d.get("dedup_key")}


async def _parlay_leg_dedup_keys_today(db, user_id: str, date_str: Optional[str] = None) -> set:
    """Iter 242 — Match-level dedup for the parlay path. We don't want a
    tick to re-use a match whose leg already lives inside a *placed* /
    pending-settlement / under-name-review parlay slip earlier the same
    day.  Items (3) + (4) of the 2026-11 parlay-reliability spec:

    * FAILED and REJECTED slips are excluded — nothing was placed, so
      their legs are free to be re-picked (possibly after dropping the
      specific legs Betway couldn't resolve) on the next tick / retry.
    """
    date_str = date_str or _today_utc()
    start_of_day = f"{date_str}T00:00:00+00:00"
    cursor = db.auto_parlay_slips.find(
        {
            "user_id": user_id,
            "source": "autopilot",
            "created_at": {"$gte": start_of_day},
            "state": {"$nin": [AutoBetState.REJECTED.value, AutoBetState.FAILED.value]},
        },
        {"_id": 0, "legs": 1},
    )
    out: set = set()
    async for doc in cursor:
        for leg in doc.get("legs") or []:
            mid = leg.get("match_id")
            if mid:
                out.add(f"{mid}|*|*")
    return out


async def _parlay_leg_fingerprints_today(db, user_id: str,
                                         date_str: Optional[str] = None) -> set:
    """Companion to :func:`_parlay_leg_dedup_keys_today` — returns a set
    of lower-cased ``(home, away, kickoff)`` tuples drawn from today's
    non-REJECTED / non-FAILED autopilot slips so the ranker also skips
    duplicate fixtures when a second provider gave them a different
    match_id."""
    date_str = date_str or _today_utc()
    start_of_day = f"{date_str}T00:00:00+00:00"
    cursor = db.auto_parlay_slips.find(
        {
            "user_id": user_id,
            "source": "autopilot",
            "created_at": {"$gte": start_of_day},
            "state": {"$nin": [AutoBetState.REJECTED.value, AutoBetState.FAILED.value]},
        },
        {"_id": 0, "legs": 1},
    )
    out: set = set()
    async for doc in cursor:
        for leg in doc.get("legs") or []:
            h = (leg.get("home_team") or "").strip().lower()
            a = (leg.get("away_team") or "").strip().lower()
            ko = leg.get("kickoff_utc") or leg.get("kickoff_iso") or ""
            if h and a:
                out.add((h, a, str(ko)))
    return out


# ─────────────────────────────────────────────────────────────
# Shared league-eligibility filter (live tick ↔ parlay-diagnose)
# ─────────────────────────────────────────────────────────────
# 2026-02 — Previously the whitelist (``only_betway_eligible_leagues``)
# filter was inlined at two sites: once inside ``run_tick`` where it
# was GATED on ``cfg.only_betway_eligible_leagues``, and once inside
# ``/parlay-diagnose`` where it ran UNCONDITIONALLY.  When a user
# turned the toggle OFF the diagnose endpoint still reported those
# candidates as "dropped by Betway-supported filter" even though the
# live tick would have kept them.  This helper is the single source
# of truth both paths now share so limits + deduplication can never
# drift.
async def _apply_eligibility_filters(
    db,
    cfg: "AutopilotConfig",
    ranked: List[Candidate],
) -> Dict[str, Any]:
    """Apply the shared league-eligibility filters to ``ranked``.

    Stage 1 (ALWAYS): auto-blacklisted leagues
    (``betway_league_blacklist.all_blacklisted_leagues``) are dropped.

    Stage 2 (CONDITIONAL on ``cfg.only_betway_eligible_leagues``):
    candidates whose ``(country, league)`` fails
    ``betway_supported_leagues.verdict()`` are dropped and the nearest
    Betway canonical row is attached to each drop record for
    operator-visible reporting.

    Returns::

        {
            "ranked_after_blacklist": List[Candidate],
            "kept":                   List[Candidate],
            "whitelist_applied":      bool,
            "dropped_items":          List[Dict[str, Any]],  # Stage-2 drops only
            "dropped_by_reason":      Dict[str, int],
            "wl_rows":                List[Dict[str, Any]],
            "blacklist_set":          set,
        }
    """
    # ── Stage 1: league blacklist (always on) ────────────────────
    blacklist_set: set = set()
    try:
        from betway_league_blacklist import all_blacklisted_leagues
        blacklist_set = await all_blacklisted_leagues(db) or set()
    except Exception as bl_err:  # pragma: no cover
        logger.warning(f"[eligibility] blacklist load failed: {bl_err}")
        blacklist_set = set()
    if blacklist_set:
        ranked_after_bl = [
            c for c in ranked
            if (c.league or "").strip().lower() not in blacklist_set
        ]
    else:
        ranked_after_bl = list(ranked)

    out: Dict[str, Any] = {
        "ranked_after_blacklist": ranked_after_bl,
        "kept": ranked_after_bl,
        "whitelist_applied": False,
        "dropped_items": [],
        "dropped_by_reason": {},
        "wl_rows": [],
        "blacklist_set": blacklist_set,
    }

    # ── Stage 2: Betway-supported whitelist (conditional) ────────
    # Mirrors the exact gating ``run_tick`` applies: Stage 2 runs ONLY
    # when ``cfg.only_betway_eligible_leagues`` is truthy.  With the
    # toggle OFF both paths return every candidate that survived the
    # blacklist — the diagnose endpoint used to run Stage 2
    # unconditionally, which is the bug this helper closes.
    if not cfg.only_betway_eligible_leagues:
        return out

    try:
        from betway_supported_leagues import (
            get_history, verdict, _key, _country_key,
        )
    except Exception as imp_err:  # pragma: no cover
        logger.warning(f"[eligibility] whitelist import failed: {imp_err}")
        return out

    try:
        history = await get_history(db)
    except Exception as h_err:
        logger.warning(f"[eligibility] get_history failed: {h_err}")
        return out

    try:
        wl_rows = [r async for r in db.betway_supported_leagues.find({}, {"_id": 0})]
    except Exception:
        wl_rows = []
    out["wl_rows"] = wl_rows

    def _closest(league: str, country: str):
        lk = _key(league); ck = _country_key(country)
        # Pass 1: EXACT key match within the same country.
        for r in wl_rows:
            if _country_key(r.get("country")) != ck:
                continue
            for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
                if _key(name) == lk:
                    return r
        # Pass 2: same country, substring either direction.
        for r in wl_rows:
            if _country_key(r.get("country")) != ck:
                continue
            for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
                nk = _key(name)
                if nk and (nk in lk or lk in nk):
                    return r
        # Pass 3: intl rows exact → substring.
        for r in wl_rows:
            if not r.get("is_international"):
                continue
            for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
                if _key(name) == lk:
                    return r
        for r in wl_rows:
            if not r.get("is_international"):
                continue
            for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
                nk = _key(name)
                if nk and (nk in lk or lk in nk):
                    return r
        # Pass 4: any row with name overlap (last resort).
        for r in wl_rows:
            for name in [r.get("betway_name"), *(r.get("app_aliases") or [])]:
                nk = _key(name)
                if nk and (nk == lk or nk in lk or lk in nk):
                    return r
        return None

    kept: List[Candidate] = []
    dropped_items: List[Dict[str, Any]] = []
    bucket: Dict[str, int] = {}
    for c in ranked_after_bl:
        ok, why = verdict(history, c.league, c.country)
        if ok:
            kept.append(c)
            continue
        bucket[why] = bucket.get(why, 0) + 1
        closest = _closest(c.league or "", c.country or "")
        dropped_items.append({
            "reason": why,
            "app_country": c.country or "",
            "app_league": c.league or "",
            "home_team": c.home_team,
            "away_team": c.away_team,
            "match_id": c.match_id,
            "betway_name_closest": (closest or {}).get("betway_name"),
            "betway_country_closest": (closest or {}).get("country"),
            "country_key_matched": (
                _country_key((closest or {}).get("country")) == _country_key(c.country)
            ) if closest else False,
        })

    out["kept"] = kept
    out["whitelist_applied"] = True
    out["dropped_items"] = dropped_items
    out["dropped_by_reason"] = bucket
    return out


async def _run_parlay_tick(
    db,
    user_id: str,
    cfg: AutopilotConfig,
    today: str,
    ranked: List[Candidate],
    used: set,
    envelope: Dict[str, Any],
    started: float,
) -> Dict[str, Any]:
    """Iter 242 — Parlay-mode tick. Picks N top candidates from different
    matches, runs them through ``evaluate_parlay``, persists the slip in
    ``auto_parlay_slips`` with ``source='autopilot'`` and
    ``require_all_legs=True`` so the Playwright worker refuses to submit
    a shorter slip than planned.
    """
    from parlay_engine import (
        ParlayLeg, ParlayRequest, evaluate_parlay,
        new_slip_id, parlay_dedup_key, to_betway_selections,
    )

    # 2026-11 (autopilot safeguard) — if the Betway availability cache
    # is DEGRADED (too few fixtures after a refresh or a large single-
    # refresh drop), pause this tick with a clear reason rather than
    # select legs from an impoverished pool.  The flag is reset on the
    # next healthy refresh so we don't need manual re-enablement.
    try:
        from betway_availability import is_availability_degraded
        _deg, _deg_reason = is_availability_degraded()
    except Exception:
        _deg, _deg_reason = False, None
    if _deg:
        envelope["skip_reason"] = (
            f"autopilot paused: Betway availability degraded — {_deg_reason}. "
            f"The scraper will auto-resume once a refresh pass reports "
            f"a healthy fixture pool again."
        )
        envelope["degraded"] = True
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # 2026-11 (grow-till-target parlay) — ``parlay_legs`` is now the
    # MINIMUM, not the fixed count.  See grow-loop below for details.

    # Combine single-bet dedup keys with per-match keys from existing
    # autopilot slips so we don't rebuild the same slip tick-over-tick.
    parlay_match_keys = await _parlay_leg_dedup_keys_today(db, user_id, today)
    parlay_fps = await _parlay_leg_fingerprints_today(db, user_id, today)
    combined_used = set(used) | parlay_match_keys

    # 2026-11 reliability — load today's (game, market, pick) failures
    # so Betway rejections / Name-Review-pending legs aren't re-picked
    # in the next 15-min cycle.  Match-level dedup already blocks
    # fixtures that are PLACED/NEEDS_REVIEW/NAME_REVIEW; this ledger
    # covers the trickier case of a FAILED slip whose match was fine
    # but the specific market line wasn't on Betway (match stays
    # eligible, but the exact line is skipped).
    try:
        from daily_leg_blacklist import load_today_keys as _bl_load, is_blacklisted as _bl_hit
        blacklist_keys = await _bl_load(db, user_id)
    except Exception:
        blacklist_keys = set()
        def _bl_hit(*_a, **_k): return False  # type: ignore

    # ── Item (2) — Pre-filter by Betway availability ──
    # Candidates where ``is_match_available`` returns False are dropped.
    # True-availability candidates are ranked above Unknown so the slip
    # prefers games Betway has already confirmed on its cached league
    # pages, falling back to Unknown only when we don't have enough
    # confirmed picks.  If fewer than ``n`` candidates are *confirmed*
    # available after that split, the whole tick is skipped — we never
    # submit a slip with unverified legs if we have the choice.
    try:
        from betway_availability import (
            is_match_available, is_market_line_available, cache_status,
        )
    except Exception:
        is_match_available = None  # type: ignore
        is_market_line_available = None  # type: ignore
        cache_status = None  # type: ignore

    # 2026-11 (EFL Trophy fix) — if the availability cache is empty
    # or stale, SKIP THE TICK ENTIRELY.  Treating 'unknown' as
    # 'available' here is what let league_not_found legs flow into
    # the slip and burn placements.  Only build on verified data.
    cache_ok = False
    if cache_status is not None:
        try:
            cs = cache_status() or {}
            if (
                cs.get("updated_at")
                and (cs.get("age_s") is None or cs.get("age_s") <= 3600)
                and sum(cs.get("leagues", {}).values()) > 0
            ):
                cache_ok = True
        except Exception:
            cache_ok = False
    if not cache_ok:
        envelope["skip_reason"] = (
            "parlay_mode: Betway availability cache is empty or stale "
            "(>60 min) — refusing to build a slip from unverified games"
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    available_true: List[Candidate] = []
    dropped_unavailable = 0
    dropped_blacklisted = 0
    dropped_market_line = 0
    dropped_unknown_league = 0
    for c in ranked:
        # 2026-11 — skip legs blacklisted today (match + market + pick)
        if blacklist_keys and _bl_hit(
            blacklist_keys,
            home=c.home_team, away=c.away_team,
            market=c.market_type, pick=c.pick_label,
        ):
            dropped_blacklisted += 1
            continue
        verdict_: Optional[bool] = None
        if is_match_available is not None:
            try:
                verdict_ = is_match_available(c.home_team, c.away_team,
                                              c.league, c.country)
            except Exception:
                verdict_ = None
        if verdict_ is False:
            dropped_unavailable += 1
            continue
        # 2026-11 (EFL Trophy fix) — cache is fresh (verified above),
        # so a None verdict means Betway doesn't list this league at
        # all.  Reject rather than keep as 'unknown' — this is exactly
        # the bucket that produced the EFL-Trophy failures.
        if verdict_ is None:
            dropped_unknown_league += 1
            continue
        # 2026-11 — stricter check: when we can resolve the exact
        # market line in the cache (currently 1X2 outcomes), require
        # it to be listed with odds.  Returns None for markets we
        # can't verify at cache granularity (OU, BTTS, DC, AH) — we
        # keep those with the game-level verdict since the daily
        # blacklist takes over once Betway rejects such a leg.
        if is_market_line_available is not None:
            try:
                line_v = is_market_line_available(
                    c.home_team, c.away_team, c.league,
                    market_type=c.market_type, pick=c.pick_label,
                    country=c.country,
                )
            except Exception:
                line_v = None
            if line_v is False:
                dropped_market_line += 1
                continue
        available_true.append(c)
    # Only confirmed-available picks reach selection now.
    ranked_for_pick = available_true

    # ── 2026-11 (grow-till-target parlay) ──────────────────────────
    # ``parlay_legs`` is now the MINIMUM leg count, not the fixed one.
    # We grow the slip leg-by-leg through the ranked list (already
    # filtered above for blacklist, Betway availability, market-line
    # availability) until either:
    #   (a) the running combined odds reach ``cfg.parlay_target_odds``
    #       AND we have at least ``parlay_legs`` legs on the slip, OR
    #   (b) we hit the hard cap of 8 legs (risk ceiling), OR
    #   (c) we run out of eligible candidates.
    # Case (c) with fewer than ``parlay_legs`` legs → skip tick (the
    # existing "only X/N eligible" branch below).
    # Case (b) without reaching the target → skip tick with a clear
    # reason rather than place a slip beneath the target.
    # The dedup fingerprint path inside ``select_top_n`` is preserved
    # by re-using its same ``dedup_key`` + fingerprint checks here.
    parlay_min_legs = max(2, min(4, int(cfg.parlay_legs or 3)))
    PARLAY_HARD_CAP_LEGS = 8
    # No target (None) = no minimum: stop as soon as the minimum legs are in.
    parlay_target = float(cfg.parlay_target_odds) if cfg.parlay_target_odds is not None else 1.0
    parlay_max = float(cfg.parlay_max_odds or 100.0)
    # Fixed leg count: exactly ``parlay_legs`` (3 or 4) legs, target odds ignored.
    fixed_legs = bool(cfg.parlay_fixed_legs)
    if fixed_legs:
        parlay_min_legs = max(3, parlay_min_legs)

    # Ticket 314737 — apply the user's per-leg odds band at SELECTION
    # time.  The risk gate (``parlay_engine._validate_leg``) rejects any
    # leg priced outside ``autobet_cfg.min_odds`` / ``max_odds``, but the
    # picker never looked at that band, so a top-ranked 1.07 favourite
    # (min_odds 1.10) was put on EVERY slip and every tick was rejected
    # (58 rejected slips on 2026-11-20).  Skip such legs here so the slip
    # grows from legs the gate will actually accept.
    autobet_cfg = await _load_autobet_config(db, user_id)
    _ab_min_odds = float(autobet_cfg.min_odds)
    _ab_max_odds = float(autobet_cfg.max_odds)
    dropped_odds_band = 0

    # Reproduce the dedup machinery from ``select_top_n`` so we can
    # evaluate candidates one at a time and stop the instant the
    # combined odds reach the target.
    #
    # 2026-11 (dedup fix) — ``combined_used`` contains TWO key formats:
    #   * single-bet keys:  "{match_id}|{canonical_market_key}|{canonical_side}"
    #   * parlay match keys: "{match_id}|*|*" (from _parlay_leg_dedup_keys_today)
    # A Candidate's ``dedup_key`` always carries a real market_key and
    # side, so the string-exact ``c.dedup_key in local_used`` check
    # never matched the ``*|*`` entries and silently failed to block
    # same-day repeats.  Extract the match_id portion from every used
    # key and check it separately — the same two-step pattern used by
    # ``autopilot_engine.select_top_n`` at the caller.
    from autopilot_engine import _match_fingerprint
    picks: List[Candidate] = []
    running_combined = 1.0
    local_used = set(combined_used)
    local_fps = set(parlay_fps)
    used_matches = {k.split("|", 1)[0] for k in combined_used}
    seen_match_ids_in_slip: set = set(used_matches)
    # 2026-11-13 — Per-reason accounting so a "fewer than N" skip can
    # distinguish between (a) two legs that collided on the same
    # fixture, (b) a leg that duplicated a fingerprint from earlier
    # today, (c) a leg that pushed combined odds past ``parlay_max``
    # and (d) a leg already used today.  Previously every one of
    # those was invisible inside the aggregate ``used=`` figure, so
    # diagnostics couldn't say WHY the slip stopped short.
    dropped_same_fixture = 0
    dropped_fingerprint = 0
    dropped_odds_ceiling = 0
    dropped_already_used = 0
    unique_fixtures_seen = 0
    for c in ranked_for_pick:
        if not _odds_in_band(c.estimated_odds, _ab_min_odds, _ab_max_odds):
            dropped_odds_band += 1
            continue
        if c.dedup_key in local_used:
            dropped_already_used += 1
            continue
        if c.match_id in seen_match_ids_in_slip:
            # Blocks both (a) another leg on the SAME fixture inside
            # THIS slip and (b) any fixture already used today via a
            # previously-placed single or parlay.
            dropped_same_fixture += 1
            continue
        fp = _match_fingerprint(c)
        if fp in local_fps:
            dropped_fingerprint += 1
            continue
        # Simulate adding this leg.
        trial_combined = running_combined * max(1.0001, float(c.estimated_odds or 1.0))
        if trial_combined > parlay_max:
            # Would blow past the safety ceiling.  Skip this candidate
            # and keep looking (a shorter-odds leg may still fit).
            dropped_odds_ceiling += 1
            continue
        picks.append(c)
        unique_fixtures_seen += 1
        local_used.add(c.dedup_key)
        local_fps.add(fp)
        seen_match_ids_in_slip.add(c.match_id)
        running_combined = trial_combined
        if fixed_legs and len(picks) >= parlay_min_legs:
            break
        # Stop once we have the minimum legs AND hit the target.
        if len(picks) >= parlay_min_legs and running_combined >= parlay_target:
            break
        if len(picks) >= PARLAY_HARD_CAP_LEGS:
            break

    # Expose the per-reason counters on the envelope so
    # ``/parlay-diagnose`` (and the skip reason below) can report
    # the actual blocker instead of lumping everything into ``used``.
    envelope["parlay_build_counters"] = {
        "ranked_for_pick": len(ranked_for_pick),
        "picks": len(picks),
        "unique_fixtures_in_slip": unique_fixtures_seen,
        "dropped_same_fixture": dropped_same_fixture,
        "dropped_fingerprint": dropped_fingerprint,
        "dropped_already_used": dropped_already_used,
        "dropped_odds_ceiling": dropped_odds_ceiling,
        "dropped_odds_band": dropped_odds_band,
        "autobet_min_odds": _ab_min_odds,
        "autobet_max_odds": _ab_max_odds,
        "running_combined": round(running_combined, 4),
        "parlay_min_legs": parlay_min_legs,
        "parlay_target": parlay_target,
        "parlay_max": parlay_max,
        "parlay_fixed_legs": fixed_legs,
    }

    confirmed_true_count = sum(1 for c in picks if c in available_true)
    # Case (c) — not enough legs even reach the minimum.
    if len(picks) < parlay_min_legs:
        reason = (
            f"parlay_mode: only {len(picks)}/{parlay_min_legs} eligible "
            f"candidates from different matches (ranked={len(ranked)}, "
            f"used={len(used)}, "
            f"dropped_blacklisted={dropped_blacklisted}, "
            f"dropped_market_line={dropped_market_line}, "
            f"dropped_unknown_league={dropped_unknown_league}, "
            f"dropped_unavailable_on_betway={dropped_unavailable})"
        )
        # 2026-11-13 — surface the parlay-build per-reason counters so
        # "two survivors, three candidates" is immediately decodable
        # as duplicate-fixture vs fingerprint vs odds-ceiling instead
        # of invisible inside ``used``.
        counters = envelope.get("parlay_build_counters") or {}
        build_reasons = {
            k: counters.get(k, 0) for k in (
                "dropped_same_fixture", "dropped_fingerprint",
                "dropped_already_used", "dropped_odds_ceiling",
                "dropped_odds_band",
            ) if counters.get(k, 0)
        }
        if build_reasons:
            reason += f" — parlay-build dropped {build_reasons}"
        # Surface the "only Betway-eligible leagues" filter's
        # contribution so the user can see WHY their ranked pool shrank.
        # (``betway_filter_removed`` is populated by a league-level
        # pre-rank filter upstream of this function — the wording below
        # now says "pre-rank" to disambiguate from the post-rank
        # availability loop above, which uses ``dropped_*``.)
        bfr = envelope.get("betway_filter_removed_count") or 0
        bfr_reasons = envelope.get("betway_filter_removed") or {}
        if bfr:
            reason += (
                f" — betway-eligible-leagues pre-rank filter removed "
                f"{bfr} candidate(s) ({bfr_reasons})"
            )
        if not ranked:
            hint = _stake_floor_hint(cfg)
            if hint:
                reason += f" — {hint}"
        envelope["skip_reason"] = reason
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    # Case (b) — we have ≥ parlay_min_legs but either hit the hard
    # cap or exhausted candidates WITHOUT reaching the target odds.
    if not fixed_legs and running_combined < parlay_target:
        envelope["skip_reason"] = (
            f"parlay_mode: combined odds {running_combined:.2f} did not "
            f"reach target {parlay_target:.2f} after {len(picks)} legs "
            f"(hard cap {PARLAY_HARD_CAP_LEGS}); refusing to place a "
            f"slip beneath the configured target"
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    # If none of the picks are Betway-confirmed, skip this tick entirely —
    # we'd be gambling the whole slip on unverified listings.
    if confirmed_true_count < len(picks) and confirmed_true_count == 0 and dropped_unavailable:
        envelope["skip_reason"] = (
            f"parlay_mode: 0/{len(picks)} picks confirmed available on Betway "
            f"(dropped_unavailable_on_betway={dropped_unavailable}); "
            f"waiting for availability refresh"
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    envelope["candidate"] = {
        "mode": "parlay",
        "legs": [c.to_dict() for c in picks],
        "combined_odds": round(running_combined, 4),
        "target_odds": parlay_target,
        "hard_cap_legs": PARLAY_HARD_CAP_LEGS,
    }

    # ``autobet_cfg`` was loaded above (Ticket 314737) for the odds band.
    if not autobet_cfg.enabled:
        envelope["skip_reason"] = "auto-bet master kill switch OFF"
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # Build a ParlayRequest and run slip checks. We force the parlay
    # engine's `enabled` + confidence floor to match the autopilot's
    # own thresholds so a user who only configures the Autopilot page
    # doesn't need to also configure the standalone parlay page.
    from parlay_engine import ParlayConfig
    # Grow-till-target: the slip's actual leg count may exceed
    # ``parlay_min_legs``.  Pin the ParlayConfig to the actual size.
    _slip_leg_count = len(picks)
    parlay_cfg = ParlayConfig(
        enabled=True,
        min_legs=_slip_leg_count,
        max_legs=_slip_leg_count,
        min_combined_odds=1.0001,  # autopilot handles its own odds bounds
        max_combined_odds=100000.0,
        min_leg_confidence=cfg.min_confidence,
        min_slip_confidence=0.0,
        max_stake_per_slip=max(cfg.parlay_stake, cfg.max_stake, 1.0),
        daily_slip_loss_stop=cfg.daily_loss_stop,
        duplicate_window_hours=24,
        allow_same_fixture_legs=False,
    )

    legs: List[ParlayLeg] = []
    for c in picks:
        legs.append(ParlayLeg(
            match_id=c.match_id,
            home_team=c.home_team,
            away_team=c.away_team,
            league=c.league,
            country=c.country,
            market_label=c.market_type,
            pick=c.pick_label,
            odds=c.estimated_odds,
            quantum_confidence=c.confidence,
            event_match_confidence=0.95,
            kickoff_utc=_parse_iso(c.kickoff_iso),
            is_live=c.is_live,
            note=f"autopilot parlay (rank_score={c.score:.1f})",
        ))

    req = ParlayRequest(legs=legs, stake=float(cfg.parlay_stake), note="autopilot_parlay")
    verdict = evaluate_parlay(
        req, parlay_cfg, autobet_cfg,
        daily_slip_loss=0.0, duplicate_slip_exists=False,
    )
    dkey = parlay_dedup_key(req.legs, verdict.leg_verdicts)

    slip_id = new_slip_id()
    now = _iso_now()
    doc: Dict[str, Any] = {
        "id": slip_id,
        "user_id": user_id,
        "source": "autopilot",
        "state": AutoBetState.DRAFT.value,
        "timeline": [{"state": AutoBetState.DRAFT.value, "at": now, "note": "autopilot parlay tick"}],
        "legs": [leg.to_dict() for leg in req.legs],
        "leg_verdicts": [
            {"ok": lv.ok, "reasons": lv.reasons,
             "canonical_market_key": lv.canonical_market_key,
             "canonical_side": lv.canonical_side}
            for lv in verdict.leg_verdicts
        ],
        "selections": to_betway_selections(req),
        "dedup_key": dkey,
        "stake": req.stake,
        "combined_odds": verdict.combined_odds,
        "slip_confidence_pct": verdict.slip_confidence_pct,
        "guard_reasons": verdict.reasons,
        "betway_bet_id": None,
        "settlement": None,
        "created_at": now,
        "updated_at": now,
        "placed_at": None,
        "note": "autopilot_parlay",
        # Iter 242 — flag read by the parlay worker so the Playwright
        # runner enforces all-or-nothing placement.
        "require_all_legs": True,
    }

    if not verdict.ok:
        doc["state"] = AutoBetState.REJECTED.value
        doc["timeline"].append({"state": AutoBetState.REJECTED.value, "note": "parlay risk gates failed", "at": now})
        doc["message"] = _parlay_verdict_message(verdict)
        await db.auto_parlay_slips.insert_one(doc)
        envelope["placed_bet_id"] = slip_id
        envelope["skip_reason"] = f"parlay rejected by risk gates: {doc['message']}"
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    doc["state"] = AutoBetState.QUEUED.value
    doc["timeline"].append({"state": AutoBetState.VALIDATED.value, "note": "parlay risk gates passed", "at": now})
    doc["timeline"].append({"state": AutoBetState.QUEUED.value, "note": "autopilot parlay enqueue", "at": now})
    await db.auto_parlay_slips.insert_one(doc)

    envelope["placed_bet_id"] = slip_id
    envelope["duration_ms"] = int((time.time() - started) * 1000)

    # ── Item (3) — Run with up to 3 attempts per tick ──
    # On ``incomplete_slip`` / ``slip_leg_missing`` the retry replaces
    # ONLY the failed legs with the next-best candidates from a
    # DIFFERENT match (via ``select_next``) and reruns from a clean
    # betslip, mirroring the X5 / Top-20 schedulers.  Never retries
    # when the bet may already have been placed (that path drops to
    # ``needs_review`` via the slip's own state machine).
    asyncio.create_task(_autopilot_parlay_run_with_retry(
        db, slip_id, user_id,
        ranked_for_pick=ranked_for_pick,
        already_used=combined_used,
        already_used_fps=parlay_fps,
        n=len(picks),
    ))
    return envelope


async def _autopilot_parlay_run_with_retry(
    db,
    slip_id: str,
    user_id: str,
    *,
    ranked_for_pick: List["Candidate"],
    already_used: set,
    already_used_fps: set,
    n: int,
    max_attempts: int = 3,
) -> None:
    """Autopilot-only parlay runner with substitution retries.

    Flow per attempt:
      1. Await ``_parlay_worker`` on the current slip (synchronous,
         not fire-and-forget).
      2. Reload the slip; stop if PLACED / NAME_REVIEW / NEEDS_REVIEW
         / UNCERTAIN — only ``incomplete_slip`` or ``slip_leg_missing``
         with no placement risk re-enters the loop.
      3. Build a new candidate pool that excludes the failed legs AND
         every match_id/fingerprint that's already been tried this
         tick.  Call ``select_top_n`` to assemble a brand-new leg set
         (different matches from the failed ones).
      4. Persist a fresh slip row with the new legs, append it to the
         slip's ``retry_chain`` for the UI, and loop.
    """
    from routes.auto_parlay_routes import _parlay_worker
    from auto_bet_engine import bet_may_have_been_placed
    from parlay_engine import (
        ParlayLeg, ParlayRequest, ParlayConfig, evaluate_parlay,
        new_slip_id, parlay_dedup_key, to_betway_selections,
    )

    tried_match_ids: set = {k.split("|", 1)[0] for k in already_used}
    tried_fps: set = set(already_used_fps)
    current_slip_id = slip_id
    retry_chain: List[str] = []

    for attempt in range(1, max_attempts + 1):
        try:
            await _parlay_worker(db, current_slip_id, user_id)
        except Exception:
            logger.exception(
                f"[autopilot_parlay] attempt {attempt} crashed slip={current_slip_id}"
            )
            return

        slip = await db.auto_parlay_slips.find_one(
            {"id": current_slip_id}, {"_id": 0}
        )
        if not slip:
            return

        # Record the failed-leg reasons on this attempt so the History
        # card can surface them (item 5).
        for leg in (slip.get("legs") or []):
            for sk in (slip.get("skipped_selections") or []):
                if (sk.get("home_team") == leg.get("home_team") and
                    sk.get("away_team") == leg.get("away_team")):
                    leg["failure_reason"] = sk.get("reason")
        await db.auto_parlay_slips.update_one(
            {"id": current_slip_id},
            {"$set": {"legs": slip.get("legs") or []}},
        )

        state = slip.get("state")
        stage = slip.get("stage") or ""
        # Terminal states — stop.
        if state in (AutoBetState.PLACED.value, AutoBetState.SETTLED.value,
                     AutoBetState.NAME_REVIEW.value,
                     AutoBetState.NEEDS_REVIEW.value):
            return
        if state == AutoBetState.FAILED.value and bet_may_have_been_placed(
            {"stage": stage, "message": slip.get("message")}
        ):
            # Never retry when the bet may have been placed — park for
            # manual review via the existing needs_review flow.
            await db.auto_parlay_slips.update_one(
                {"id": current_slip_id},
                {"$set": {
                    "state": AutoBetState.NEEDS_REVIEW.value,
                    "message": (
                        slip.get("message") or ""
                    ) + " · parked for manual review (place-bet may have been clicked)",
                }},
            )
            return
        if stage not in ("incomplete_slip", "slip_leg_missing"):
            # Any other failure (odds band, timeout, crash, …) — don't
            # retry on a different fixture, the problem isn't the legs.
            return
        if attempt >= max_attempts:
            return

        # ── Substitute the failed leg(s) with next-best from
        # different matches, mirroring X5/T20's drop-and-replace. ──
        failed_matches = {
            (sk.get("home_team"), sk.get("away_team"))
            for sk in (slip.get("skipped_selections") or [])
        }
        kept_legs = [
            lg for lg in (slip.get("legs") or [])
            if (lg.get("home_team"), lg.get("away_team")) not in failed_matches
        ]
        # Block every match_id/fingerprint we've already tried this tick
        # so retries never substitute in the same losing fixture.
        for lg in (slip.get("legs") or []):
            if lg.get("match_id"):
                tried_match_ids.add(lg["match_id"])
            h = (lg.get("home_team") or "").strip().lower()
            a = (lg.get("away_team") or "").strip().lower()
            ko = lg.get("kickoff_utc") or lg.get("kickoff_iso") or ""
            if h and a:
                tried_fps.add((h, a, str(ko)))

        slots_to_fill = n - len(kept_legs)
        if slots_to_fill <= 0:
            return

        used_keys_this_retry = (
            already_used
            | {f"{mid}|*|*" for mid in tried_match_ids}
        )
        replacement = select_top_n(
            [c for c in ranked_for_pick if c.match_id not in tried_match_ids],
            used_keys_this_retry,
            slots_to_fill,
            already_used_fingerprints=tried_fps,
        )
        if len(replacement) < slots_to_fill:
            # Not enough fresh candidates — stop retrying.
            await db.auto_parlay_slips.update_one(
                {"id": current_slip_id},
                {"$set": {
                    "message": (slip.get("message") or "") +
                    f" · no replacement legs available for retry {attempt + 1}",
                }},
            )
            return

        # Build the next slip from kept + replacement.
        from pydantic import BaseModel  # noqa: F401 (kept for parity)
        now2 = _iso_now()
        new_legs: List[ParlayLeg] = []
        for lg in kept_legs:
            new_legs.append(ParlayLeg(
                match_id=lg.get("match_id"),
                home_team=lg.get("home_team"),
                away_team=lg.get("away_team"),
                league=lg.get("league"),
                country=lg.get("country"),
                market_label=lg.get("market_label"),
                pick=lg.get("pick"),
                odds=lg.get("odds"),
                quantum_confidence=lg.get("quantum_confidence") or 0.0,
                event_match_confidence=lg.get("event_match_confidence") or 0.95,
                kickoff_utc=_parse_iso(lg.get("kickoff_utc") or lg.get("kickoff_iso")),
                is_live=bool(lg.get("is_live")),
                note=f"autopilot parlay retry {attempt + 1} (kept)",
            ))
        for c in replacement:
            new_legs.append(ParlayLeg(
                match_id=c.match_id, home_team=c.home_team, away_team=c.away_team,
                league=c.league, country=c.country,
                market_label=c.market_type, pick=c.pick_label,
                odds=c.estimated_odds,
                quantum_confidence=c.confidence,
                event_match_confidence=0.95,
                kickoff_utc=_parse_iso(c.kickoff_iso),
                is_live=c.is_live,
                note=f"autopilot parlay retry {attempt + 1} (sub)",
            ))

        req = ParlayRequest(legs=new_legs, stake=float(slip.get("stake") or 0),
                            note=f"autopilot_parlay_retry_{attempt + 1}")
        pcfg = ParlayConfig(
            enabled=True, min_legs=n, max_legs=n,
            min_combined_odds=1.0001, max_combined_odds=100000.0,
            min_leg_confidence=0.0, min_slip_confidence=0.0,
            max_stake_per_slip=max(float(slip.get("stake") or 0), 1.0),
            daily_slip_loss_stop=1_000_000.0,
            duplicate_window_hours=24, allow_same_fixture_legs=False,
        )
        autobet_cfg = await _load_autobet_config(db, user_id)
        verdict2 = evaluate_parlay(req, pcfg, autobet_cfg,
                                   daily_slip_loss=0.0, duplicate_slip_exists=False)
        new_id = new_slip_id()
        new_doc = {
            "id": new_id,
            "user_id": user_id,
            "source": "autopilot",
            "state": AutoBetState.QUEUED.value,
            "timeline": [
                {"state": AutoBetState.DRAFT.value, "at": now2,
                 "note": f"autopilot parlay retry {attempt + 1} of {max_attempts}"},
                {"state": AutoBetState.QUEUED.value, "at": now2,
                 "note": "autopilot parlay retry enqueue"},
            ],
            "legs": [leg.to_dict() for leg in req.legs],
            "leg_verdicts": [
                {"ok": lv.ok, "reasons": lv.reasons,
                 "canonical_market_key": lv.canonical_market_key,
                 "canonical_side": lv.canonical_side}
                for lv in verdict2.leg_verdicts
            ],
            "selections": to_betway_selections(req),
            "dedup_key": parlay_dedup_key(req.legs, verdict2.leg_verdicts),
            "stake": req.stake,
            "combined_odds": verdict2.combined_odds,
            "slip_confidence_pct": verdict2.slip_confidence_pct,
            "guard_reasons": verdict2.reasons,
            "betway_bet_id": None,
            "settlement": None,
            "created_at": now2,
            "updated_at": now2,
            "placed_at": None,
            "note": f"autopilot_parlay_retry_{attempt + 1}",
            "require_all_legs": True,
            # Link back to the original slip so the History card can
            # show the retry chain.
            "parent_slip_id": slip_id,
            "retry_attempt": attempt + 1,
        }
        await db.auto_parlay_slips.insert_one(new_doc)
        retry_chain.append(new_id)
        await db.auto_parlay_slips.update_one(
            {"id": slip_id},
            {"$set": {"retry_chain": retry_chain}},
        )
        current_slip_id = new_id
        # Loop and run the new slip.


# ─────────────────────────────────────────────────────────────
# Pydantic payloads
# ─────────────────────────────────────────────────────────────
class AutopilotConfigIn(BaseModel):
    enabled: Optional[bool] = None
    min_confidence: Optional[float] = Field(default=None, ge=50.0, le=100.0)
    kelly_fraction: Optional[float] = Field(default=None, gt=0, le=1.0)
    bankroll: Optional[float] = Field(default=None, gt=0, le=1_000_000)
    min_stake: Optional[float] = Field(default=None, gt=0, le=10000)
    max_stake: Optional[float] = Field(default=None, gt=0, le=10000)
    daily_profit_target: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    daily_loss_stop: Optional[float] = Field(default=None, ge=0, le=1_000_000)
    max_bets_per_day: Optional[int] = Field(default=None, ge=1, le=500)
    scan_interval_minutes: Optional[int] = Field(default=None, ge=1, le=240)
    allowed_markets: Optional[List[str]] = None
    # 2026-12 — per-LABEL disable list.  Validated against
    # AUTOPILOT_MARKET_OPTIONS in the update route so a typo can
    # never slip past.  Empty list = behave exactly as today.
    disabled_market_labels: Optional[List[str]] = None
    kickoff_min_minutes_ahead: Optional[int] = Field(default=None, ge=0, le=240)
    kickoff_max_hours_ahead: Optional[int] = Field(default=None, ge=1, le=48)
    only_betway_eligible_leagues: Optional[bool] = None
    exclude_high_risk: Optional[bool] = None
    # 2026-12 — previously accepted via raw dict fallback but never
    # mapped by Pydantic → silent drop on save.  Explicit fields now.
    include_live_fixtures: Optional[bool] = None
    live_min_minute: Optional[int] = Field(default=None, ge=0, le=120)
    live_max_minute: Optional[int] = Field(default=None, ge=0, le=120)
    # Iter 242 — Parlay mode (OFF by default)
    parlay_mode_enabled: Optional[bool] = None
    parlay_legs: Optional[int] = Field(default=None, ge=2, le=4)
    parlay_stake: Optional[float] = Field(default=None, gt=0, le=10000)
    # 2026-11 (grow-till-target parlay) — target / cap on running
    # combined odds.  Previously accepted via raw dict fallback;
    # explicit fields now so the client always sees validation.
    parlay_target_odds: Optional[float] = Field(default=None, ge=1.01, le=10000.0)
    parlay_max_odds: Optional[float] = Field(default=None, ge=1.01, le=10000.0)
    parlay_fixed_legs: Optional[bool] = None


# ─────────────────────────────────────────────────────────────
# Core tick — places exactly one bet (or returns reason it skipped)
# ─────────────────────────────────────────────────────────────
async def run_tick(db, user_id: str, trigger: str = "scheduler") -> Dict[str, Any]:
    """Run one autopilot tick:
      1) load config
      2) check daily stop conditions
      3) load today's schedule
      4) rank candidates
      5) place the top non-dup candidate via auto-bet single flow

    Returns a decision envelope the caller can log / return.
    """
    started = time.time()
    cfg = await _load_config(db, user_id)
    bets = await _bets_today(db, user_id)
    summary = summarise_day(bets)
    stop, reason = should_stop(cfg, summary)
    envelope: Dict[str, Any] = {
        "trigger": trigger,
        "at": _iso_now(),
        "cfg": cfg.to_dict(),
        "summary": summary.__dict__,
        "placed_bet_id": None,
        "candidate": None,
        "skip_reason": None,
        "duration_ms": 0,
    }
    if stop:
        envelope["skip_reason"] = reason
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # 2026-11 (autopilot safeguard) — same DEGRADED gate as _run_parlay_tick.
    # If the Betway availability cache is degraded, pause the single-bet
    # tick too so we never place against a decimated fixture pool.
    try:
        from betway_availability import is_availability_degraded
        _deg, _deg_reason = is_availability_degraded()
    except Exception:
        _deg, _deg_reason = False, None
    if _deg:
        envelope["skip_reason"] = (
            f"autopilot paused: Betway availability degraded — {_deg_reason}. "
            f"The scraper will auto-resume once a refresh pass reports "
            f"a healthy fixture pool again."
        )
        envelope["degraded"] = True
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # Iter 94 (ticket #288530) — if today already has a bet whose Betway
    # confirmation is uncertain, stop the whole tick rather than just
    # deduping that one match. The real risk isn't re-betting the SAME
    # match (dedup already blocks that) — it's placing a DIFFERENT real
    # bet while an unconfirmed one may already be sitting on Betway
    # unrecorded in the ledger. Mirrors X5 Rollover's needs_review stop.
    if any(b.get("state") == AutoBetState.NEEDS_REVIEW.value for b in bets):
        envelope["skip_reason"] = (
            "needs_review: an earlier bet today may have gone through on "
            "Betway without confirmation — check My Bets before placing "
            "anything else today"
        )
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    today = _today_utc()
    try:
        schedule = await get_day_schedule(db, today, engine="standard")
        payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()
    except Exception as exc:
        envelope["skip_reason"] = f"schedule fetch failed: {exc}"
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    # Iter 90 — merge in live-fixture IDs when the live scanner is on.
    live_ids: set = set()
    if cfg.include_live_fixtures:
        try:
            import os as _os
            api_key = _os.environ.get("RAPIDAPI_KEY", "")
            if api_key:
                from now_playing import get_now_playing
                live = await get_now_playing(db, api_key)
                for m in (live or {}).get("matches", []):
                    fid = m.get("fixture_id")
                    if fid:
                        live_ids.add(int(fid))
        except Exception as live_err:
            logger.warning(f"[autopilot] live fetch failed: {live_err}")

    # 2026-11 — self-learning snapshot (no-op when disabled).  The
    # state loader caches for ~2 min so every tick doesn't re-scan
    # the stats collection.
    try:
        from autopilot_learning import get_learning_state as _get_ls
        learning_state = await _get_ls(db)
    except Exception as e:
        logger.warning(f"[autopilot] learning_state load failed: {e}")
        learning_state = None

    # 2026-12-III — historical hit-rate stats per (market_type, side)
    # so ranker blends the user's confidence with real settled
    # outcomes.  Cache-backed (10 min) so this is cheap on every
    # tick / preview call.
    try:
        history_stats = await _load_history_stats(db)
    except Exception as e:
        logger.warning(f"[autopilot] history_stats load failed: {e}")
        history_stats = {}

    # Only pass the kwarg when we have a state — and fall back if
    # the callee is a test stub that predates this parameter.
    _rc_kwargs = {"live_fixture_ids": live_ids}
    if learning_state is not None:
        _rc_kwargs["learning_state"] = learning_state
    if history_stats:
        _rc_kwargs["history_stats"] = history_stats
    try:
        ranked = rank_candidates(payload, cfg, **_rc_kwargs)
    except TypeError:
        _rc_kwargs.pop("learning_state", None)
        _rc_kwargs.pop("history_stats", None)
        ranked = rank_candidates(payload, cfg, **_rc_kwargs)

    # 2026-02 — Shared eligibility filter (blacklist + conditional
    # Betway whitelist).  Previously inlined here with 100+ lines of
    # closest-match logic; now shared with ``/parlay-diagnose`` so the
    # two paths cannot diverge on WHICH candidates they consider.
    _elig = await _apply_eligibility_filters(db, cfg, ranked)
    # 2026-02 — Report blacklist removals separately and compute the
    # whitelist before/after/removed counts from
    # ``ranked_after_blacklist`` → ``kept`` so
    # ``betway_filter_removed_count`` matches both
    # ``len(dropped_items)`` and ``sum(dropped_by_reason.values())``.
    # Previously the live tick folded blacklist drops into the
    # Betway-filter counters, so operators saw an inflated
    # ``betway_filter_removed_count`` that didn't line up with the
    # itemised ``betway_filter_removed`` bucket.
    _pre_blacklist_count = len(ranked)
    _ranked_after_bl = _elig["ranked_after_blacklist"]
    _kept = _elig["kept"]
    envelope["pre_blacklist_count"] = _pre_blacklist_count
    envelope["after_blacklist_count"] = len(_ranked_after_bl)
    envelope["blacklist_removed_count"] = (
        _pre_blacklist_count - len(_ranked_after_bl)
    )
    ranked = _kept
    if _elig["whitelist_applied"] and _elig["dropped_by_reason"]:
        _wl_before = len(_ranked_after_bl)
        _wl_after = len(_kept)
        _wl_removed = len(_elig["dropped_items"])
        # Invariant (enforced here; verified by
        # test_autopilot_eligibility_reporting_split.py):
        #   _wl_removed
        #       == _wl_before - _wl_after
        #       == sum(_elig["dropped_by_reason"].values())
        logger.info(
            f"[autopilot] betway-supported filter removed "
            f"{_wl_removed} of {_wl_before} "
            f"candidate(s): {_elig['dropped_by_reason']}"
        )
        envelope["betway_filter_before"] = _wl_before
        envelope["betway_filter_after"] = _wl_after
        envelope["betway_filter_removed"] = _elig["dropped_by_reason"]
        envelope["betway_filter_removed_count"] = _wl_removed
        envelope["betway_filter_removed_items"] = _elig["dropped_items"]
    elif _elig["whitelist_applied"]:
        envelope["betway_filter_before"] = len(_ranked_after_bl)
        envelope["betway_filter_after"] = len(_kept)
    used = await _existing_dedup_keys(db, user_id, today)

    # ─── Iter 242: Parlay mode branch ────────────────────────
    # When parlay mode is ON, pick N candidates from DIFFERENT matches
    # and submit them as ONE slip (require_all_legs=True). Counts as a
    # single bet toward the daily cap. OFF by default — leaves the
    # single-bet path below completely untouched.
    if cfg.parlay_mode_enabled:
        return await _run_parlay_tick(
            db, user_id, cfg, today, ranked, used, envelope, started
        )

    cand = select_next(ranked, used)
    if cand is None:
        reason = f"no eligible candidates (ranked={len(ranked)}, used={len(used)})"
        bfr = envelope.get("betway_filter_removed_count") or 0
        bfr_reasons = envelope.get("betway_filter_removed") or {}
        if bfr:
            reason += (
                f" — betway-eligible-leagues pre-rank filter removed "
                f"{bfr} candidate(s) ({bfr_reasons})"
            )
        if not ranked:
            hint = _stake_floor_hint(cfg)
            if hint:
                reason += f" — {hint}"
        envelope["skip_reason"] = reason
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope
    envelope["candidate"] = cand.to_dict()

    # ─── enqueue via the Phase F pipeline ───────────────────
    autobet_cfg = await _load_autobet_config(db, user_id)
    if not autobet_cfg.enabled:
        envelope["skip_reason"] = "auto-bet master kill switch OFF"
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    req = SingleBetRequest(
        match_id=cand.match_id,
        home_team=cand.home_team,
        away_team=cand.away_team,
        league=cand.league,
        country=cand.country or None,
        market_label=cand.market_type,
        pick=cand.pick_label,
        odds=cand.estimated_odds,
        stake=cand.stake,
        quantum_confidence=cand.confidence,
        event_match_confidence=0.95,   # autopilot picks from Betway-eligible leagues
        kickoff_utc=_parse_iso(cand.kickoff_iso),
        is_live=cand.is_live,
        note=f"autopilot{' LIVE' if cand.is_live else ''} (rank_score={cand.score:.1f})",
    )

    open_pos = await db.auto_bet_tickets.count_documents({
        "user_id": user_id,
        "state": {"$in": [
            AutoBetState.VALIDATED.value,
            AutoBetState.QUEUED.value,
            AutoBetState.PLACING.value,
            AutoBetState.PLACED.value,
        ]},
    })
    daily_loss = 0.0  # we rely on autopilot stop; auto-bet gate also enforces its own
    placed_n = await db.auto_bet_tickets.count_documents({
        "user_id": user_id,
        "state": {"$in": [AutoBetState.PLACED.value, AutoBetState.SETTLED.value]},
    })

    verdict = evaluate_risk_gates(
        req, autobet_cfg,
        open_positions=open_pos,
        daily_realised_loss=daily_loss,
        placed_bets_count=placed_n,
        duplicate_exists=False,
    )
    dkey = dedup_key(req.match_id, verdict.canonical_market_key, verdict.canonical_side)

    bet_id = new_bet_id()
    now = _iso_now()
    doc: Dict[str, Any] = {
        "id": bet_id,
        "user_id": user_id,
        "source": "autopilot",
        "state": AutoBetState.DRAFT.value,
        "timeline": [{"state": AutoBetState.DRAFT.value, "at": now, "note": f"autopilot:{trigger}"}],
        "request": {
            "match_id": req.match_id,
            "home_team": req.home_team,
            "away_team": req.away_team,
            "league": req.league,
            "country": req.country,
            "market_label": req.market_label,
            "pick": req.pick,
            "odds": req.odds,
            "stake": req.stake,
            "quantum_confidence": req.quantum_confidence,
            "event_match_confidence": req.event_match_confidence,
            "kickoff_utc": cand.kickoff_iso,
            "is_live": req.is_live,
            "accepted_disclaimer": True,
            "note": req.note,
        },
        "canonical": build_canonical_envelope(req, verdict),
        "dedup_key": dkey,
        "stake": req.stake,
        "odds": req.odds,
        "dry_run": verdict.dry_run,
        "guard_reasons": verdict.reasons,
        "betway_bet_id": None,
        "settlement": None,
        "created_at": now,
        "updated_at": now,
        "placed_at": None,
    }

    if not verdict.ok:
        doc["state"] = AutoBetState.REJECTED.value
        doc["timeline"].append({"state": AutoBetState.REJECTED.value, "note": "risk gates failed", "at": now})
        doc["message"] = "; ".join(verdict.reasons) or "rejected"
        await db.auto_bet_tickets.insert_one(doc)
        envelope["placed_bet_id"] = bet_id
        envelope["skip_reason"] = f"rejected by risk gates: {doc['message']}"
        envelope["duration_ms"] = int((time.time() - started) * 1000)
        return envelope

    doc["state"] = AutoBetState.QUEUED.value
    doc["timeline"].append({"state": AutoBetState.VALIDATED.value, "note": "risk gates passed", "at": now})
    doc["timeline"].append({"state": AutoBetState.QUEUED.value, "note": "autopilot enqueue", "at": now})
    await db.auto_bet_tickets.insert_one(doc)
    envelope["placed_bet_id"] = bet_id
    envelope["duration_ms"] = int((time.time() - started) * 1000)

    # Fire the Playwright worker in the background (reuse Phase F worker)
    from routes.auto_bet_routes import _place_worker
    asyncio.create_task(_place_worker(db, bet_id, user_id, autobet_cfg.dry_run_first_n))

    return envelope


def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────
# Router factory
# ─────────────────────────────────────────────────────────────
async def _kept_balance(db, user_id: str, message: str) -> Dict[str, Any]:
    """The last saved balance and its date, unchanged, with why it wasn't refreshed."""
    old = await db.betway_balance.find_one({"user_id": user_id}, {"_id": 0}) or {}
    return {"user_id": user_id, "balance": old.get("balance"), "currency": old.get("currency"),
            "raw": old.get("raw"), "updated_at": old.get("updated_at"), "source": old.get("source"),
            "stale": True, "message": message}


async def refresh_balance_via_companion(db, user_id: str, betway_url: Optional[str]) -> Dict[str, Any]:
    """Read the Betway header balance through the user's extension (on the
    pod holding their companion link).  An unreadable balance keeps the old
    value and date; 0 or a guess is never saved."""
    import routes.companion_routes as cr
    from balance_capture import capture_balance_from_result
    from betway_bridge import run_bridge_parlay
    req = {"action": "read_balance", "betway_url": betway_url, "selections": []}
    route, owner = await cr.companion_route(user_id)
    if route == "remote":
        res = await cr.dispatch_to_owner(user_id, owner, req, None, runner="bridge")
    else:
        async with cr.user_lock(user_id):
            res = await run_bridge_parlay(None, user_id, req)
    if await capture_balance_from_result(db, user_id, res, source="companion_refresh"):
        doc = await db.betway_balance.find_one({"user_id": user_id}, {"_id": 0}) or {}
        return {**doc, "stale": False, "message": "ok"}
    return await _kept_balance(db, user_id, (res or {}).get("message") or "Balance could not be read.")


def build_autopilot_router(db) -> APIRouter:
    router = APIRouter(prefix="/autopilot", tags=["autopilot"])
    get_current_user = build_auth_deps(db)

    @router.get("/config")
    async def get_config(user=Depends(get_current_user)):
        cfg = await _load_config(db, user["id"])
        return cfg.to_dict()

    @router.post("/config")
    async def update_config(payload: AutopilotConfigIn, user=Depends(get_current_user)):
        cur = await _load_config(db, user["id"])
        d = cur.to_dict()
        body = payload.model_dump(exclude_unset=True)
        # 2026-12 — reject typo'd market labels so a bad save never
        # silently disables nothing (or everything).
        if "disabled_market_labels" in body:
            from autopilot_engine import AUTOPILOT_MARKET_LABELS
            incoming = [str(x) for x in (body["disabled_market_labels"] or [])]
            bad = [x for x in incoming if x not in AUTOPILOT_MARKET_LABELS]
            if bad:
                raise HTTPException(
                    400,
                    f"unknown market labels: {bad!r} (expected one of "
                    f"{sorted(AUTOPILOT_MARKET_LABELS)})",
                )
            # Guardrail: the UI must refuse to save "no market enabled",
            # but defence-in-depth here too.
            if set(incoming) >= AUTOPILOT_MARKET_LABELS:
                raise HTTPException(
                    400, "at least one market must be enabled",
                )
        for k, v in body.items():
            if v is not None:
                d[k] = v
        if "parlay_target_odds" in body and body["parlay_target_odds"] is None:
            d["parlay_target_odds"] = None  # empty box = no minimum
        if d["min_stake"] > d["max_stake"]:
            raise HTTPException(400, "min_stake must be ≤ max_stake")
        if d.get("parlay_fixed_legs") and int(d.get("parlay_legs") or 3) not in (3, 4):
            raise HTTPException(400, "Fixed leg count needs 3 or 4 legs")
        # 2026-12-III — the checklist is now the SOURCE OF TRUTH for
        # which canonical markets are allowed.  Rebuild
        # ``allowed_markets`` from ``AVAILABLE_AUTOPILOT_MARKETS``
        # minus any canonical key whose every label is disabled.
        # This fixes "Autopilot never shows HT picks": a user ticking
        # HT BTTS No / HT Over 0.5 now carries HT_* into
        # ``allowed_markets`` automatically, so ``rank_candidates``
        # doesn't drop them at the canonical-key gate.
        from autopilot_engine import recompute_allowed_markets
        d["allowed_markets"] = recompute_allowed_markets(
            d.get("disabled_market_labels"),
        )
        if not d["allowed_markets"]:
            raise HTTPException(
                400, "at least one market must be enabled",
            )
        cfg = AutopilotConfig.from_dict(d)
        await _save_config(db, user["id"], cfg)
        # 2026-12 — union any newly-enabled canonical keys into the
        # user's auto-bet allowed_markets so evaluate_risk_gates
        # (auto_bet_engine.py:345) and parlay_engine don't reject
        # the same market.  We ONLY add keys — never remove — so
        # the auto-bet fallback configuration keeps its existing
        # breadth even after a user toggles something off here.
        try:
            await _sync_autobet_allowed_markets(db, user["id"], cfg)
        except Exception as e:
            logger.warning(
                f"[autopilot-config] autobet sync failed uid={user['id']}: {e}"
            )
        return cfg.to_dict()

    @router.get("/market-options")
    async def market_options(user=Depends(get_current_user)):
        """Return the catalogue of market labels the UI renders as
        checkboxes, plus the current enabled/disabled state for
        this user.
        """
        from autopilot_engine import AUTOPILOT_MARKET_OPTIONS
        cfg = await _load_config(db, user["id"])
        disabled = set(cfg.disabled_market_labels or [])
        return {
            "options": [
                {**opt, "enabled": opt["label"] not in disabled}
                for opt in AUTOPILOT_MARKET_OPTIONS
            ],
            "disabled_market_labels": sorted(disabled),
        }

    @router.post("/config/enable")
    async def enable_config(payload: Dict[str, bool] = Body(...), user=Depends(get_current_user)):
        cur = await _load_config(db, user["id"])
        cur.enabled = bool(payload.get("enabled", False))
        await _save_config(db, user["id"], cur)
        return cur.to_dict()

    @router.get("/candidates")
    async def preview_candidates(
        limit: int = Query(50, ge=1, le=500),
        user=Depends(get_current_user),
    ):
        cfg = await _load_config(db, user["id"])
        today = _today_utc()

        # Iter 91 — PREVIEW ONLY. The live scheduler still ranks/bets with the
        # user's own saved `kickoff_max_hours_ahead` (unchanged below). But
        # late in the UTC day, that same window can leave the *preview* empty
        # even though plenty of eligible matches exist a bit further out—
        # confusing users into thinking nothing is configured right. The
        # preview widens its own look-ahead so it keeps showing upcoming
        # picks; it never changes what the bot actually acts on.
        preview_cfg = replace(
            cfg, kickoff_max_hours_ahead=max(cfg.kickoff_max_hours_ahead, 48)
        )

        schedule = await get_day_schedule(db, today, engine="standard")
        payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()
        # 2026-11 — same learning snapshot used by the real tick.
        try:
            from autopilot_learning import get_learning_state as _get_ls
            _ls = await _get_ls(db)
        except Exception:
            _ls = None
        # 2026-12-III — historical hit-rate blend so preview and
        # live tick never diverge on scores.
        try:
            _hs = await _load_history_stats(db)
        except Exception:
            _hs = {}
        ranked = rank_candidates(
            payload, preview_cfg,
            learning_state=_ls,
            history_stats=_hs,
        )
        # Iter 90b — filter blacklisted leagues from preview too
        bl = set()
        try:
            from betway_league_blacklist import all_blacklisted_leagues
            bl = await all_blacklisted_leagues(db) or set()
            if bl:
                ranked = [c for c in ranked if (c.league or "").strip().lower() not in bl]
        except Exception:
            pass
        # If today's widened-window preview is still empty (e.g. right at
        # UTC day rollover), also merge in tomorrow's schedule so the list
        # isn't just blank near the day boundary.
        preview_date = today
        if not ranked:
            tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                next_schedule = await get_day_schedule(db, tomorrow, engine="standard")
                next_payload = (
                    next_schedule.model_dump()
                    if hasattr(next_schedule, "model_dump")
                    else next_schedule.dict()
                )
                next_ranked = rank_candidates(
                    next_payload, preview_cfg,
                    learning_state=_ls,
                    history_stats=_hs,
                )
                if bl:
                    next_ranked = [
                        c for c in next_ranked if (c.league or "").strip().lower() not in bl
                    ]
                if next_ranked:
                    ranked = next_ranked
                    preview_date = tomorrow
            except Exception:
                logger.warning("[autopilot-candidates] next-day fallback failed", exc_info=True)
        used = await _existing_dedup_keys(db, user["id"], preview_date)
        items = []
        for c in ranked[:limit]:
            d = c.to_dict()
            d["already_queued"] = c.dedup_key in used
            items.append(d)

        empty_reason = None
        if not ranked:
            empty_reason = _stake_floor_hint(cfg)
        return {
            "date": preview_date,
            "config": cfg.to_dict(),
            "total_ranked": len(ranked),
            "already_queued": len([c for c in ranked if c.dedup_key in used]),
            "items": items,
            "empty_reason": empty_reason,
        }

    # ─────────────────────────────────────────────────────────────
    # Iter 300 — read-only fixture diagnostic
    # ─────────────────────────────────────────────────────────────
    @router.get("/fixture-diagnostic")
    async def fixture_diagnostic(
        fixture_id: str = Query(..., description="match_id to probe"),
        date_utc: Optional[str] = Query(
            None, description="UTC day YYYY-MM-DD; defaults to today",
        ),
        user=Depends(get_current_user),
    ):
        """Read-only walk-through of the Daily Autopilot pipeline for
        one fixture.  Never places a bet; never writes to any
        collection.

        Each stage returns ``{ok, reason, details}``; the first
        rejection stops the pipeline and is echoed in the response as
        ``first_rejection``.  Preview vs live-tick date differences
        are surfaced on ``date_views``.
        """
        from betway_league_filter import (
            is_league_betway_eligible, league_betway_eligibility_reason,
        )
        from betway_supported_leagues import get_history as _wl_history, verdict as _wl_verdict
        from betway_availability import is_match_available

        now = datetime.now(timezone.utc)
        live_date = now.strftime("%Y-%m-%d")
        target_date = (date_utc or live_date).strip()
        preview_date = target_date

        stages: List[Dict[str, Any]] = []
        first_rejection: Optional[str] = None

        def _add(stage: str, ok: bool, reason: str = "ok", **details):
            nonlocal first_rejection
            entry = {"stage": stage, "ok": bool(ok), "reason": reason, **details}
            stages.append(entry)
            if not ok and first_rejection is None:
                first_rejection = f"{stage}:{reason}"
            return entry

        # ── 1) matches collection ────────────────────────────────
        # Iter 301 — resolve a fixture by any of:
        #   * ``match_id`` (string),
        #   * ``fixture_id`` (numeric or string),
        #   * ``id`` (UUID string / Mongo UUID),
        #   * numeric variant converted to int.
        or_clauses: List[Dict[str, Any]] = [
            {"match_id": fixture_id},
            {"fixture_id": fixture_id},
            {"id": fixture_id},
        ]
        try:
            fid_int = int(str(fixture_id).strip())
            or_clauses += [
                {"fixture_id": fid_int},
                {"match_id": str(fid_int)},
            ]
        except (ValueError, TypeError):
            pass
        match_doc = await db.matches.find_one(
            {"$or": or_clauses},
            {"_id": 0},  # include everything so nested league.* is visible
        )
        _add(
            "matches_collection",
            match_doc is not None,
            "found" if match_doc else "fixture_id_not_in_matches",
            raw={
                k: match_doc.get(k) for k in (
                    "match_id", "fixture_id", "id",
                    "league", "league_name", "country", "league_country",
                    "status", "kickoff_iso", "kickoff_utc",
                )
            } if match_doc else None,
        )
        if match_doc is None:
            return {
                "fixture_id": fixture_id,
                "date_utc": target_date,
                "first_rejection": first_rejection,
                "stages": stages,
                "date_views": {"preview_date": preview_date, "live_date": live_date},
                "aborted": True,
            }

        # Iter 301 — flatten nested ``league`` / ``country`` objects.
        def _lkup(d: Dict[str, Any], *keys) -> Optional[str]:
            for k in keys:
                v = d.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return None

        league_obj = match_doc.get("league") if isinstance(match_doc.get("league"), dict) else None
        country_obj = match_doc.get("country") if isinstance(match_doc.get("country"), dict) else None

        raw_league = (
            _lkup(league_obj, "name", "league_name") if league_obj else None
        ) or _lkup(match_doc, "league", "league_name") or ""
        raw_country = (
            _lkup(league_obj, "country", "country_name") if league_obj else None
        ) or (
            _lkup(country_obj, "name", "country_name") if country_obj else None
        ) or _lkup(match_doc, "country", "league_country") or ""

        home_name_raw = match_doc.get("home_team")
        away_name_raw = match_doc.get("away_team")
        home_name = home_name_raw.get("name") if isinstance(home_name_raw, dict) else (home_name_raw or "")
        away_name = away_name_raw.get("name") if isinstance(away_name_raw, dict) else (away_name_raw or "")
        raw_block = {
            "league": raw_league,
            "country": raw_country,
            "home_team": home_name,
            "away_team": away_name,
            "kickoff": match_doc.get("kickoff_iso") or match_doc.get("kickoff_utc"),
            "status": match_doc.get("status"),
        }

        # ── 2) schedule predictions for the chosen date ──────────
        schedule = await get_day_schedule(db, target_date, engine="standard")
        payload = (
            schedule.model_dump() if hasattr(schedule, "model_dump")
            else schedule.dict()
        )
        sched_leagues = payload.get("leagues") or []
        # Iter 302 — accept numeric or string fixture IDs across all
        # possible fields (match_id / fixture_id / id).
        _wanted_ids = {str(fixture_id), str(match_doc.get("match_id") or ""),
                        str(match_doc.get("fixture_id") or ""),
                        str(match_doc.get("id") or "")}
        _wanted_ids.discard("")
        fixture_in_schedule: Optional[Dict[str, Any]] = None
        league_in_schedule: Optional[Dict[str, Any]] = None
        for lg in sched_leagues:
            for fx in lg.get("fixtures") or []:
                fx_ids = {
                    str(fx.get("match_id") or ""),
                    str(fx.get("fixture_id") or ""),
                    str(fx.get("id") or ""),
                }
                fx_ids.discard("")
                if fx_ids & _wanted_ids:
                    fixture_in_schedule = fx
                    league_in_schedule = lg
                    break
            if fixture_in_schedule:
                break
        _add(
            "schedule_predictions",
            fixture_in_schedule is not None,
            "found" if fixture_in_schedule else "fixture_absent_from_schedule",
            raw_league=raw_league,
            raw_country=raw_country,
            schedule_league=(league_in_schedule or {}).get("league_name")
                            if league_in_schedule else None,
            schedule_country=(league_in_schedule or {}).get("league_country")
                             if league_in_schedule else None,
        )
        if fixture_in_schedule is None:
            # Preview widens the window to 48 h; see if TOMORROW's
            # schedule would carry the fixture — that's the preview
            # vs live-tick divergence this diagnostic flags.
            tomorrow = (now + timedelta(days=1)).strftime("%Y-%m-%d")
            try:
                tomorrow_sched = await get_day_schedule(db, tomorrow, engine="standard")
                tpayload = (
                    tomorrow_sched.model_dump()
                    if hasattr(tomorrow_sched, "model_dump")
                    else tomorrow_sched.dict()
                )
                for lg in tpayload.get("leagues") or []:
                    for fx in lg.get("fixtures") or []:
                        fx_ids = {
                            str(fx.get("match_id") or ""),
                            str(fx.get("fixture_id") or ""),
                            str(fx.get("id") or ""),
                        }
                        fx_ids.discard("")
                        if fx_ids & _wanted_ids:
                            preview_date = tomorrow
                            break
            except Exception:
                pass
            # Iter 301 — still run the DOWNSTREAM filters so the
            # operator can see WHY the fixture would drop even if
            # it reached the schedule.  These stages depend only on
            # the match doc + Betway state, not on the schedule.
            cat_ok, cat_reason = league_betway_eligibility_reason(raw_league, raw_country)
            _add(
                "betway_catalog_filter",
                cat_ok,
                cat_reason,
                raw_league=raw_league,
                raw_country=raw_country,
            )
            hist = await _wl_history(db)
            allowed, wl_reason = _wl_verdict(hist, raw_league, raw_country)
            _add(
                "betway_supported_whitelist",
                bool(allowed),
                wl_reason,
                raw_league=raw_league,
                raw_country=raw_country,
            )
            avail = is_match_available(home_name, away_name, raw_league, country=raw_country)
            avail_reason = (
                "listed_fresh" if avail is True
                else "not_listed" if avail is False
                else "availability_unknown_or_stale"
            )
            _add(
                "match_availability",
                avail is True,
                avail_reason,
                home_team=home_name,
                away_team=away_name,
                availability=avail,
            )
            return {
                "fixture_id": fixture_id,
                "date_utc": target_date,
                "first_rejection": first_rejection,
                "stages": stages,
                "date_views": {
                    "preview_date": preview_date, "live_date": live_date,
                    "preview_widens_to_48h": preview_date != live_date,
                },
                "raw": raw_block,
                "aborted": True,
            }

        # ── 3) ranking (confidence / kickoff / markets) ──────────
        cfg = await _load_config(db, user["id"])
        try:
            from autopilot_learning import get_learning_state as _get_ls
            _ls = await _get_ls(db)
        except Exception:
            _ls = None
        ranked = rank_candidates({"leagues": sched_leagues}, cfg, now=now,
                                   learning_state=_ls)
        # Iter 302 — a fixture's match_id in the schedule may be a
        # string while the matches collection stored a numeric
        # fixture_id (or vice versa).  Accept EITHER identifier when
        # mapping ranked candidates back to the probed fixture.
        candidate_ids = {
            str(fixture_id),
            str(match_doc.get("match_id") or ""),
            str(match_doc.get("fixture_id") or ""),
            str(match_doc.get("id") or ""),
            str(fixture_in_schedule.get("match_id") or ""),
            str(fixture_in_schedule.get("fixture_id") or ""),
        }
        candidate_ids.discard("")
        ranked_hit = next(
            (c for c in ranked if str(c.match_id) in candidate_ids),
            None,
        )
        rank_reason = "not_ranked"
        if ranked_hit:
            rank_reason = "ok"
        else:
            # Try to explain why: kickoff gate, confidence, market.
            ko_iso = fixture_in_schedule.get("kickoff_iso") or ""
            from autopilot_engine import _hours_ahead as _ha
            h = _ha(ko_iso, now)
            if h is None:
                rank_reason = "missing_kickoff"
            elif h < (cfg.kickoff_min_minutes_ahead / 60.0):
                rank_reason = "kickoff_too_close"
            elif h > cfg.kickoff_max_hours_ahead:
                rank_reason = "kickoff_too_far"
            else:
                mks = fixture_in_schedule.get("markets") or []
                if not mks:
                    rank_reason = "no_markets"
                else:
                    any_conf_ok = any(
                        float(m.get("confidence") or 0) >= cfg.min_confidence
                        for m in mks
                    )
                    rank_reason = (
                        "below_min_confidence" if not any_conf_ok
                        else "allowed_markets_mismatch"
                    )
        _add(
            "ranking_and_kickoff",
            ranked_hit is not None,
            rank_reason,
            kickoff_iso=fixture_in_schedule.get("kickoff_iso"),
            kickoff_min_minutes_ahead=cfg.kickoff_min_minutes_ahead,
            kickoff_max_hours_ahead=cfg.kickoff_max_hours_ahead,
            min_confidence=cfg.min_confidence,
        )

        # ── 4) Betway catalog filter ─────────────────────────────
        # Iter 301 — surface the ACTUAL live filter reason instead
        # of a synthesised True/False, so the operator can tell
        # "league_not_in_catalog" from "country_excluded".
        cat_ok, cat_reason = league_betway_eligibility_reason(raw_league, raw_country)
        _add(
            "betway_catalog_filter",
            cat_ok,
            cat_reason,
            raw_league=raw_league,
            raw_country=raw_country,
        )

        # ── 5) Betway supported-leagues whitelist ────────────────
        hist = await _wl_history(db)
        allowed, wl_reason = _wl_verdict(hist, raw_league, raw_country)
        _add(
            "betway_supported_whitelist",
            bool(allowed),
            wl_reason,
            raw_league=raw_league,
            raw_country=raw_country,
        )

        # ── 6) fresh match availability ──────────────────────────
        avail = is_match_available(home_name, away_name, raw_league, country=raw_country)
        avail_reason = (
            "listed_fresh" if avail is True
            else "not_listed" if avail is False
            else "availability_unknown_or_stale"
        )
        _add(
            "match_availability",
            avail is True,
            avail_reason,
            home_team=home_name,
            away_team=away_name,
            availability=avail,
        )

        return {
            "fixture_id": fixture_id,
            "date_utc": target_date,
            "first_rejection": first_rejection,
            "stages": stages,
            "date_views": {
                "preview_date": preview_date,
                "live_date": live_date,
                "preview_widens_to_48h": False,
            },
            "raw": raw_block,
            "aborted": first_rejection is not None,
        }

    @router.get("/status")
    async def status(user=Depends(get_current_user)):
        cfg = await _load_config(db, user["id"])
        bets = await _bets_today(db, user["id"])
        summary = summarise_day(bets)
        stop, reason = should_stop(cfg, summary)
        return {
            "config": cfg.to_dict(),
            "today": _today_utc(),
            "summary": summary.__dict__,
            "running": cfg.enabled and not stop,
            "stop_reason": reason or None,
        }

    @router.get("/bets")
    async def bets_today(limit: int = 50, user=Depends(get_current_user)):
        bets = await _bets_today(db, user["id"])
        for b in bets:
            b.pop("screenshot_b64", None)
        # Display-only enrichment: tag each parlay leg + the slip with
        # hit tracker fields (hit/miss/live/pending/void + live score).
        from parlay_tracker import enrich_slips
        bets = await enrich_slips(db, bets)
        return {"date": _today_utc(), "count": len(bets), "items": bets[:limit]}

    @router.get("/history")
    async def bets_history(days: int = 90, user=Depends(get_current_user)):
        """All-time autopilot history grouped by UTC date.

        Returns ``{"days": [{"date", "placed":[], "failed":[], "counts":{}}, ...]}``.
        Classification: a bet counts as *placed* when its state is in
        ``PLACED_STATES`` (bet successfully reached Betway, settled or
        still open), otherwise *failed* (rejected, timeout, name_review,
        needs_review, etc).  Legs are enriched the same way as /bets so
        the hit tracker renders identically.
        """
        from parlay_tracker import enrich_slips

        PLACED_STATES = {"placed", "settled", "won", "lost", "pushed", "void",
                         "cashed_out", "awaiting_settlement"}
        user_id = user["id"]
        # Hard cap days to avoid unbounded scans.
        days = max(1, min(int(days or 90), 365))

        all_bets: List[Dict[str, Any]] = []
        async for d in db.auto_bet_tickets.find(
            {"user_id": user_id, "source": "autopilot"},
            {"_id": 0, "screenshot_b64": 0},
        ).sort("created_at", -1).limit(2000):
            all_bets.append(d)
        async for d in db.auto_parlay_slips.find(
            {"user_id": user_id, "source": "autopilot"},
            {"_id": 0, "screenshot_b64": 0},
        ).sort("created_at", -1).limit(2000):
            d.setdefault("odds", d.get("combined_odds"))
            all_bets.append(d)

        # Group by UTC yyyy-mm-dd of created_at
        groups: Dict[str, Dict[str, Any]] = {}
        for b in all_bets:
            ts = str(b.get("created_at") or "")
            date_key = ts[:10] if len(ts) >= 10 else "unknown"
            g = groups.setdefault(date_key, {
                "date": date_key, "placed": [], "failed": [],
            })
            if str(b.get("state") or "").lower() in PLACED_STATES:
                g["placed"].append(b)
            else:
                g["failed"].append(b)

        # Sort dates desc, trim to `days`, enrich legs.
        ordered = sorted(groups.values(), key=lambda g: g["date"], reverse=True)[:days]
        for g in ordered:
            g["placed"] = await enrich_slips(db, g["placed"])
            g["failed"] = await enrich_slips(db, g["failed"])
            g["counts"] = {"placed": len(g["placed"]),
                           "failed": len(g["failed"]),
                           "total": len(g["placed"]) + len(g["failed"])}
        return {
            "days": ordered,
            "total_days": len(ordered),
            "total_bets": sum(g["counts"]["total"] for g in ordered),
        }

    @router.post("/tick")
    async def manual_tick(user=Depends(get_current_user)):
        env = await run_tick(db, user["id"], trigger="manual")
        # Persist the envelope so the user can inspect the last tick.
        try:
            import copy
            snapshot = copy.deepcopy(env)
            snapshot["user_id"] = user["id"]
            snapshot["persisted_at"] = _iso_now()
            await db.autopilot_tick_log.insert_one(snapshot)
        except Exception:
            pass
        return env

    @router.get("/tick-log")
    async def tick_log(limit: int = 10, user=Depends(get_current_user)):
        """Last N persisted autopilot tick envelopes for this user.

        Each entry carries the full envelope — including
        ``betway_filter_removed_items`` (the per-candidate list of
        games removed by the Betway-supported leagues filter, each
        with the league, country and Betway canonical name).
        """
        limit = max(1, min(int(limit), 50))
        rows = await db.autopilot_tick_log.find(
            {"user_id": user["id"]}, {"_id": 0},
            sort=[("persisted_at", -1)],
        ).to_list(length=limit)
        return {"count": len(rows), "items": rows}

    @router.get("/last-skip")
    async def last_skip(user=Depends(get_current_user)):
        """Most recent envelope where the tick was SKIPPED (no bet placed).

        Convenience endpoint over /tick-log for the common question
        "why did my last parlay tick skip?" — returns the latest row
        with ``skip_reason`` set and ``placed_bet_id`` null, including
        per-candidate drops.
        """
        row = await db.autopilot_tick_log.find_one(
            {"user_id": user["id"],
             "skip_reason": {"$ne": None},
             "placed_bet_id": None},
            {"_id": 0},
            sort=[("persisted_at", -1)],
        )
        if not row:
            return {"found": False}
        return {"found": True, **row}


    @router.get("/parlay-diagnose")
    async def parlay_diagnose(user=Depends(get_current_user)):
        """READ-ONLY dry-run of the current parlay tick's ranking and
        filter pipeline.  Does not enqueue or place any bet.

        Returns the per-candidate verdicts for the Betway-supported
        leagues filter (so each drop shows app-side country / league vs
        the Betway canonical name the system would have expected) and
        the Kelly-sized stake each surviving candidate would receive
        under the user's current config (with a pass/fail check against
        the $25 bookmaker-minimum floor).
        """
        from autopilot_engine import AutopilotConfig, rank_candidates, kelly_stake
        from betway_supported_leagues import _country_key

        MIN_STAKE_FLOOR = 25.0
        today = _today_utc()
        cfg_doc = await db.autopilot_config.find_one(
            {"user_id": user["id"]}, {"_id": 0}
        )
        cfg = AutopilotConfig.from_dict(cfg_doc) if cfg_doc else AutopilotConfig()

        schedule = await get_day_schedule(db, today, engine="standard")
        payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()
        try:
            from autopilot_learning import get_learning_state as _get_ls
            _ls = await _get_ls(db)
        except Exception:
            _ls = None
        ranked_initial = rank_candidates(payload, cfg, learning_state=_ls)

        # 2026-02 — Share the exact eligibility pipeline the live tick
        # runs.  Previously this endpoint ran the Betway-supported
        # whitelist filter UNCONDITIONALLY — so with
        # ``only_betway_eligible_leagues=False`` the diagnose output
        # dropped candidates the live tick would have kept.  The
        # shared helper gates Stage 2 on the toggle and returns empty
        # dropped_items / zero bucket when it's OFF, giving the two
        # paths identical candidate lists.
        _elig = await _apply_eligibility_filters(db, cfg, ranked_initial)
        ranked_after_bl = _elig["ranked_after_blacklist"]
        kept = _elig["kept"]
        dropped_items = _elig["dropped_items"]
        bucket = _elig["dropped_by_reason"]
        wl_rows = _elig["wl_rows"]
        # Country-key audit still needs whitelist rows even when the
        # toggle is OFF (surfaces provider countries missing a row);
        # load them explicitly so the audit survives both modes.
        if not wl_rows:
            try:
                wl_rows = [r async for r in db.betway_supported_leagues.find({}, {"_id": 0})]
            except Exception:
                wl_rows = []

        kept_items: List[Dict[str, Any]] = []
        # 2026-11-13 (Task 4 — by_mid collision) — preserve the
        # original ``Candidate`` objects alongside the display dicts
        # so the sim loop can look each candidate up by index, not
        # by ``match_id``.  The old ``by_mid = {c.match_id: c}``
        # dict silently discarded every market after the first when
        # two picks shared a match_id (Candidate A on BTTS, B on
        # 1X2 for the same fixture): the dict kept only the LAST
        # market, so the sim would report A's match_id as picked
        # but use B's odds.
        kept_candidates: List[Any] = []  # parallel to kept_items
        # 2026-11-13 — extend diagnose with the post-rank Betway
        # availability verdicts AND a simulation of the parlay-build
        # loop so operators can see which specific stage dropped each
        # candidate instead of guessing from the aggregate ``used=``.
        try:
            from betway_availability import (
                is_match_available, is_market_line_available,
                cache_status,
            )
        except Exception:  # pragma: no cover
            is_match_available = None
            is_market_line_available = None
            cache_status = None
        for c in kept:
            stake = kelly_stake(
                c.confidence, c.estimated_odds, cfg.bankroll, cfg.kelly_fraction,
                cfg.min_stake, cfg.max_stake,
            )
            # Fixture-level cache check (country-scoped).
            fixture_v: Optional[bool] = None
            if is_match_available is not None:
                try:
                    fixture_v = is_match_available(
                        c.home_team, c.away_team, c.league, c.country,
                    )
                except Exception:
                    fixture_v = None
            # Market-line check (exact 1X2 outcome when verifiable).
            market_v: Optional[bool] = None
            if is_market_line_available is not None:
                try:
                    market_v = is_market_line_available(
                        c.home_team, c.away_team, c.league,
                        market_type=c.market_type, pick=c.pick_label,
                        country=c.country,
                    )
                except Exception:
                    market_v = None
            kept_items.append({
                "match_id": c.match_id,
                "home_team": c.home_team,
                "away_team": c.away_team,
                "country": c.country,
                "league": c.league,
                "pick": c.pick_label,
                "market_type": c.market_type,
                "confidence_pct": round(c.confidence, 2),
                "odds": round(c.estimated_odds, 2),
                "kelly_stake_usd": round(stake, 2),
                "passes_25_min": stake >= MIN_STAKE_FLOOR,
                # None = couldn't verify; True / False = confirmed.
                "fixture_available_on_betway": fixture_v,
                "market_line_available_on_betway": market_v,
                # Stable ordinal so the sim can look up THIS exact
                # candidate (and not substitute a different market
                # for the same fixture).
                "_candidate_index": len(kept_candidates),
            })
            kept_candidates.append(c)

        # ── Dry-run of the parlay-build selection loop ────────────
        # Pure replay of the exact dedup / fingerprint / odds-ceiling
        # checks ``_run_parlay_tick`` applies — using the SAME
        # ``Candidate.dedup_key`` attribute (set by autopilot_engine
        # when the candidate is built) AND the SAME live context the
        # tick reads from:
        #
        #   * ``_parlay_leg_dedup_keys_today`` + ``_used_today_set``
        #     — dedup keys already used today by placed singles AND
        #     parlay legs (equivalent to the tick's
        #     ``combined_used``).
        #   * ``_parlay_leg_fingerprints_today`` — fingerprints of
        #     already-published parlay slips (same-day dedup).
        #   * ``parlay_legs`` / ``parlay_target_odds`` /
        #     ``parlay_max_odds`` from the user's live config.
        #   * ``all_blacklisted_leagues`` — already applied upstream
        #     (``ranked_after_bl``), so ``kept`` is blacklist-clean.
        #
        # Previously this block imported a non-existent
        # ``_dedup_key`` helper AND used empty "fresh-start" sets, so
        # the sim could claim a parlay was placeable even when every
        # candidate had already been used earlier today.
        parlay_sim: Optional[Dict[str, Any]] = None
        if cfg.parlay_mode_enabled and kept:
            try:
                from autopilot_engine import _match_fingerprint
                user_id = user["id"]
                # Pull the live dedup context — same reads the tick
                # uses — so the sim mirrors "what would happen now".
                # 2026-11-13 (Task 4) — a failed DB read is reported
                # as ``context_unavailable`` on the sim, NOT silently
                # replaced with an empty set.  Otherwise the sim
                # could claim a parlay was placeable when the live
                # tick would have seen hundreds of already-used
                # dedup keys.
                context_errors: List[str] = []
                try:
                    today_used_singles = await _existing_dedup_keys(db, user_id, today)
                except Exception as _e:
                    today_used_singles = set()
                    context_errors.append(f"existing_dedup_keys: {_e}")
                try:
                    today_parlay_match_keys = await _parlay_leg_dedup_keys_today(
                        db, user_id, today,
                    )
                except Exception as _e:
                    today_parlay_match_keys = set()
                    context_errors.append(f"parlay_leg_dedup_keys_today: {_e}")
                try:
                    today_parlay_fps = await _parlay_leg_fingerprints_today(
                        db, user_id, today,
                    )
                except Exception as _e:
                    today_parlay_fps = set()
                    context_errors.append(f"parlay_leg_fingerprints_today: {_e}")
                # ``combined_used`` in the live tick = singles ∪ parlay
                # leg dedup keys.  Mirror that here so the sim honours
                # same-day limits, not a blank slate.
                today_combined_used = set(today_used_singles) | set(today_parlay_match_keys)

                # ── Context parity with live tick ─────────────────
                # ``_run_parlay_tick`` refuses to build a slip when:
                #   * availability cache is DEGRADED
                #     (``is_availability_degraded`` → True)
                #   * availability cache is STALE / EMPTY
                #     (``cache_status`` → no ``updated_at``,
                #     ``age_s > 3600``, or no leagues populated)
                # The diagnostic must record both as
                # ``context_errors`` so ``would_place`` degrades to
                # ``None`` and ``block_reason`` becomes
                # ``context_unavailable`` — never a confident
                # ``would_place=True`` claim against a pool the live
                # builder would refuse to trust.
                try:
                    from betway_availability import is_availability_degraded
                    _deg, _deg_reason = is_availability_degraded()
                except Exception as _e:
                    _deg, _deg_reason = False, None
                    context_errors.append(f"availability_degraded_check: {_e}")
                if _deg:
                    context_errors.append(
                        f"availability_degraded: {_deg_reason}"
                    )
                cache_ok = False
                if cache_status is not None:
                    try:
                        cs = cache_status() or {}
                        if (
                            cs.get("updated_at")
                            and (cs.get("age_s") is None or cs.get("age_s") <= 3600)
                            and sum(cs.get("leagues", {}).values()) > 0
                        ):
                            cache_ok = True
                    except Exception as _e:
                        cache_ok = False
                        context_errors.append(f"cache_status_check: {_e}")
                if not cache_ok:
                    context_errors.append("cache_stale_or_empty")

                # Daily leg blacklist (per game + market + pick) —
                # parity with ``_run_parlay_tick``.  Previously the
                # diag only applied the league-level blacklist
                # (``all_blacklisted_leagues``) via ``ranked_after_bl``
                # — a FAILED slip's exact market line was invisible
                # here, so the diag could report ``would_place=True``
                # for a leg the live tick would drop the moment the
                # ledger loaded.
                try:
                    from daily_leg_blacklist import (
                        load_today_keys as _bl_load,
                        is_blacklisted as _bl_hit,
                    )
                    _blacklist_keys = await _bl_load(db, user_id)
                except Exception as _e:
                    _blacklist_keys = set()
                    def _bl_hit(*_a, **_k): return False  # type: ignore  # noqa: E301
                    context_errors.append(f"daily_leg_blacklist: {_e}")

                parlay_min_legs = max(2, min(4, int(cfg.parlay_legs or 3)))
                parlay_target = (float(cfg.parlay_target_odds)
                                 if cfg.parlay_target_odds is not None else 1.0)
                parlay_max = float(cfg.parlay_max_odds or 100.0)
                fixed_legs = bool(cfg.parlay_fixed_legs)
                if fixed_legs:
                    parlay_min_legs = max(3, parlay_min_legs)
                # 2026-12 — mirror the live tick's 8-leg hard cap
                # (`_run_parlay_tick` line ~437: PARLAY_HARD_CAP_LEGS = 8).
                # Without this break the diagnostic would keep stacking
                # legs past 8 and report `would_place=True` for slips the
                # live builder refuses to place.  Nine 1.10 legs at target
                # 2.30 is the canonical repro: 1.1**8 = 2.144 < 2.30, so
                # both paths must stop at 8 and emit target_not_reached.
                PARLAY_HARD_CAP_LEGS = 8

                # Replay the availability filter so sim matches live.
                # 2026-11-13 (Task 4) — Carry the Candidate objects by
                # STABLE INDEX, not by ``match_id``.  Two different
                # markets on the same fixture would collide in a
                # ``{match_id: Candidate}`` dict and the sim would
                # report Market A as selected but use Market B's
                # odds/dedup_key.  The ``_candidate_index`` was
                # written on the kept_item alongside its Candidate.
                survivors = [k for k in kept_items
                             if k["fixture_available_on_betway"] is True
                             and k["market_line_available_on_betway"] is not False]

                picks_sim: List[Dict[str, Any]] = []
                dropped_same_fixture = 0
                dropped_fingerprint = 0
                dropped_already_used = 0
                dropped_odds_ceiling = 0
                dropped_odds_band = 0
                dropped_daily_blacklist = 0
                running = 1.0
                # Ticket 314737 — mirror the live builder's per-leg odds band.
                _sim_ab = await _load_autobet_config(db, user_id)
                _sim_min_odds = float(_sim_ab.min_odds)
                _sim_max_odds = float(_sim_ab.max_odds)
                # Seed from the live "already used today" sets so the
                # sim honours same-day limits, not a blank slate.
                local_used: set = set(today_combined_used)
                local_fps: set = set(today_parlay_fps)
                # Any fixture already used today is a same-slip
                # duplicate from the parlay-build loop's perspective
                # ("blocks both a) another leg on the SAME fixture
                # inside THIS slip and b) any fixture already used
                # today via a previously-placed single or parlay").
                seen_ids: set = {k.split("|", 1)[0] for k in today_combined_used}

                for s in survivors:
                    c = kept_candidates[s["_candidate_index"]]
                    # Daily leg blacklist (same check the live tick
                    # applies BEFORE the dedup loop).  A FAILED leg
                    # from an earlier tick on the SAME game + market
                    # + pick stays blocked for the rest of the day.
                    if _blacklist_keys and _bl_hit(
                        _blacklist_keys,
                        home=c.home_team, away=c.away_team,
                        market=c.market_type, pick=c.pick_label,
                    ):
                        dropped_daily_blacklist += 1
                        continue
                    # ``dedup_key`` is a Candidate attribute set by
                    # ``autopilot_engine.build_candidates`` — NOT a
                    # helper on the module; the previous import of
                    # ``_dedup_key`` was broken.
                    if not _odds_in_band(c.estimated_odds, _sim_min_odds, _sim_max_odds):
                        dropped_odds_band += 1
                        continue
                    dk = c.dedup_key
                    if dk in local_used:
                        dropped_already_used += 1
                        continue
                    if c.match_id in seen_ids:
                        dropped_same_fixture += 1
                        continue
                    fp = _match_fingerprint(c)
                    if fp in local_fps:
                        dropped_fingerprint += 1
                        continue
                    trial = running * max(1.0001, float(c.estimated_odds or 1.0))
                    if trial > parlay_max:
                        dropped_odds_ceiling += 1
                        continue
                    picks_sim.append({
                        "match_id": c.match_id,
                        "home_team": c.home_team, "away_team": c.away_team,
                        "league": c.league, "country": c.country,
                        "pick": c.pick_label, "odds": round(float(c.estimated_odds or 0), 3),
                        "cumulative_combined": round(trial, 4),
                    })
                    local_used.add(dk)
                    local_fps.add(fp)
                    seen_ids.add(c.match_id)
                    running = trial
                    if fixed_legs and len(picks_sim) >= parlay_min_legs:
                        break
                    if len(picks_sim) >= parlay_min_legs and running >= parlay_target:
                        break
                    if len(picks_sim) >= PARLAY_HARD_CAP_LEGS:
                        break

                parlay_sim = {
                    "candidates_entering": len(survivors),
                    "already_used_today": len(today_combined_used),
                    "same_day_slip_fingerprints": len(today_parlay_fps),
                    "context_errors": context_errors,
                    "context_available": not context_errors,
                    "parlay_min_legs": parlay_min_legs,
                    "parlay_target": parlay_target,
                    "parlay_max": parlay_max,
                    "parlay_fixed_legs": fixed_legs,
                    "hard_cap_legs": PARLAY_HARD_CAP_LEGS,
                    "picks_chosen": picks_sim,
                    "unique_fixtures_in_slip": len({p["match_id"] for p in picks_sim}),
                    "dropped_same_fixture": dropped_same_fixture,
                    "dropped_fingerprint": dropped_fingerprint,
                    "dropped_already_used": dropped_already_used,
                    "dropped_odds_ceiling": dropped_odds_ceiling,
                    "dropped_odds_band": dropped_odds_band,
                    "dropped_daily_blacklist": dropped_daily_blacklist,
                    "running_combined": round(running, 4),
                    # 2026-11-13 (Task 4) — a confident
                    # ``would_place=True`` requires the live-context
                    # reads to have succeeded; otherwise the verdict
                    # degrades to None so operators don't trust it.
                    "would_place": (
                        None if context_errors else (
                            len(picks_sim) >= parlay_min_legs
                            and (fixed_legs or running >= parlay_target)
                        )
                    ),
                    "block_reason": (
                        "context_unavailable" if context_errors else (
                            None if (len(picks_sim) >= parlay_min_legs
                                     and (fixed_legs or running >= parlay_target))
                            else ("not_enough_legs" if len(picks_sim) < parlay_min_legs
                                  else "target_not_reached")
                        )
                    ),
                }
            except Exception as _e:  # pragma: no cover
                parlay_sim = {"error": f"simulation_failed: {_e}"}

        # Country-key mapping audit — flag any provider-side country that
        # has no row at all in the whitelist (same shape as USA fix).
        country_audit = []
        seen: Dict[str, str] = {}
        for c in ranked_after_bl:
            raw = (c.country or "").strip()
            if raw and raw not in seen:
                seen[raw] = _country_key(raw)
        for raw, norm in sorted(seen.items()):
            has_row = any(_country_key(r.get("country")) == norm for r in wl_rows)
            country_audit.append({
                "provider_country": raw,
                "normalized_key": norm,
                "whitelist_has_rows": has_row,
            })

        slip_stake = float(cfg.parlay_stake) if cfg.parlay_mode_enabled else None
        # 2026-11-13 — surface cache freshness so operators can tell
        # a "missing_capture_evidence" from a legitimate absence.
        cache_info: Optional[Dict[str, Any]] = None
        try:
            if cache_status is not None:
                cs = cache_status()
                cache_info = {
                    "updated_at": cs.get("updated_at"),
                    "age_s": cs.get("age_s"),
                    "is_stale": cs.get("is_stale"),
                    "leagues_cached": len(cs.get("leagues") or {}),
                    "errors": cs.get("errors") or cs.get("last_errors") or [],
                }
        except Exception:
            cache_info = None
        return {
            "date": today,
            "config": {
                "parlay_mode_enabled": cfg.parlay_mode_enabled,
                "only_betway_eligible_leagues": cfg.only_betway_eligible_leagues,
                "bankroll": cfg.bankroll,
                "kelly_fraction": cfg.kelly_fraction,
                "min_stake": cfg.min_stake,
                "max_stake": cfg.max_stake,
                "parlay_stake": cfg.parlay_stake,
            },
            "counts": {
                "ranked_raw": len(ranked_initial),
                "after_blacklist": len(ranked_after_bl),
                "kept": len(kept),
                "dropped_total": len(dropped_items),
                "dropped_by_reason": bucket,
                # Unique fixtures surfaced separately — a "ranked=11"
                # may represent far fewer distinct matches once same-
                # fixture dedup is applied.
                "unique_fixtures_after_blacklist": len({
                    c.match_id for c in ranked_after_bl
                }),
                "unique_fixtures_kept": len({c.match_id for c in kept}),
            },
            "availability_cache": cache_info,
            "dropped": dropped_items,
            "kept": kept_items,
            "parlay_sim": parlay_sim,
            "parlay_slip": {
                "slip_stake_usd": slip_stake,
                "passes_25_min": (slip_stake is not None and slip_stake >= MIN_STAKE_FLOOR),
            } if cfg.parlay_mode_enabled else None,
            "country_audit": country_audit,
        }


    @router.post("/bets/{bet_id}/resolve-review")
    async def resolve_review(bet_id: str,
                             payload: Dict[str, Any] = Body(default={}),
                             user=Depends(get_current_user)):
        """Resolve a 'needs_review' autopilot bet.

        Body: {"outcome": "placed" | "not_placed"}
          - "placed":     mark PLACED so it's tracked / settled normally.
          - "not_placed": mark REJECTED so dedup is cleared, the match is
                          free to bet again, and Daily Autopilot's
                          "any needs_review today" stop clears.
        """
        outcome = (payload or {}).get("outcome", "").lower()
        if outcome not in ("placed", "not_placed"):
            raise HTTPException(400, "outcome must be 'placed' or 'not_placed'")
        user_id = user["id"]
        now = _iso_now()
        for coll_name in ("auto_bet_tickets", "auto_parlay_slips"):
            coll = db[coll_name]
            existing = await coll.find_one({
                "user_id": user_id,
                "id": bet_id,
                "state": AutoBetState.NEEDS_REVIEW.value,
            })
            if not existing:
                continue
            if outcome == "placed":
                new_state = AutoBetState.PLACED.value
                set_fields = {
                    "state": new_state,
                    "updated_at": now,
                    "placed_at": existing.get("placed_at") or now,
                    "message": "Confirmed placed by user from Needs review.",
                    "user_review_outcome": "placed",
                    "user_reviewed_at": now,
                }
            else:
                new_state = AutoBetState.REJECTED.value
                set_fields = {
                    "state": new_state,
                    "updated_at": now,
                    "message": (
                        "Confirmed NOT placed by user from Needs review — "
                        "match freed for retry; autopilot can resume today."
                    ),
                    "user_review_outcome": "not_placed",
                    "user_reviewed_at": now,
                }
            tl = list(existing.get("timeline") or [])
            tl.append({"state": new_state, "note": f"user resolve-review: {outcome}", "at": now})
            set_fields["timeline"] = tl
            await coll.update_one({"_id": existing["_id"]}, {"$set": set_fields})
            return {
                "ok": True,
                "bet_id": bet_id,
                "state": new_state,
                "source": coll_name,
            }
        raise HTTPException(404, "Needs-review bet not found")

    @router.post("/bets/{bet_id}/resolve-name-review")
    async def resolve_name_review(bet_id: str,
                                   bg: BackgroundTasks,
                                   payload: Dict[str, Any] = Body(default={}),
                                   user=Depends(get_current_user)):
        """Resolve a NAME_REVIEW ticket.

        Body: {"aliases": [{"our_name": "...", "betway_name": "..."}, ...]}

        Saves each (our_name, betway_name) pair in the shared
        ``team_name_aliases`` collection, then retries the bet exactly
        once — but only if kickoff is still further out than the
        kickoff lead (see ``_kickoff_lead_min_for_user``).  Otherwise
        the ticket is marked FAILED with "kicked off before review".
        """
        aliases_in = (payload or {}).get("aliases") or []
        if not isinstance(aliases_in, list) or not aliases_in:
            raise HTTPException(400, "aliases list required")
        # 2026-11 — Refuse betway_name values that fail the shared
        # sanity rule (scoreboard rows / clocks / LIVE markers /
        # esoccer feeds); the slip stays in NAME_REVIEW so the user
        # can pick a real team name.  Rule lives in
        # :func:`team_name_aliases.is_real_team_name` — same helper
        # the live-scrape path uses to filter candidate_games.
        from team_name_aliases import is_real_team_name
        refused: List[Dict[str, str]] = []
        for a in aliases_in:
            on = ((a or {}).get("our_name") or "").strip()
            bn = ((a or {}).get("betway_name") or "").strip()
            if not on or not bn:
                continue
            if on.lower() == bn.lower():
                continue  # "same" path doesn't persist anything anyway
            if not is_real_team_name(bn):
                refused.append({"our_name": on, "betway_name": bn})
        if refused:
            raise HTTPException(
                400,
                {
                    "error": "invalid_betway_name",
                    "message": (
                        "One or more betway_name values look like "
                        "scoreboard rows (scores / match clocks / "
                        "LIVE / HT / FT / esoccer) rather than real "
                        "team names. Pick a real team name from the "
                        "list and resubmit."
                    ),
                    "refused": refused,
                },
            )
        user_id = user["id"]
        now = _iso_now()

        # 1) Find the ticket / slip in whichever collection owns it.
        collection_name = None
        existing = None
        for cn in ("auto_bet_tickets", "auto_parlay_slips"):
            e = await db[cn].find_one({
                "user_id": user_id, "id": bet_id,
                "state": AutoBetState.NAME_REVIEW.value,
            })
            if e:
                collection_name = cn
                existing = e
                break
        if not existing:
            raise HTTPException(404, "Name-review bet not found")

        # 2) Persist the alias pairs (shared across all users).
        from team_name_aliases import upsert_alias
        saved: List[Dict[str, Any]] = []
        for a in aliases_in:
            on = (a or {}).get("our_name") or ""
            bn = (a or {}).get("betway_name") or ""
            if not on.strip() or not bn.strip():
                continue
            if on.strip().lower() == bn.strip().lower():
                # "They match already" → nothing to save, but still
                # retry (user confirmed the names are the same).
                continue
            try:
                d = await upsert_alias(
                    db, our_name=on, betway_name=bn,
                    created_by=user_id, source="name_review",
                )
                saved.append(d)
            except Exception as e:
                logger.warning(f"resolve_name_review alias upsert failed ({on!r}/{bn!r}): {e}")

        # 3) Check kickoff lead and decide: retry or FAILED.
        lead_min = await _kickoff_lead_min_for_user(db, user_id)
        earliest_ko = _earliest_kickoff_dt(existing, collection_name)
        cushion = datetime.now(timezone.utc) + timedelta(minutes=lead_min)
        tl = list(existing.get("timeline") or [])

        if earliest_ko is None or earliest_ko <= cushion:
            # Kicked off before the user got here, OR no kickoff time
            # could be derived — mark FAILED with the exact reason.
            new_state = AutoBetState.FAILED.value
            tl.append({"state": new_state, "note": "kicked off before review", "at": now})
            await db[collection_name].update_one(
                {"_id": existing["_id"]},
                {"$set": {
                    "state": new_state,
                    "updated_at": now,
                    "timeline": tl,
                    "message": "kicked off before review",
                    "name_review_outcome": "expired",
                    "name_review_resolved_at": now,
                    "name_review_aliases_saved": saved,
                }},
            )
            return {
                "ok": True,
                "retried": False,
                "aliases_saved": saved,
                "state": new_state,
                "message": "kicked off before review",
            }

        # Still enough runway: queue a one-shot retry.  Flip state back
        # so the worker's PLACING transition is legal (NAME_REVIEW →
        # PLACING is allowed, but we also want the UI to show the row
        # as actively queued again).
        tl.append({
            "state": AutoBetState.QUEUED.value,
            "note": f"name review resolved → retry (saved {len(saved)} alias(es))",
            "at": now,
        })
        await db[collection_name].update_one(
            {"_id": existing["_id"]},
            {"$set": {
                "state": AutoBetState.QUEUED.value,
                "updated_at": now,
                "timeline": tl,
                "message": "Name review resolved — retrying on Betway.",
                "name_review_outcome": "retry",
                "name_review_resolved_at": now,
                "name_review_aliases_saved": saved,
                "name_review_retried": True,
            }},
        )

        # Dispatch the matching worker.  Imported locally to avoid a
        # circular import at module load time.
        if collection_name == "auto_bet_tickets":
            from routes.auto_bet_routes import _place_worker
            cfg_doc = await db.auto_bet_config.find_one({"user_id": user_id}) or {}
            cfg = AutoBetConfig.from_dict(cfg_doc)
            bg.add_task(_place_worker, db, bet_id, user_id, cfg.dry_run_first_n)
        else:
            from routes.auto_parlay_routes import _parlay_worker
            bg.add_task(_parlay_worker, db, bet_id, user_id)
        return {
            "ok": True,
            "retried": True,
            "aliases_saved": saved,
            "state": AutoBetState.QUEUED.value,
        }

    # ─────────────────────────────────────────────────────────────
    # Re-run with new rules — manual, one-shot rebuild for FAILED
    # parlay slips.  No automatic retry; the user confirms the rebuild
    # in two steps (preview → confirm).  Lives entirely inside the
    # autopilot namespace so scheduling / rollover / single-bet code
    # paths are untouched.
    # ─────────────────────────────────────────────────────────────
    _RERUN_ELIGIBLE_STAGES = {
        "incomplete_slip", "slip_leg_missing",
        "name_review", "open_login", "timeout",
    }

    async def _build_rerun_proposal(db, slip_id: str, user_id: str) -> Dict[str, Any]:
        """Shared core for preview + confirm. Returns a dict with:

        * ``status`` — one of ``not_found``, ``ineligible``, ``may_have_placed``,
          ``already_rerun``, ``not_enough_candidates``, ``ready``.
        * ``slip``   — the loaded source slip (minus binary fields).
        * ``kept_legs`` / ``refill_candidates`` — only on ``ready``.
        * ``combined_odds`` / ``stake`` / ``reason`` — context fields.
        """
        from auto_bet_engine import bet_may_have_been_placed
        from x5_rollover_engine import drop_unplaceable_legs
        try:
            from betway_availability import is_match_available
        except Exception:
            is_match_available = None  # type: ignore

        slip = await db.auto_parlay_slips.find_one(
            {"id": slip_id, "user_id": user_id},
            {"_id": 0, "screenshot_b64": 0},
        )
        if not slip:
            return {"status": "not_found", "slip_id": slip_id}

        state = (slip.get("state") or "").lower()
        stage = (slip.get("stage") or "").lower()
        # Item (1) — only FAILED slips in the whitelisted stages; also
        # match the colloquial "timeout" case where stage is missing but
        # the message indicates it.
        if state != AutoBetState.FAILED.value:
            return {"status": "ineligible", "slip": slip,
                    "reason": f"slip state is {state!r}, re-run only applies to failed slips."}
        is_timeout = ("timeout" in stage) or ("timed out" in (slip.get("message") or "").lower())
        if stage not in _RERUN_ELIGIBLE_STAGES and not is_timeout:
            return {"status": "ineligible", "slip": slip,
                    "reason": f"stage {stage!r} is not re-runnable."}

        # Item (6) — one re-run per failed slip.
        if slip.get("manual_rerun_slip_id"):
            return {"status": "already_rerun", "slip": slip,
                    "reason": "This slip has already been re-run once.",
                    "existing_rerun_slip_id": slip["manual_rerun_slip_id"]}

        # Item (2) — abort if the bet may already have been placed.
        placement_signal = {"stage": slip.get("stage"),
                            "message": slip.get("message") or "",
                            "booking_code": slip.get("booking_code")}
        if bet_may_have_been_placed(placement_signal):
            return {"status": "may_have_placed", "slip": slip,
                    "reason": "Check Betway My Bets first — this slip may have been placed."}

        # Keep legs that were NOT in skipped_selections (same helper the
        # X5/T20 schedulers use).
        all_legs = slip.get("legs") or []
        skipped = slip.get("skipped_selections") or []
        kept_legs = drop_unplaceable_legs(all_legs, skipped)
        failed_matches = [(lg.get("home_team"), lg.get("away_team"))
                          for lg in all_legs
                          if lg not in kept_legs]
        legs_wanted = len(all_legs)
        slots_to_fill = max(0, legs_wanted - len(kept_legs))

        # Load the autopilot config so refill respects the user's
        # kickoff lead time + confidence floor.
        cfg = await _load_config(db, user_id)
        today = _today_utc()

        # Build the candidate pool: today's schedule → rank_candidates
        # → blacklist filter → betway-supported-leagues filter (same as
        # a normal tick).  Fingerprint + match_id dedup against the
        # kept legs is applied afterwards.
        try:
            schedule = await get_day_schedule(db, today, engine="standard")
            payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()
        except Exception as e:
            return {"status": "not_enough_candidates", "slip": slip,
                    "reason": f"schedule fetch failed: {e}",
                    "kept_legs": kept_legs, "refill_candidates": []}

        try:
            from autopilot_learning import get_learning_state as _get_ls
            _ls = await _get_ls(db)
        except Exception:
            _ls = None
        ranked = rank_candidates(payload, cfg, learning_state=_ls)
        # Blacklist + supported leagues (mirror main tick).
        try:
            from betway_league_blacklist import all_blacklisted_leagues
            bl = await all_blacklisted_leagues(db)
            if bl:
                ranked = [c for c in ranked
                          if (c.league or "").strip().lower() not in bl]
        except Exception:
            pass
        if cfg.only_betway_eligible_leagues:
            try:
                from betway_supported_leagues import get_history, verdict
                history = await get_history(db)
                ranked = [c for c in ranked
                          if verdict(history, c.league, c.country)[0]]
            except Exception:
                pass

        # Build fingerprint + match_id blocklist from the kept legs AND
        # the failed matches (so a dropped Hull City leg can't be
        # re-picked under a different market).
        blocked_match_ids: set = set()
        blocked_fps: set = set()
        for lg in all_legs:
            if lg.get("match_id"):
                blocked_match_ids.add(lg["match_id"])
            h = (lg.get("home_team") or "").strip().lower()
            a = (lg.get("away_team") or "").strip().lower()
            ko = lg.get("kickoff_utc") or lg.get("kickoff_iso") or ""
            if h and a:
                blocked_fps.add((h, a, str(ko)))

        # 2026-11 (EFL Trophy fix) — if the availability cache is empty
        # or stale, refuse to refill from unverified data.  Mirror the
        # main-tick guard: treat 'unknown' as 'not available' and bail.
        try:
            from betway_availability import cache_status as _cs
            cs = _cs() or {}
            refill_cache_ok = bool(
                cs.get("updated_at")
                and (cs.get("age_s") is None or cs.get("age_s") <= 3600)
                and sum(cs.get("leagues", {}).values()) > 0
            )
        except Exception:
            refill_cache_ok = False
        if not refill_cache_ok:
            return {"status": "not_enough_candidates", "slip": slip,
                    "reason": (
                        "Betway availability cache is empty or stale "
                        "(>60 min) — refusing to refill from unverified "
                        "games"),
                    "kept_legs": kept_legs, "refill_candidates": [],
                    "failed_matches": failed_matches}

        # Walk ranked candidates, picking only those that are Betway-
        # available (True) — never Unknown, never False.  kickoff lead
        # is already enforced inside rank_candidates via
        # cfg.kickoff_min_minutes_ahead.
        refill: List[Dict[str, Any]] = []
        availability_dropped = 0
        for c in ranked:
            if len(refill) >= slots_to_fill:
                break
            if c.match_id in blocked_match_ids:
                continue
            h = (c.home_team or "").strip().lower()
            a = (c.away_team or "").strip().lower()
            fp = (h, a, c.kickoff_iso or "")
            if fp in blocked_fps:
                continue
            if is_match_available is not None:
                try:
                    v = is_match_available(c.home_team, c.away_team,
                                           c.league, c.country)
                except Exception:
                    v = None
                # EFL Trophy fix — unknown (None) is also "not available"
                # now that we've verified the cache is fresh.
                if v is not True:
                    availability_dropped += 1
                    continue
            refill.append({
                "match_id": c.match_id,
                "home_team": c.home_team,
                "away_team": c.away_team,
                "league": c.league,
                "country": c.country,
                "market_label": c.market_type,
                "pick": c.pick_label,
                "odds": c.estimated_odds,
                "kickoff_utc": c.kickoff_iso,
                "quantum_confidence": c.confidence,
                "is_live": c.is_live,
                "availability": v if is_match_available is not None else None,
                "note": "manual rerun refill",
            })
            blocked_match_ids.add(c.match_id)
            blocked_fps.add(fp)

        if len(refill) < slots_to_fill:
            return {"status": "not_enough_candidates", "slip": slip,
                    "reason": (
                        f"only {len(kept_legs) + len(refill)}/{legs_wanted} eligible "
                        f"legs available after dedup, kickoff-lead and "
                        f"Betway-availability filters (availability_dropped="
                        f"{availability_dropped}, failed_matches="
                        f"{failed_matches})"),
                    "kept_legs": kept_legs,
                    "refill_candidates": refill,
                    "failed_matches": failed_matches}

        combined_odds = 1.0
        for lg in kept_legs:
            combined_odds *= float(lg.get("odds") or 1.0)
        for lg in refill:
            combined_odds *= float(lg.get("odds") or 1.0)

        return {
            "status": "ready",
            "slip": slip,
            "kept_legs": kept_legs,
            "refill_candidates": refill,
            "combined_odds": round(combined_odds, 4),
            "stake": slip.get("stake"),
            "failed_matches": failed_matches,
            "legs_wanted": legs_wanted,
            "availability_dropped": availability_dropped,
        }

    @router.get("/parlay/{slip_id}/legs")
    async def get_autopilot_parlay_legs(
        slip_id: str, user=Depends(get_current_user),
    ):
        """2026-12-II — Slip History page.  Return the legs of the
        logged-in user's Autopilot parlay slip, each enriched with
        ``kickoff_utc`` and a ``started`` boolean looked up by
        ``match_id`` so the Re-add flow can skip already-kicked-off
        legs.
        """
        doc = await db.auto_parlay_slips.find_one(
            {"id": slip_id, "user_id": user["id"]},
            {"_id": 0},
        )
        if not doc:
            raise HTTPException(404, "slip not found")
        raw_legs = doc.get("legs") or []
        match_ids = [lg.get("match_id") for lg in raw_legs if lg.get("match_id")]
        match_rows: Dict[str, Dict[str, Any]] = {}
        if match_ids:
            async for m in db.matches.find(
                {"id": {"$in": match_ids}},
                {"_id": 0, "id": 1, "kickoff_utc": 1, "date": 1,
                 "status": 1, "fixture_id": 1},
            ):
                match_rows[m["id"]] = m
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        legs_out: List[Dict[str, Any]] = []
        for lg in raw_legs:
            mid = lg.get("match_id")
            m = match_rows.get(mid) or {}
            ko = (lg.get("kickoff_utc") or m.get("kickoff_utc")
                   or m.get("date"))
            started = False
            if ko:
                try:
                    started = (str(ko) <= now) or bool(
                        m.get("status") and m["status"] != "NS"
                    )
                except Exception:
                    started = False
            legs_out.append({
                "match_id": mid,
                "fixture_id": lg.get("fixture_id") or m.get("fixture_id"),
                "home_team": lg.get("home_team"),
                "away_team": lg.get("away_team"),
                "league": lg.get("league"),
                "country": lg.get("country"),
                "market_label": lg.get("market_label")
                    or lg.get("market_type"),
                "pick": lg.get("pick"),
                "line": lg.get("line"),
                "odds": lg.get("placed_odds") or lg.get("odds"),
                "confidence": (lg.get("confidence")
                                if lg.get("confidence") is not None
                                else lg.get("quantum_confidence")),
                "kickoff_utc": ko,
                "started": bool(started),
                "match_status": m.get("status"),
                "failure_reason": lg.get("failure_reason"),
                "outcome": lg.get("outcome"),
                "miss_reason": lg.get("miss_reason"),
            })
        return {
            "id": doc["id"],
            "source": "autopilot",
            "status": doc.get("state"),
            "stage": doc.get("stage"),
            "message": doc.get("message"),
            "created_at": doc.get("created_at"),
            "placed_at": doc.get("placed_at"),
            "stake": doc.get("stake"),
            "combined_odds": doc.get("combined_decimal")
                or doc.get("combined_odds"),
            "legs": legs_out,
        }

    @router.post("/parlay/{slip_id}/rerun-preview")
    async def rerun_preview(slip_id: str, user=Depends(get_current_user)):
        """Verify-only preview — returns the proposed rebuilt slip
        without placing anything.  Used by the History card's
        'Re-run with new rules' button."""
        proposal = await _build_rerun_proposal(db, slip_id, user["id"])
        slip = proposal.pop("slip", None)
        if slip is not None:
            # Trim down to what the UI needs
            proposal["original"] = {
                "id": slip.get("id"),
                "state": slip.get("state"),
                "stage": slip.get("stage"),
                "stake": slip.get("stake"),
                "legs": slip.get("legs") or [],
                "skipped_selections": slip.get("skipped_selections") or [],
                "message": slip.get("message"),
                "created_at": slip.get("created_at"),
            }
        return proposal

    @router.post("/parlay/{slip_id}/rerun-confirm")
    async def rerun_confirm(slip_id: str, user=Depends(get_current_user)):
        """Create a new slip from the proposal and run it exactly once
        via the shared :func:`_parlay_worker`.  Linked back to the
        original via ``parent_slip_id`` + ``manual_rerun=True``.
        """
        # 2026-11 reliability — if another placement is in flight we
        # surface it as 409 so the user retries once the slot frees
        # instead of silently queueing a second parallel attempt.
        try:
            from placement_lock import is_placement_in_progress_async
            if await is_placement_in_progress_async():
                raise HTTPException(
                    status_code=409,
                    detail="placement in progress — another Betway slip is "
                           "being placed right now, please retry in a moment",
                )
        except HTTPException:
            raise
        except Exception:
            # Peek failure is non-fatal — proceed; the worker's own
            # lock acquisition will still serialise safely.
            pass
        proposal = await _build_rerun_proposal(db, slip_id, user["id"])
        if proposal.get("status") != "ready":
            raise HTTPException(400, proposal.get("reason") or proposal.get("status"))
        slip = proposal.pop("slip")
        from parlay_engine import (
            ParlayLeg, ParlayRequest, ParlayConfig, evaluate_parlay,
            new_slip_id, parlay_dedup_key, to_betway_selections,
        )
        user_id = user["id"]

        all_new_legs = (proposal["kept_legs"] or []) + (proposal["refill_candidates"] or [])
        new_legs = []
        for lg in all_new_legs:
            new_legs.append(ParlayLeg(
                match_id=lg.get("match_id"),
                home_team=lg.get("home_team"),
                away_team=lg.get("away_team"),
                league=lg.get("league"),
                country=lg.get("country"),
                market_label=lg.get("market_label"),
                pick=lg.get("pick"),
                odds=lg.get("odds") or 1.0,
                quantum_confidence=lg.get("quantum_confidence") or 0.0,
                event_match_confidence=lg.get("event_match_confidence") or 0.95,
                kickoff_utc=_parse_iso(lg.get("kickoff_utc") or lg.get("kickoff_iso")),
                is_live=bool(lg.get("is_live")),
                note=lg.get("note") or "manual rerun",
            ))
        n = len(new_legs)
        stake = float(slip.get("stake") or 0)
        req = ParlayRequest(legs=new_legs, stake=stake,
                            note=f"manual_rerun_{slip_id}")
        pcfg = ParlayConfig(
            enabled=True, min_legs=n, max_legs=n,
            min_combined_odds=1.0001, max_combined_odds=100000.0,
            min_leg_confidence=0.0, min_slip_confidence=0.0,
            max_stake_per_slip=max(stake, 1.0),
            daily_slip_loss_stop=1_000_000.0,
            duplicate_window_hours=0,  # no cross-day dedup — this IS the dedup
            allow_same_fixture_legs=False,
        )
        autobet_cfg = await _load_autobet_config(db, user_id)
        verdict_ = evaluate_parlay(req, pcfg, autobet_cfg,
                                   daily_slip_loss=0.0,
                                   duplicate_slip_exists=False)
        if not verdict_.ok:
            raise HTTPException(400,
                                f"rebuilt slip failed risk gates: {'; '.join(verdict_.reasons)}")

        new_id = new_slip_id()
        now = _iso_now()
        new_doc = {
            "id": new_id,
            "user_id": user_id,
            "source": "autopilot",
            "state": AutoBetState.QUEUED.value,
            "timeline": [
                {"state": AutoBetState.DRAFT.value, "at": now,
                 "note": f"manual re-run of failed slip {slip_id}"},
                {"state": AutoBetState.QUEUED.value, "at": now,
                 "note": "manual re-run enqueued"},
            ],
            "legs": [leg.to_dict() for leg in req.legs],
            "leg_verdicts": [
                {"ok": lv.ok, "reasons": lv.reasons,
                 "canonical_market_key": lv.canonical_market_key,
                 "canonical_side": lv.canonical_side}
                for lv in verdict_.leg_verdicts
            ],
            "selections": to_betway_selections(req),
            "dedup_key": parlay_dedup_key(req.legs, verdict_.leg_verdicts),
            "stake": req.stake,
            "combined_odds": verdict_.combined_odds,
            "slip_confidence_pct": verdict_.slip_confidence_pct,
            "guard_reasons": verdict_.reasons,
            "betway_bet_id": None,
            "settlement": None,
            "created_at": now,
            "updated_at": now,
            "placed_at": None,
            "note": "manual_rerun",
            "require_all_legs": True,  # item (5) — preserved
            "parent_slip_id": slip_id,
            "manual_rerun": True,
        }
        await db.auto_parlay_slips.insert_one(new_doc)
        # Link the original slip to the new attempt so (6) 'one re-run
        # per failed slip' is enforced going forward.
        await db.auto_parlay_slips.update_one(
            {"id": slip_id, "user_id": user_id},
            {"$set": {"manual_rerun_slip_id": new_id,
                      "manual_rerun_at": now}},
        )
        # Fire the shared worker exactly once — no auto-retry.
        from routes.auto_parlay_routes import _parlay_worker
        asyncio.create_task(_parlay_worker(db, new_id, user_id))
        return {"status": "placed_queued", "new_slip_id": new_id,
                "parent_slip_id": slip_id,
                "combined_odds": verdict_.combined_odds,
                "stake": req.stake,
                "legs": [leg.to_dict() for leg in req.legs]}

    @router.get("/blacklist")
    async def get_blacklist(limit: int = 100, user=Depends(get_current_user)):
        """List currently-tracked Betway league failures (plus which are
        active-blacklisted). Lets the user see which leagues the autopilot
        is auto-skipping."""
        from betway_league_blacklist import list_blacklist_entries, _iso_now as _bl_now
        now = _bl_now()
        items = await list_blacklist_entries(db, limit=limit)
        active = [i for i in items if (i.get("blacklisted_until") or "") > now]
        return {
            "count": len(items),
            "active_count": len(active),
            "items": items,
        }

    @router.post("/blacklist/clear")
    async def clear_blacklist(payload: Dict[str, Any] = Body(default={}),
                              user=Depends(get_current_user)):
        """Clear a specific league (payload={'league_name': 'X'}) or ALL
        when league_name is omitted. Useful when Betway finally lists a
        previously-missing league."""
        league = (payload or {}).get("league_name")
        if league:
            res = await db.betway_league_blacklist.update_one(
                {"league_name": (league or "").strip().lower()},
                {"$set": {"fail_count": 0, "blacklisted_until": None}},
            )
            return {"cleared": 1 if res.modified_count else 0, "league_name": league}
        res = await db.betway_league_blacklist.update_many(
            {}, {"$set": {"fail_count": 0, "blacklisted_until": None}}
        )
        return {"cleared": res.modified_count}

    @router.post("/blacklist/backfill")
    async def backfill_blacklist(user=Depends(get_current_user)):
        """One-shot: walk the last 24h of FAILED auto-bet tickets with
        no_selections stage (ALL users — Betway coverage is global) and
        populate the blacklist. Lets the fix take effect immediately."""
        from betway_league_blacklist import record_failure
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        cutoff = (_dt.now(_tz.utc) - _td(hours=24)).isoformat()
        q = {
            "state": "failed",
            "created_at": {"$gte": cutoff},
            "$or": [
                {"stage": "no_selections"},
                {"message": {"$regex": "not listed on betway", "$options": "i"}},
            ],
        }
        failures_by_league: Dict[str, int] = {}
        cursor = db.auto_bet_tickets.find(q, {"_id": 0, "request": 1, "stage": 1})
        async for b in cursor:
            lg = (b.get("request") or {}).get("league") or ""
            if not lg:
                continue
            failures_by_league[lg] = failures_by_league.get(lg, 0) + 1
            await record_failure(db, lg, b.get("stage") or "no_selections",
                                 home_team=(b.get("request") or {}).get("home_team"),
                                 away_team=(b.get("request") or {}).get("away_team"))
        return {"processed": len(failures_by_league), "by_league": failures_by_league}

    @router.get("/league-review")
    async def league_review(hours: int = 24, user=Depends(get_current_user)):
        """2026-11 (EFL Trophy fix) — list legs that failed with
        ``league_not_found`` / ``country_not_found`` in the last ``hours``
        and, for each, what leagues Betway currently menus for that
        country.  Lets the operator either (a) map the league to its
        real Betway name, or (b) turn it off in the whitelist.
        """
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        hours = max(1, min(int(hours or 24), 168))
        cutoff = (_dt.now(_tz.utc) - _td(hours=hours)).isoformat()

        # Scan BOTH parlay slips and single-bet tickets so the review
        # card picks up every failure path.
        failures: Dict[tuple, Dict[str, Any]] = {}

        async def _collect(cursor, source: str):
            async for d in cursor:
                skipped = d.get("skipped_selections") or []
                # Build (home,away) → league lookup for parlay slips
                leg_lookup: Dict[tuple, str] = {}
                for lg in (d.get("legs") or []):
                    h = (lg.get("home_team") or "").strip().lower()
                    a = (lg.get("away_team") or "").strip().lower()
                    name = (lg.get("league") or "").strip()
                    country = (lg.get("league_country") or lg.get("country") or "").strip()
                    if h and a and name:
                        leg_lookup[(h, a)] = (name, country)
                req = d.get("request") or {}
                req_h = (req.get("home_team") or "").strip().lower()
                req_a = (req.get("away_team") or "").strip().lower()
                if req_h and req_a:
                    leg_lookup[(req_h, req_a)] = (
                        req.get("league") or "",
                        req.get("country") or req.get("league_country") or "",
                    )
                for s in skipped:
                    reason = (s.get("reason") or "").strip().lower()
                    if not any(k in reason for k in
                               ("league_not_found", "country_not_found",
                                "league_404")):
                        continue
                    h = (s.get("home_team") or "").strip().lower()
                    a = (s.get("away_team") or "").strip().lower()
                    name, country = leg_lookup.get((h, a), ("", ""))
                    name = (s.get("league") or name or "").strip()
                    country = (s.get("country") or country or "").strip()
                    key = (name.lower(), country.lower(), reason)
                    row = failures.setdefault(key, {
                        "league": name,
                        "country": country,
                        "reason": reason,
                        "count": 0,
                        "fixtures": [],
                        "last_at": "",
                        "source": source,
                    })
                    row["count"] += 1
                    at = d.get("updated_at") or d.get("created_at") or ""
                    if at > (row["last_at"] or ""):
                        row["last_at"] = at
                    fx = f"{s.get('home_team')} vs {s.get('away_team')}"
                    if fx not in row["fixtures"]:
                        row["fixtures"].append(fx)

        try:
            await _collect(db.auto_parlay_slips.find(
                {"created_at": {"$gte": cutoff},
                 "skipped_selections": {"$exists": True, "$ne": []}},
                {"_id": 0, "skipped_selections": 1, "legs": 1,
                 "created_at": 1, "updated_at": 1},
            ), "parlay")
            await _collect(db.auto_bet_tickets.find(
                {"created_at": {"$gte": cutoff},
                 "skipped_selections": {"$exists": True, "$ne": []}},
                {"_id": 0, "skipped_selections": 1, "request": 1,
                 "created_at": 1, "updated_at": 1},
            ), "single")
        except Exception as e:
            logger.warning(f"league-review scan failed: {e}")

        # For every unique country, fetch the leagues Betway currently
        # menus so the operator can map/switch off.
        try:
            from betway_league_last_seen import leagues_seen_for_country
            country_leagues: Dict[str, List[Dict[str, Any]]] = {}
            for key in failures.keys():
                ctry = key[1]
                if not ctry or ctry in country_leagues:
                    continue
                country_leagues[ctry] = await leagues_seen_for_country(db, ctry)
        except Exception as e:
            logger.warning(f"league-review countries lookup failed: {e}")
            country_leagues = {}

        items = sorted(failures.values(), key=lambda r: r["count"], reverse=True)
        return {
            "hours": hours,
            "cutoff": cutoff,
            "count": len(items),
            "items": items,
            "betway_leagues_by_country": country_leagues,
        }

    @router.get("/pnl-hourly")
    async def pnl_hourly(user=Depends(get_current_user)):
        """Hourly aggregate of today's autopilot bets. 24 buckets 00..23 UTC.
        Used by the Autopilot page sparkline + hourly breakdown table.

        Fields per bucket:
          placed       — count of placed-and-not-rejected bets this hour
          settled_won  — count of settled winners
          settled_lost — count of settled losers
          settled_void — count of settled voids
          staked       — $ staked (every placed bet counts, settled or not)
          returned     — $ paid out by Betway on settled winners/voids
          pnl          — $ realised (returned − staked, settled only)
          cum_pnl      — $ running cumulative realised P&L across the day
        """
        today = _today_utc()
        start_of_day = f"{today}T00:00:00+00:00"
        end_of_day = f"{today}T23:59:59+00:00"
        singles_cursor = db.auto_bet_tickets.find(
            {
                "user_id": user["id"],
                "source": "autopilot",
                "created_at": {"$gte": start_of_day, "$lte": end_of_day},
            },
            {"_id": 0, "created_at": 1, "state": 1, "stake": 1, "odds": 1,
             "settlement": 1},
        )
        # 2026-11 fix — also include autopilot parlay slips.  Each slip
        # has the same stake + settlement.payout shape as singles, so a
        # fully-staked day shows up (previously parlay slips were
        # silently missing from the hourly breakdown).
        slips_cursor = db.auto_parlay_slips.find(
            {
                "user_id": user["id"],
                "source": "autopilot",
                "created_at": {"$gte": start_of_day, "$lte": end_of_day},
            },
            {"_id": 0, "created_at": 1, "state": 1, "stake": 1,
             "combined_odds": 1, "settlement": 1},
        )
        buckets = [
            {"hour": h, "placed": 0, "settled_won": 0, "settled_lost": 0,
             "settled_void": 0, "staked": 0.0, "returned": 0.0,
             "pnl": 0.0, "cum_pnl": 0.0}
            for h in range(24)
        ]

        def _ingest(doc):
            ts = doc.get("created_at") or ""
            try:
                hr = int(ts[11:13])
            except Exception:
                return
            if not (0 <= hr <= 23):
                return
            bk = buckets[hr]
            state = (doc.get("state") or "").lower()
            stake = float(doc.get("stake") or 0)
            # Stake is committed the moment the bet reaches Betway.
            # Anything beyond "draft/queued/running/rejected" has had
            # money go out, so it belongs in `staked` for the hour —
            # not just the fraction that's already settled.
            if state in ("placed", "settled", "needs_review", "name_review",
                         "void", "cashed_out", "awaiting_settlement"):
                bk["staked"] += stake
            if state == "placed":
                bk["placed"] += 1
            if state == "settled":
                settlement = doc.get("settlement") or {}
                v = (settlement.get("verdict") or "").lower()
                payout = float(settlement.get("payout") or 0)
                bk["returned"] += payout
                if v == "won":
                    bk["settled_won"] += 1
                    bk["pnl"] += (payout - stake)
                elif v == "lost":
                    bk["settled_lost"] += 1
                    bk["pnl"] -= stake
                elif v == "void":
                    bk["settled_void"] += 1
                    # Void: stake refunded ⇒ returned=stake, pnl=0.

        async for d in singles_cursor:
            _ingest(d)
        async for d in slips_cursor:
            _ingest(d)

        # cumulative
        running = 0.0
        for bk in buckets:
            running += bk["pnl"]
            bk["cum_pnl"] = round(running, 2)
            bk["pnl"] = round(bk["pnl"], 2)
            bk["staked"] = round(bk["staked"], 2)
            bk["returned"] = round(bk["returned"], 2)
        return {"date": today, "buckets": buckets}

    # ─────────────────────────────────────────────────────────────
    # Balance widget — live Betway account balance for the dashboard
    # ─────────────────────────────────────────────────────────────
    @router.get("/balance")
    async def get_balance(user=Depends(get_current_user)):
        """Return the latest cached Betway account balance.

        The balance is captured automatically after every successful
        auto-bet placement (via the Playwright worker) and stored in
        `betway_balance`. Use the companion POST endpoint to force a
        fresh read.
        """
        user_id = user["id"] if isinstance(user, dict) else user.id
        doc = await db.betway_balance.find_one({"user_id": user_id}, {"_id": 0})
        if not doc:
            return {
                "balance": None,
                "currency": None,
                "raw": None,
                "updated_at": None,
                "source": None,
                "message": "No balance captured yet — place one auto-bet to seed, or hit POST /refresh.",
            }
        return doc

    @router.post("/balance/refresh")
    async def refresh_balance(user=Depends(get_current_user)):
        """Fire a lightweight Playwright run that logs in and scrapes
        the Betway header balance. Writes to `betway_balance`.

        Blocking (up to ~45s). Prefer the GET endpoint for the UI
        poll loop.
        """
        user_id = user["id"] if isinstance(user, dict) else user.id
        account = await db.betway_accounts.find_one({"user_id": user_id})
        import routes.companion_routes as _cr
        if await _cr.companion_mode(user_id) == "bridge":
            # Companion users: read the header in their own Betway tab.
            try:
                return await asyncio.wait_for(
                    refresh_balance_via_companion(db, user_id, (account or {}).get("betway_url")),
                    timeout=50)
            except asyncio.TimeoutError:
                return await _kept_balance(db, user_id, "Reading the balance through the extension timed out.")
        if not account:
            raise HTTPException(status_code=400, detail="No Betway account linked")
        try:
            from routes.auto_bet_routes import decrypt_pair
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"decrypt helper missing: {e}")
        try:
            username, password = decrypt_pair(
                account["enc_username"], account["enc_password"]
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Credential decrypt failed: {e}")

        from betway_automation import run_betway_balance_check

        try:
            result = await asyncio.wait_for(
                run_betway_balance_check(
                    username=username,
                    password=password,
                    betway_url=account.get("betway_url"),
                ),
                timeout=60,
            )
        except asyncio.TimeoutError:
            raise HTTPException(status_code=504, detail="Balance check timed out")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Balance check crashed: {e}")

        if not result.get("success"):
            return {
                "balance": None,
                "currency": None,
                "updated_at": _iso_now(),
                "source": "refresh",
                "message": result.get("message") or "Balance read failed",
            }

        doc = {
            "user_id": user_id,
            "balance": result["balance"],
            "currency": result["currency"],
            "raw": result.get("raw"),
            "updated_at": _iso_now(),
            "source": "refresh",
            "message": result.get("message") or "ok",
        }
        await db.betway_balance.update_one(
            {"user_id": user_id}, {"$set": doc}, upsert=True
        )
        doc.pop("_id", None)
        return doc

    # ─────────────────── Autopilot Learning admin ─────────────────

    @router.get("/learning/overview")
    async def learning_overview(user=Depends(get_current_user)):
        """Payload for the Autopilot Learning panel."""
        from autopilot_learning import get_overview
        return await get_overview(db)

    @router.post("/learning/toggle")
    async def learning_toggle(
        body: Dict[str, Any] = Body(...),
        user=Depends(get_current_user),
    ):
        from autopilot_learning import set_enabled
        enabled = bool(body.get("enabled", True))
        return await set_enabled(db, enabled)

    @router.post("/learning/exclusions/restore")
    async def learning_exclusion_restore(
        body: Dict[str, Any] = Body(...),
        user=Depends(get_current_user),
    ):
        from autopilot_learning import restore_exclusion
        pair_id = str(body.get("pair_id") or "").strip()
        if not pair_id:
            raise HTTPException(status_code=400,
                                 detail="pair_id is required")
        out = await restore_exclusion(db, pair_id)
        if not out.get("ok"):
            raise HTTPException(status_code=404,
                                 detail=out.get("reason") or "not_found")
        return out

    @router.post("/learning/rebuild")
    async def learning_rebuild_now(user=Depends(get_current_user)):
        """Admin-triggered manual rebuild — same path the 30-min cron
        uses."""
        from autopilot_learning import run_30m_rebuild
        return await run_30m_rebuild(db)

    return router
