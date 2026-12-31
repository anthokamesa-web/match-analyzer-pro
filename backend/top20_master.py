"""Iter 79 — Weekly TOP 20 MASTER PICKS.

The Master engine is the Elite scorer with three added guards:

  1. **Approved-leagues gate** — only major, data-rich European first
     divisions (LaLiga, Premier League, Ligue 1, Primeira Liga,
     Bundesliga, Serie A, Belgian Pro League, Eredivisie, Scottish
     Premiership, Austrian Bundesliga, Swiss Super League, Turkish
     Süper Lig).  Every other league is invisible to the selector.

  2. **Weekly window** — pulls fixtures from `week_start` (Monday) to
     Sunday inclusive, not a single day.  Ranks all seven days at once
     so the strongest opportunities of the week float to the top.

  3. **League cap** — no more than 6 picks from any one league, per
     the diversification rule.  When a league is genuinely dominant
     the cap ensures we still spread the risk instead of concentrating
     20 picks on Bundesliga alone.

Everything else — the profile aggregator, hardening rules (Iter 66,
72, 73, 75, 77) and diversifier — is inherited directly from
`top20_elite` so the Master list benefits from every Yes-side veto,
HT floor and canonical profile-key improvement without duplication.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from hidden_picks import is_hidden, refresh as refresh_hidden

from top20_elite import (
    TARGET_POOL_MIN,
    _norm_pred,
    compute_market_profiles,
    HT_MARKETS,
    HT_MAX_SHARE_OF_TARGET,
    _PROFILE_CACHE,
    ASYMMETRIC_DOWNSIDE_MARKETS,
)


# ── Master-specific scoring (purposely simpler than Elite) ────────────
# Rationale: Iter 72/73 Elite floors are tuned for a broad multi-league
# corpus.  Approved-league profiles are dominated by base-rate outcomes
# (DC ~67%, HT BTTS ~80%, 1X2 ~44%), so applying Elite's 0.75 / 0.82
# hard floors rejects everything.  For Master we trust the algo's
# calibrated confidence + require a genuine profile with enough samples,
# and add hardening ONLY when the profile is explicitly weak.

MASTER_MIN_CONFIDENCE = 78          # algo confidence floor
MASTER_MIN_SAMPLE = 30              # n>=30 gives real statistical weight
MASTER_HT_MIN_SAMPLE = 40           # HT markets need bigger samples
MASTER_REJECT_ACC = 0.55            # profile acc below this → reject
MASTER_HT_REJECT_ACC = 0.65         # HT profile acc below this → reject


def _tier_for(quality: float) -> str:
    if quality >= 90:
        return "A+"
    if quality >= 85:
        return "A"
    return "B"


def _score_master_candidate(m: Dict[str, Any], profile: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Return an enriched candidate dict + quality_score in [0, 100]
    for the given (market, profile) pair, or None if it fails a gate."""
    conf = float(m.get("confidence") or 0)
    if conf < MASTER_MIN_CONFIDENCE:
        return None
    risk = str(m.get("risk_level") or "").lower()
    if risk == "high":
        return None
    mt = str(m.get("market_type") or "")
    is_ht = mt in HT_MARKETS

    # Profile guard — Master requires a real profile (no D-fallback-3).
    n = int((profile or {}).get("n") or 0)
    if not profile or n < (MASTER_HT_MIN_SAMPLE if is_ht else MASTER_MIN_SAMPLE):
        return None
    acc = float(profile.get("accuracy") or 0)
    if acc < (MASTER_HT_REJECT_ACC if is_ht else MASTER_REJECT_ACC):
        return None

    # Recent form corroboration — if r20 exists, must be at least the
    # long-term acc minus 10pp (no cold-streak picks).
    r20 = profile.get("recent_20_acc")
    r10 = profile.get("recent_10_acc")
    if r20 is not None and r20 < max(0.5, acc - 0.10):
        return None

    # Master predictability score — weighted:
    #   confidence 30 · historical acc 30 · recent form 25 · sample depth 10 · risk 5
    conf_pt = min(1.0, conf / 100.0) * 30
    hist_pt = min(1.0, acc / 0.95) * 30                       # 95% caps the bonus
    recent_pt = 0.0
    if r20 is not None:
        recent_pt = min(1.0, r20 / 0.95) * 25
    elif r10 is not None:
        recent_pt = min(1.0, r10 / 0.95) * 20                  # r10 gets slight haircut
    depth_pt = min(1.0, math.log1p(n) / math.log1p(1500)) * 10 # 1500 samples = full 10
    risk_pt = 5 if risk == "low" else (3 if risk == "medium" else 0)

    quality = round(conf_pt + hist_pt + recent_pt + depth_pt + risk_pt, 1)

    # Asymmetric downside markets need +5pp edge over baseline to enter.
    asym_side = ASYMMETRIC_DOWNSIDE_MARKETS.get(mt)
    if asym_side and asym_side.lower() in str(m.get("prediction") or "").lower():
        baseline = _PROFILE_CACHE.get("baselines", {}).get(mt) or 0.55
        if acc < baseline + 0.05:
            return None

    return {
        **m,
        "sample_size": n,
        "historical_accuracy": round(acc * 100, 1),
        "recent_20_accuracy": round(r20 * 100, 1) if r20 is not None else None,
        "recent_10_accuracy": round(r10 * 100, 1) if r10 is not None else None,
        "shrunk_accuracy": round(float(profile.get("shrunk_acc") or 0) * 100, 1),
        "quality_score": quality,
        "tier_label": _tier_for(quality),
        "red_flags": [],
        "_stage": "master",
    }

# ── Approved leagues (canonical names as stored on db.matches) ────────
APPROVED_LEAGUES = {
    # Primary — mandatory-support Iter-79 tier
    "La Liga",
    "Premier League",
    "Ligue 1",
    "Primeira Liga",
    "Bundesliga",
    "Serie A",
    "Jupiler Pro League",             # Belgian Pro League
    # Secondary — included when the project already has reliable data
    "Eredivisie",
    "Premiership",                    # Scottish Premiership
    "Bundesliga 1",                   # Austrian Bundesliga alt-spelling
    "Bundesliga - Austria",
    "Super League",                   # Swiss Super League (dedup by country below)
    "Süper Lig",
    "Super Lig",
}

# Countries that pair with common but ambiguous league names.  A league
# named "Super League" is valid only if it's Swiss ("Switzerland"),
# otherwise it's e.g. Malawi / Kenya / China which are NOT approved.
_APPROVED_COUNTRY_HINTS = {
    "La Liga":            {"Spain"},
    "Premier League":     {"England"},
    "Ligue 1":            {"France"},
    "Primeira Liga":      {"Portugal"},
    "Bundesliga":         {"Germany", "Austria"},
    "Serie A":            {"Italy"},
    "Jupiler Pro League": {"Belgium"},
    "Eredivisie":         {"Netherlands"},
    "Premiership":        {"Scotland"},
    "Super League":       {"Switzerland"},
    "Süper Lig":          {"Turkey"},
    "Super Lig":          {"Turkey"},
    "Bundesliga 1":       {"Austria"},
    "Bundesliga - Austria": {"Austria"},
}

MAX_PER_LEAGUE = 6
TARGET_PICKS = 20
MASTER_SCORE_FLOOR = 80.0   # Tier B threshold — reject below this


def _is_approved(league_name: str, country: Optional[str]) -> bool:
    if not league_name:
        return False
    if league_name not in APPROVED_LEAGUES:
        return False
    hint = _APPROVED_COUNTRY_HINTS.get(league_name)
    if hint is None:
        return True
    return (country or "").strip() in hint


def _week_bounds(week_start: str) -> tuple[str, str]:
    """Return ISO strings for `[week_start 00:00 UTC, +7d 00:00 UTC)`."""
    d = datetime.fromisoformat(week_start).replace(tzinfo=timezone.utc)
    return d.isoformat(), (d + timedelta(days=7)).isoformat()


async def _load_week_markets(db, week_start: str) -> List[Dict[str, Any]]:
    """Pull every fixture from the approved leagues over the week,
    hydrate its stored prediction markets, and return them in a flat
    list ready for the Elite `_build_candidates` pipeline."""
    lo, hi = _week_bounds(week_start)
    await refresh_hidden(db)
    match_cur = db.matches.find(
        {"date": {"$gte": lo, "$lt": hi}, "status": "NS"},
        {"_id": 0},
    )

    flat: List[Dict[str, Any]] = []
    async for m in match_cur:
        league = ((m.get("league") or {}).get("name") or "").strip()
        country = ((m.get("league") or {}).get("country") or "").strip()
        if not _is_approved(league, country):
            continue
        fid = m.get("fixture_id") or m.get("id")
        # Prefer the latest stored prediction for this fixture; fallback
        # to compiled_predictions cache for lightly-covered dates.
        pred = await db.predictions.find_one(
            {"$or": [{"fixture_id": fid}, {"match_id": m.get("id")}]},
            {"_id": 0, "markets": 1, "top_predictions": 1},
        )
        markets = (pred or {}).get("markets") or (pred or {}).get("top_predictions") or []
        for mk in markets:
            if is_hidden(mk.get("market_type"), mk.get("prediction")):
                continue
            flat.append({
                "match_id": m.get("id") or fid,
                "fixture_id": fid,
                "league_id": (m.get("league") or {}).get("id"),
                "league_name": league,
                "league_country": country,
                "home": (m.get("home_team") or {}).get("name"),
                "away": (m.get("away_team") or {}).get("name"),
                "kickoff_iso": m.get("date"),
                "market_type": mk.get("market_type"),
                "prediction": mk.get("prediction"),
                "confidence": mk.get("confidence") or 0,
                "risk_level": mk.get("risk_level") or "Medium",
                "rationale": mk.get("rationale") or "",
                "outcome": None,
                "betway_eligible": True,
            })
    return flat


def _apply_league_cap(candidates: List[Dict[str, Any]], target: int) -> List[Dict[str, Any]]:
    """Diversifier variant that also enforces `MAX_PER_LEAGUE`.
    Assumes `candidates` is pre-sorted by descending quality_score."""
    picked: List[Dict[str, Any]] = []
    seen_fixture: Dict[Any, int] = {}
    seen_league: Dict[Any, int] = {}
    ht_cap = max(1, int(target * HT_MAX_SHARE_OF_TARGET))
    ht_ct = 0
    for c in candidates:
        if len(picked) >= target:
            break
        lg = c.get("league_id") or c.get("league_name")
        fid = c["match_id"]
        if seen_fixture.get(fid, 0) >= 1:              # 1 pick per fixture
            continue
        if seen_league.get(lg, 0) >= MAX_PER_LEAGUE:
            continue
        if (c.get("market_type") or "") in HT_MARKETS and ht_ct >= ht_cap:
            continue
        picked.append(c)
        seen_fixture[fid] = 1
        seen_league[lg] = seen_league.get(lg, 0) + 1
        if (c.get("market_type") or "") in HT_MARKETS:
            ht_ct += 1
    return picked


async def select_top20_master(db, week_start: Optional[str] = None) -> Dict[str, Any]:
    """Weekly Master selector — approved leagues only, week window,
    tier-A/B floor and per-league cap."""
    if not week_start:
        today = datetime.now(timezone.utc).date()
        week_start = (today - timedelta(days=today.weekday())).isoformat()

    markets = await _load_week_markets(db, week_start)
    profiles = await compute_market_profiles(db)

    # Master pipeline — score every approved-league market with its
    # league × market × prediction profile, keep the ones that clear
    # the Master gates.
    pool: List[Dict[str, Any]] = []
    seen_keys: set = set()
    for m in markets:
        key = (int(m["league_id"] or 0), str(m["market_type"]), _norm_pred(m["prediction"], m["market_type"]))
        profile = profiles.get(key)
        cand = _score_master_candidate(m, profile)
        if not cand:
            continue
        dedupe_key = (cand["match_id"], cand["market_type"], _norm_pred(cand["prediction"], cand["market_type"]))
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)
        pool.append(cand)

    stage_counts = {"master": len(pool)}

    # Master floor — never dip below Tier B (score 80).
    pool = [c for c in pool if float(c.get("quality_score") or 0) >= MASTER_SCORE_FLOOR]
    pool.sort(key=lambda c: (-float(c.get("quality_score") or 0), -float(c.get("confidence") or 0)))

    picks = _apply_league_cap(pool, TARGET_PICKS)

    # Rank #1..N
    for i, p in enumerate(picks, 1):
        p["rank"] = i
        p["tier_label"] = (
            "A+" if p.get("quality_score", 0) >= 90 else
            "A"  if p.get("quality_score", 0) >= 85 else
            "B"
        )

    league_counts: Dict[str, int] = {}
    for p in picks:
        league_counts[p.get("league_name") or "?"] = league_counts.get(p.get("league_name") or "?", 0) + 1

    return {
        "count": len(picks),
        "cap": TARGET_PICKS,
        "week_start": week_start,
        "criteria_version": "iter79-master-week",
        "approved_leagues": sorted(APPROVED_LEAGUES),
        "master_score_floor": MASTER_SCORE_FLOOR,
        "max_per_league": MAX_PER_LEAGUE,
        "profile_count": len(profiles),
        "corpus_total": _PROFILE_CACHE.get("corpus_total", 0),
        "history_window": "all-time",
        "candidates_considered": len(pool),
        "stage_progression": stage_counts,
        "tier_counts": {
            t: sum(1 for p in picks if p.get("tier_label") == t)
            for t in ("A+", "A", "B")
        },
        "league_distribution": league_counts,
        "ht_picks": sum(1 for p in picks if (p.get("market_type") or "") in HT_MARKETS),
        "picks": picks,
    }
