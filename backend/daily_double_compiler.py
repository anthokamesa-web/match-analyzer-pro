"""
Iter 145ai — Daily 2.00x Double Slip compiler.

Builds a curated 3-5 leg accumulator from today's high-confidence
predictions where the combined real bookmaker odds product lands in the
[1.90, 2.20] window so users have an "easy double the money" slip ready
each morning.  Uses the same predictions the rest of the platform
ranks on (no separate algorithm) and only real bookmaker odds fetched
from API-Sports.

Persistence: db.daily_double_slip — one doc per UTC date keyed on date.

Public endpoint: GET /api/daily-double/today returns the doc.
"""
from __future__ import annotations

import itertools
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from hidden_picks import is_hidden, refresh as refresh_hidden

# Iter 83 — Wire the Top-20-Elite (NEW) hardening + scoring into the
# Daily Double so every HT-BTTS-No leg must clear Elite HT floors and
# carry an Elite composite score.  Spirit of the Daily Double is
# preserved (HT-only, HT BTTS No only, 2 legs, ~2.02x combined) — we
# just refuse to combine anything that Elite would refuse to pick.
from top20_elite import (
    compute_market_profiles as _elite_compute_profiles,
    _norm_pred as _elite_norm_pred,
    _composite_score as _elite_composite,
    _penalties as _elite_penalties,
    HT_MARKETS as _ELITE_HT_MARKETS,
    HT_MIN_SAMPLE_HARD_FLOOR as _ELITE_HT_MIN_N,
    HT_MIN_HISTORICAL_ACC_FLOOR as _ELITE_HT_MIN_ACC,
    HT_MIN_SHRUNK_ACC_FLOOR as _ELITE_HT_MIN_SHRUNK,
    HT_MIN_RECENT_20_FLOOR as _ELITE_HT_MIN_R20,
    HT_MIN_RECENT_10_FLOOR as _ELITE_HT_MIN_R10,
    TIER_B_MIN as _ELITE_TIER_B_MIN,
    MIN_HISTORICAL_ACC_HARD_FLOOR as _ELITE_MIN_ACC,
    MIN_SHRUNK_ACC_HARD_FLOOR as _ELITE_MIN_SHRUNK,
    MIN_RECENT_10_HARD_FLOOR as _ELITE_MIN_R10,
)

logger = logging.getLogger("daily_double_compiler")

# Tuning knobs.
TARGET_ODDS = 2.00
TARGET_BAND = (2.00, 3.00)
# Iter 83 — Raised from 65 → 80 to match the Elite "C-acceptable"
# minimum confidence.  The Elite composite score gate does the heavy
# lifting, but keeping the raw confidence floor high stops legs that
# only scored well because of unusual historical support.
MIN_LEG_CONFIDENCE = 80.0
# Iter 83 — Elite composite floor.  Anything below Tier B (70) would
# be a "Tier C or D" leg in the Elite list, which we deliberately
# refuse.  Combined with the HT hard floors this yields a strike-rate
# ceiling that closely tracks the Elite hit-rate.
MIN_ELITE_COMPOSITE = _ELITE_TIER_B_MIN   # = 70
# Iter 83b — Lowered from 1.10 → 1.05.  Now that every leg has been
# scored through the Top-20-Elite (NEW) gate, an ultra-safe leg
# priced at 1.05–1.09 by the market is a corroboration of the Elite
# score — not a reason to drop it.  1.05 = 95.2% implied probability.
MIN_LEG_ODDS = 1.05
MAX_LEG_ODDS = 1.80
MIN_LEGS = 2
MAX_LEGS = 4
CANDIDATE_POOL = 60
MAX_COMBOS = 200_000

# Iter 83b — HT market whitelist.  Iter 145bp restricted the Daily
# Double to HT BTTS No only because there was no per-league safety
# net beyond raw confidence.  With the Elite hardening gate now
# vetting every leg (n≥25 sample, historical ≥ 82%, shrunk ≥ 80%,
# recent-form ≥ 80%, composite ≥ Tier B), we can safely broaden the
# accepted HT market set.  Ensures the slip actually has enough
# candidates to build a 2.00×+ combined double.
#
# HT O/U 0.5 Over stays outright banned — asymmetric downside (a
# single goal in the first minute kills the bet even in a 4-goal
# game).  Elite hardening cannot rescue that risk profile.
_ACCEPTED_HT_ODDS_KEYS = frozenset({
    "ht_btts_no",     # historically the safest HT market
    "ht_btts_yes",    # elite-hardened HT BTTS Yes on high-scoring leagues
    "ht_under_15",    # HT Under 1.5 goals — elite-safe on defensive leagues
    "ht_home",        # HT Home lead when heavy favourite hosts
    "ht_draw",        # HT Draw on cautious matchups
    "ht_away",        # HT Away lead when heavy favourite visits
})
_BANNED_HT_ODDS_KEYS = frozenset({"ht_over_05"})


# Map our internal market labels → the keys returned by odds_fetcher.
_ODDS_KEY = {
    # Full-time markets.
    ("Match Winner", "Home Win"): "home",
    ("Match Winner", "Away Win"): "away",
    ("1X2", "Home Win"): "home",
    ("1X2", "Away Win"): "away",
    ("Both Teams to Score (BTTS)", "Yes"): "btts_yes",
    ("Both Teams to Score (BTTS)", "No"): "btts_no",
    ("BTTS", "Yes"): "btts_yes",
    ("BTTS", "No"): "btts_no",
    ("Over/Under 2.5 Goals", "Over 2.5"): "over_25",
    ("Over/Under 2.5 Goals", "Under 2.5"): "under_25",
    ("Over/Under 2.5", "Over 2.5"): "over_25",
    ("Over/Under 2.5", "Under 2.5"): "under_25",
    # First-half markets (Iter 145ai-v2 — extended odds_fetcher now
    # returns these so the platform's highest-conviction HT picks
    # can enter the safest-combination search).
    ("HT BTTS", "Yes"): "ht_btts_yes",
    ("HT BTTS", "No"): "ht_btts_no",
    ("HT O/U 0.5", "Over 0.5"): "ht_over_05",
    ("HT O/U 0.5", "Under 0.5"): "ht_under_05",
    ("HT O/U 1.5", "Over 1.5"): "ht_over_15",
    ("HT O/U 1.5", "Under 1.5"): "ht_under_15",
    ("HT 1X2", "Home"): "ht_home",
    ("HT 1X2", "Draw"): "ht_draw",
    ("HT 1X2", "Away"): "ht_away",
    ("HT Result", "Home Win"): "ht_home",
    ("HT Result", "Draw"): "ht_draw",
    ("HT Result", "Away Win"): "ht_away",
}


def _odds_key_for(market: str, prediction: str) -> Optional[str]:
    m = (market or "").strip()
    p = (prediction or "").strip()
    if (m, p) in _ODDS_KEY:
        return _ODDS_KEY[(m, p)]
    ml = m.lower()
    pl = p.lower()
    is_ht = ml.startswith("ht ") or "halftime" in ml or "half-time" in ml or "first half" in ml
    # Fuzzy fallback — match on market keywords for robustness.
    if "btts" in ml or "both teams" in ml:
        if "yes" in pl: return "ht_btts_yes" if is_ht else "btts_yes"
        if "no" in pl:  return "ht_btts_no" if is_ht else "btts_no"
    if "0.5" in ml:
        if "over" in pl: return "ht_over_05"
        if "under" in pl: return "ht_under_05"
    if "1.5" in ml and is_ht:
        if "over" in pl: return "ht_over_15"
        if "under" in pl: return "ht_under_15"
    if "2.5" in ml or ("over" in pl and "2.5" in pl) or ("under" in pl and "2.5" in pl):
        if "over" in pl: return "over_25"
        if "under" in pl: return "under_25"
    if ml in {"match winner", "1x2"}:
        if "home" in pl: return "home"
        if "away" in pl: return "away"
    if is_ht and (ml.startswith("ht 1x2") or ml.startswith("ht result")):
        if "home" in pl: return "ht_home"
        if "draw" in pl: return "ht_draw"
        if "away" in pl: return "ht_away"
    return None


async def _candidate_picks(
    db,
    date_str: str,
    exclude_fixture_ids: Optional[List[Any]] = None,
    min_kickoff_iso: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Pull the day's high-confidence picks the platform already ranks
    on — same source the betslip + history pages use.

    Iter 145ar — HT-INTELLIGENCE-ONLY.  The Daily Double is now strictly
    a half-time accumulator: any FT-market candidate (Over/Under 2.5,
    Match Winner, FT BTTS) is filtered out at source.  Same predictions
    feed, same calibration — just the HT subset.

    Args:
        exclude_fixture_ids: fixtures to skip entirely (used by the
            user-driven regenerate flow so successive clicks yield
            different slips without re-rolling the same matches).
        min_kickoff_iso: when set, drops every pick whose kickoff is
            before this ISO timestamp.  Defaults to "now" for the
            regenerate flow so users never get legs already in-play.
    """
    excluded = set(exclude_fixture_ids or [])
    await refresh_hidden(db)
    keys = [
        f"predictions_today_{date_str}",
        f"predictions_tomorrow_{(datetime.fromisoformat(date_str)).strftime('%Y-%m-%d')}",
    ]

    # Iter 83 — Load the Top-20-Elite historical profile bundle up
    # front.  Every HT-BTTS-No candidate is then gated against the
    # exact same league × market × prediction hardening the Elite
    # list uses (HT_MIN_SAMPLE_HARD_FLOOR = 25, HT_MIN_HISTORICAL_ACC
    # = 82%, HT_MIN_SHRUNK = 80%, recent-20/10 ≥ 80%).
    try:
        elite_profiles = await _elite_compute_profiles(db)
    except Exception as e:  # noqa: BLE001
        logger.warning("[double] elite profile bundle unavailable: %s", e)
        elite_profiles = {}

    seen = set()
    out: List[Dict[str, Any]] = []
    for k in keys:
        c = await db.prediction_cache.find_one(
            {"cache_key": k}, {"_id": 0, "predictions": 1}
        )
        for p in (c or {}).get("predictions") or []:
            m = p.get("match") or {}
            fid = m.get("fixture_id") or m.get("id")
            if not fid or fid in seen or fid in excluded:
                continue
            kickoff = m.get("date") or m.get("kickoff") or ""
            if min_kickoff_iso and kickoff and kickoff < min_kickoff_iso:
                continue
            seen.add(fid)
            league_dict = m.get("league") or {}
            league_id = league_dict.get("id") or league_dict.get("league_id")
            for mk in p.get("top_predictions") or p.get("markets") or []:
                conf = float(mk.get("confidence") or 0.0)
                if conf < MIN_LEG_CONFIDENCE:
                    continue
                mt = mk.get("market_type") or mk.get("market") or ""
                pr = mk.get("prediction") or mk.get("pick") or ""
                if is_hidden(mt, pr):
                    continue
                key = _odds_key_for(mt, pr)
                if not key:
                    continue
                # Iter 145ar — HT-ONLY gate.  Drop any FT-market key.
                if not key.startswith("ht_"):
                    continue
                # Iter 83b — HT market whitelist / blacklist.  Elite
                # gate (below) supplies the per-league safety.
                if key in _BANNED_HT_ODDS_KEYS:
                    continue
                if key not in _ACCEPTED_HT_ODDS_KEYS:
                    continue

                # Iter 83 — ELITE HARDENING GATE.  Refuse any leg
                # that the Top-20-Elite selector would refuse.
                # Same league × market × prediction key + same
                # HT floors + Elite composite score requirement.
                if league_id is None or not elite_profiles:
                    continue
                profile_key = (
                    int(league_id),
                    str(mt),
                    _elite_norm_pred(pr, mt),
                )
                profile = elite_profiles.get(profile_key)
                if not profile or profile.get("n", 0) < _ELITE_HT_MIN_N:
                    continue
                if profile.get("accuracy", 0.0) < _ELITE_HT_MIN_ACC:
                    continue
                if profile.get("shrunk_acc", 0.0) < _ELITE_HT_MIN_SHRUNK:
                    continue
                r20 = profile.get("recent_20_acc")
                r10 = profile.get("recent_10_acc")
                if r20 is not None:
                    if r20 < _ELITE_HT_MIN_R20:
                        continue
                elif r10 is not None:
                    if r10 < _ELITE_HT_MIN_R10:
                        continue
                else:
                    # HT market with no recent-form signal — same
                    # Elite rule: never bet HT on faith alone.
                    continue

                # Elite composite (0..100) — Tier B floor enforced.
                market_dict = {
                    "market_type": mt,
                    "prediction": pr,
                    "confidence": conf,
                    "risk_level": mk.get("risk_level") or "",
                }
                composite, breakdown = _elite_composite(market_dict, profile)
                penalty, red_flags = _elite_penalties(market_dict, profile)
                composite = max(0.0, min(100.0, composite - penalty))
                if composite < MIN_ELITE_COMPOSITE:
                    continue

                # Iter 145ai — capture the inline odds the prediction
                # was generated with (real Betway/whoever from API-Sports
                # at compile time).  We'll prefer this over a re-fetch.
                inline_odds = mk.get("odds")
                inline_bookie = mk.get("bookmaker")
                out.append({
                    "fixture_id": fid,
                    "home_team": m.get("home_team") or {},
                    "away_team": m.get("away_team") or {},
                    "league": m.get("league") or {},
                    "kickoff": kickoff,
                    "market": mt,
                    "prediction": pr,
                    "confidence": conf,
                    "_odds_key": key,
                    "_inline_odds": inline_odds,
                    "_inline_bookie": inline_bookie,
                    # Iter 83 — surface Elite signals so the picker + UI
                    # can showcase why the leg qualified.
                    "elite_score": round(composite, 2),
                    "elite_breakdown": breakdown,
                    "elite_red_flags": red_flags,
                    "historical_accuracy": round(profile.get("accuracy", 0.0) * 100, 1),
                    "shrunk_accuracy": round(profile.get("shrunk_acc", 0.0) * 100, 1),
                    "sample_size": profile.get("n", 0),
                    "recent_20_accuracy": None if r20 is None else round(r20 * 100, 1),
                    "recent_10_accuracy": None if r10 is None else round(r10 * 100, 1),
                })
    # Iter 145as → 145bp → 83 — Elite gate leaves at most one qualifying
    # leg per fixture, so we now sort by Elite composite score
    # (with raw confidence as a tie-breaker) instead of raw confidence
    # alone.  Higher elite = closer to Top 20 Elite hit-rate.
    return sorted(out, key=lambda x: (-x["elite_score"], -x["confidence"]))[:CANDIDATE_POOL]


async def _enrich_with_odds(db, picks: List[Dict[str, Any]], api_key: str) -> List[Dict[str, Any]]:
    """Attach real bookmaker odds — prefer the inline odds the prediction
    was generated with (cached at compile time from API-Sports), fall
    back to a live fetch only when missing.  Drops picks whose odds are
    outside the leg band."""
    from odds_fetcher import fetch_real_odds
    import asyncio
    enriched: List[Dict[str, Any]] = []
    for p in picks:
        odds = p.get("_inline_odds")
        bookie = p.get("_inline_bookie") or "API-Sports"
        if not odds:
            fid = p["fixture_id"]
            cached = await db.odds_cache.find_one({"fixture_id": fid}, {"_id": 0})
            odds_doc = (cached or {}).get("odds")
            if not odds_doc:
                try:
                    odds_doc = await asyncio.to_thread(fetch_real_odds, api_key, int(fid))
                except Exception as e:
                    logger.debug("[double] odds fetch failed fid=%s: %s", fid, e)
                    odds_doc = None
                if odds_doc:
                    await db.odds_cache.update_one(
                        {"fixture_id": fid},
                        {"$set": {
                            "fixture_id": fid,
                            "odds": odds_doc,
                            "cached_at": datetime.now(timezone.utc).isoformat(),
                        }},
                        upsert=True,
                    )
            if odds_doc:
                odds = odds_doc.get(p["_odds_key"])
                bookie = odds_doc.get("bookmaker") or bookie
        if not odds:
            continue
        try:
            odds = float(odds)
        except (TypeError, ValueError):
            continue
        if odds < MIN_LEG_ODDS or odds > MAX_LEG_ODDS:
            continue
        enriched.append({
            **p,
            "odds": round(odds, 2),
            "bookmaker": bookie,
        })
    return enriched


def _pick_combination(
    legs: List[Dict[str, Any]],
    diversify: bool = False,
) -> Optional[Dict[str, Any]]:
    """Find the best 2.00x-3.00x combination per the safety policy.

    Iter 145as — adds `diversify` mode used by the user-driven
    Regenerate.  When True, candidate ordering is randomised so the
    search explores different starting points each call, and the top-K
    qualifying combos are pooled and one is picked at random.  In the
    default mode (auto compile) we still return the deterministically
    safest combo so the daily slip is reproducible.

    Also enforces "one leg per fixture per slip" — the candidate pool
    now keeps multiple HT markets per fixture (HT BTTS No, HT O/U 0.5
    Over, …) so the combination search must reject combos that
    double-leg the same match (correlated bookmaker risk).
    """
    legs_sorted = sorted(legs, key=lambda l: -l["confidence"])
    if diversify:
        import random
        legs_sorted = list(legs_sorted)
        random.shuffle(legs_sorted)
    qualifying: List[Tuple[Tuple, float, List[Dict[str, Any]]]] = []
    checked = 0
    for n in range(MIN_LEGS, MAX_LEGS + 1):
        for combo in itertools.combinations(legs_sorted, n):
            checked += 1
            if checked > MAX_COMBOS:
                break
            # Iter 145as — never put two picks from the same fixture
            # on a single slip.  Correlated bookmaker risk.
            fids = [l["fixture_id"] for l in combo]
            if len(set(fids)) != len(fids):
                continue
            prod = 1.0
            for l in combo:
                prod *= l["odds"]
            if prod < TARGET_BAND[0] or prod > TARGET_BAND[1]:
                continue
            min_conf = min(l["confidence"] for l in combo)
            avg_conf = sum(l["confidence"] for l in combo) / n
            # Iter 83 — Prefer combos whose weakest and average Elite
            # composite scores are highest (safer legs first), then
            # fall back on the pre-existing confidence + closeness
            # tie-breakers.
            min_elite = min(float(l.get("elite_score") or 0.0) for l in combo)
            avg_elite = sum(float(l.get("elite_score") or 0.0) for l in combo) / n
            distance = abs(prod - TARGET_BAND[0])
            metric = (
                -round(min_elite, 1),
                -round(avg_elite, 1),
                -round(min_conf, 1),
                -round(avg_conf, 1),
                n,
                round(distance, 3),
            )
            qualifying.append((metric, prod, list(combo)))
        if checked > MAX_COMBOS:
            break
    if not qualifying:
        return None
    qualifying.sort(key=lambda x: x[0])
    if diversify:
        # Pick at random from the top-5 safest qualifying combos so
        # different Regenerate clicks really yield different slips.
        import random
        top_k = qualifying[: min(5, len(qualifying))]
        _, prod, combo = random.choice(top_k)
    else:
        _, prod, combo = qualifying[0]
    return {
        "legs": combo,
        "combined_odds": round(prod, 2),
        "n_legs": len(combo),
        "avg_confidence": round(sum(l["confidence"] for l in combo) / len(combo), 1),
        "min_leg_confidence": round(min(l["confidence"] for l in combo), 1),
        "min_leg_odds": round(min(l["odds"] for l in combo), 2),
        "max_leg_odds": round(max(l["odds"] for l in combo), 2),
    }


async def compile_daily_double(
    db,
    date_str: Optional[str] = None,
    exclude_fixture_ids: Optional[List[Any]] = None,
    min_kickoff_iso: Optional[str] = None,
    persist: bool = True,
    diversify: bool = False,
) -> Dict[str, Any]:
    """Build (or rebuild) today's 2.00x double slip and (optionally)
    persist it.

    Iter 145ar — accepts `exclude_fixture_ids` and `min_kickoff_iso`
    so the user-driven `regenerate_daily_double` can ask for a fresh
    slip avoiding the matches already on the current slip and ones
    that have already kicked off.  When `persist=False` the resulting
    slip is returned to the caller without touching the daily slot.
    """
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")

    async def _save(doc):
        if persist:
            await db.daily_double_slip.update_one(
                {"date": date_str}, {"$set": doc}, upsert=True
            )
        return doc

    if not api_key:
        return await _save({
            "date": date_str,
            "compiled_at": datetime.now(timezone.utc).isoformat(),
            "status": "skipped",
            "reason": "No RAPIDAPI_KEY",
            "legs": [],
        })

    picks = await _candidate_picks(
        db, date_str,
        exclude_fixture_ids=exclude_fixture_ids,
        min_kickoff_iso=min_kickoff_iso,
    )
    # Iter 83c — Preview the Elite-hardened pool so the UI can show
    # users that the safety pipeline IS running even when a slip
    # can't be formed (missing odds / band-distance).  Only the top
    # 6 leaked out so we don't dump the whole 60-slot pool.
    elite_preview = [{
        "home_team": p.get("home_team"),
        "away_team": p.get("away_team"),
        "league": p.get("league"),
        "kickoff": p.get("kickoff"),
        "market": p.get("market"),
        "prediction": p.get("prediction"),
        "confidence": round(float(p.get("confidence") or 0), 1),
        "elite_score": p.get("elite_score"),
        "historical_accuracy": p.get("historical_accuracy"),
        "sample_size": p.get("sample_size"),
        "recent_20_accuracy": p.get("recent_20_accuracy"),
        "recent_10_accuracy": p.get("recent_10_accuracy"),
    } for p in picks[:6]]

    enriched = await _enrich_with_odds(db, picks, api_key)
    if len(enriched) < MIN_LEGS:
        # Iter 83c — Explain the funnel so users understand WHY no
        # slip was generated.  Elite gate is doing its job; the
        # bottleneck is odds availability, not confidence.
        if len(picks) == 0:
            reason = (
                "No HT prediction cleared the Top-20 Elite hardening gate today "
                "(HT sample ≥ 25, historical ≥ 82%, shrunk ≥ 80%, recent form ≥ 80%). "
                "The engine refuses to publish anything that wouldn't make the Elite list."
            )
        elif len(picks) == 1:
            reason = (
                f"Only 1 HT pick cleared the Top-20 Elite hardening gate today "
                f"(Elite score {picks[0].get('elite_score')}). "
                f"A double needs at least {MIN_LEGS} elite legs — waiting for more "
                f"fixtures to qualify."
            )
        else:
            reason = (
                f"{len(picks)} HT picks cleared the Top-20 Elite hardening gate, "
                f"but only {len(enriched)} of them have real bookmaker odds inside "
                f"the [{MIN_LEG_ODDS:.2f}, {MAX_LEG_ODDS:.2f}] leg band. "
                f"Waiting on odds for the rest of the elite pool."
            )
        return await _save({
            "date": date_str,
            "compiled_at": datetime.now(timezone.utc).isoformat(),
            "status": "no_slip",
            "reason": reason,
            "legs": [],
            "elite_hardened": True,
            "elite_criteria_version": "iter83-top20-elite-gate",
            "elite_pool_size": len(picks),
            "candidates_with_odds": len(enriched),
            "elite_pool_preview": elite_preview,
        })

    best = _pick_combination(enriched, diversify=diversify)
    if not best:
        # Iter 83c — Same principle: diagnose the exact bottleneck.
        prods = []
        try:
            import itertools as _it
            for n in range(MIN_LEGS, min(MAX_LEGS, len(enriched)) + 1):
                for combo in _it.combinations(enriched, n):
                    prod = 1.0
                    for l in combo:
                        prod *= l.get("odds") or 1.0
                    prods.append(prod)
        except Exception:  # noqa: BLE001
            prods = []
        best_prod = max(prods) if prods else None
        reason = (
            f"{len(enriched)} elite-hardened HT legs have real odds, but no "
            f"{MIN_LEGS}-{MAX_LEGS} leg combination lands in the "
            f"[{TARGET_BAND[0]:.2f}, {TARGET_BAND[1]:.2f}] band"
        )
        if best_prod is not None:
            reason += f" — best achievable combined odds is {best_prod:.2f}×"
        return await _save({
            "date": date_str,
            "compiled_at": datetime.now(timezone.utc).isoformat(),
            "status": "no_slip",
            "reason": reason,
            "legs": [],
            "elite_hardened": True,
            "elite_criteria_version": "iter83-top20-elite-gate",
            "elite_pool_size": len(picks),
            "candidates_with_odds": len(enriched),
            "elite_pool_preview": elite_preview,
            "best_achievable_combined": round(best_prod, 2) if best_prod else None,
        })

    # Strip internal keys before persisting.
    pretty_legs = []
    for l in best["legs"]:
        pretty_legs.append({
            "fixture_id": l["fixture_id"],
            "home_team": l["home_team"],
            "away_team": l["away_team"],
            "league": l["league"],
            "kickoff": l["kickoff"],
            "market": l["market"],
            "prediction": l["prediction"],
            "confidence": round(l["confidence"], 1),
            "odds": l["odds"],
            "bookmaker": l["bookmaker"],
            "outcome": "pending",
            # Iter 83 — Elite Top-20 signals attached per leg so the
            # UI can render the same context users see on the Elite
            # list (historical acc, recent form, sample, composite).
            "elite_score": l.get("elite_score"),
            "elite_breakdown": l.get("elite_breakdown"),
            "elite_red_flags": l.get("elite_red_flags") or [],
            "historical_accuracy": l.get("historical_accuracy"),
            "shrunk_accuracy": l.get("shrunk_accuracy"),
            "sample_size": l.get("sample_size"),
            "recent_20_accuracy": l.get("recent_20_accuracy"),
            "recent_10_accuracy": l.get("recent_10_accuracy"),
        })

    # Iter 83 — Slip-level Elite aggregates.
    elite_scores = [float(l.get("elite_score") or 0.0) for l in best["legs"]]
    slip_min_elite = round(min(elite_scores), 2) if elite_scores else 0.0
    slip_avg_elite = round(sum(elite_scores) / len(elite_scores), 2) if elite_scores else 0.0

    return await _save({
        "date": date_str,
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "status": "live",
        "ht_only": True,  # Iter 145ar — flag for the UI.
        "target_band": list(TARGET_BAND),
        "combined_odds": best["combined_odds"],
        "n_legs": best["n_legs"],
        "avg_confidence": best["avg_confidence"],
        "min_leg_confidence": best["min_leg_confidence"],
        "min_leg_odds": best["min_leg_odds"],
        "max_leg_odds": best["max_leg_odds"],
        "candidates_considered": len(enriched),
        # Iter 83 — Elite Top-20 hardening was applied to every leg.
        "elite_hardened": True,
        "elite_criteria_version": "iter83-top20-elite-gate",
        "min_leg_elite_score": slip_min_elite,
        "avg_leg_elite_score": slip_avg_elite,
        "legs": pretty_legs,
        "settled": False,
        "outcome": "pending",
    })


async def regenerate_daily_double(
    db,
    exclude_fixture_ids: Optional[List[Any]] = None,
) -> Dict[str, Any]:
    """User-driven on-demand compile.  Iter 145ar.

    - Always HT-only (inherited from `_candidate_picks`).
    - Future kickoffs only (min_kickoff_iso = now).
    - Excludes any fixture id the caller has already seen — typically
      the union of every slip the user has rejected this session.
    - Does NOT persist — the result is purely a per-request payload so
      hammering this endpoint can't corrupt the global daily slip.
    """
    date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    now_iso = datetime.now(timezone.utc).isoformat()
    return await compile_daily_double(
        db,
        date_str=date_str,
        exclude_fixture_ids=exclude_fixture_ids,
        min_kickoff_iso=now_iso,
        persist=False,
        diversify=True,
    )


async def get_daily_double(db, date_str: Optional[str] = None) -> Dict[str, Any]:
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.daily_double_slip.find_one({"date": date_str}, {"_id": 0})
    if not doc:
        doc = await compile_daily_double(db, date_str)
    return doc


async def settle_daily_double(db, date_str: Optional[str] = None) -> Dict[str, Any]:
    """Grade today's slip against actual FT/HT scores from db.matches.

    Iter 145ao — Two production-safety fixes:
      (a) Re-evaluate every leg on every pass.  The previous
          `continue` on already-graded legs meant a false-MISS stamp
          left by older buggy code (pre-145ak HT branches) stayed
          stuck forever, locking the slip at LOST.  Now every settle
          tick recomputes from the underlying match data, so a leg
          flips back to HIT the moment correct data lands.
      (b) Per-fixture API-Sports backfill when `db.matches.ht_home`
          is missing.  Lower-tier leagues (NWSL Women, Ethiopian
          Premier, etc.) often have null HT in the bulk fixtures
          feed but DO have it on the per-fixture endpoint.  This
          mirrors the backfill `settle_halftime_betslip_for_date`
          already does for the daily-25 slate.
    """
    import os
    date_str = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.daily_double_slip.find_one({"date": date_str}, {"_id": 0})
    if not doc or not doc.get("legs"):
        return {"updated": False, "reason": "no slip", "mirror": {}}

    legs = doc["legs"]
    # Iter 145am — HT-market legs settle the moment the first half
    # ends, not when the whole match finishes.  Status set defines
    # "first half is in the books and ht_home/ht_away are final":
    #   HT  = halftime interval
    #   2H  = second half in progress
    #   BT  = break (post-2H, before ET)
    #   P   = penalties live
    #   ET  = extra time
    #   AET = after extra time (final)
    #   PEN = penalty shootout (final)
    #   FT  = full time
    #   AWD = awarded result
    # FT-market legs still require a finalised match.
    _POST_HT_STATUSES = {"HT", "2H", "BT", "P", "ET", "AET", "PEN", "FT", "AWD"}
    _FINAL_STATUSES = {"FT", "AET", "PEN", "AWD"}

    # Iter 145ao — pre-load every fixture row and backfill gaps from
    # API-Sports BEFORE the grading loop so each leg sees the freshest
    # possible data on every pass.
    fids = [leg.get("fixture_id") for leg in legs if leg.get("fixture_id")]
    matches_by_fid: Dict[Any, Dict[str, Any]] = {}
    async for m in db.matches.find(
        {"fixture_id": {"$in": fids}},
        {"_id": 0, "fixture_id": 1, "goals_home": 1, "goals_away": 1,
         "ht_home": 1, "ht_away": 1, "status": 1},
    ):
        matches_by_fid[m["fixture_id"]] = m

    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    backfills_attempted = 0
    backfills_succeeded = 0
    if api_key:
        from fixtures_sync import _fetch_fixture_by_id
        for leg in legs:
            fid = leg.get("fixture_id")
            if not fid:
                continue
            key = _odds_key_for(leg["market"], leg["prediction"])
            is_ht = (key or "").startswith("ht_")
            row = matches_by_fid.get(fid)
            status = (row or {}).get("status") or ""
            hh = (row or {}).get("ht_home")
            ha = (row or {}).get("ht_away")
            gh = (row or {}).get("goals_home")
            ga = (row or {}).get("goals_away")
            needs_backfill = (
                row is None
                or (is_ht and status in _POST_HT_STATUSES and (hh is None or ha is None))
                or (not is_ht and status in _FINAL_STATUSES and (gh is None or ga is None))
            )
            if not needs_backfill:
                continue
            backfills_attempted += 1
            try:
                fx = await _fetch_fixture_by_id(api_key, int(fid))
            except Exception as e:
                logger.debug("[double] fixture %s backfill error: %s", fid, e)
                continue
            if not fx:
                continue
            new_status = ((fx.get("fixture") or {}).get("status") or {}).get("short", "")
            goals = fx.get("goals") or {}
            ht = (fx.get("score") or {}).get("halftime") or {}
            teams = fx.get("teams") or {}
            league = fx.get("league") or {}
            update_doc = {
                "fixture_id": int(fid),
                "status": new_status,
                "goals_home": goals.get("home"),
                "goals_away": goals.get("away"),
                "ht_home": ht.get("home"),
                "ht_away": ht.get("away"),
            }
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
            import uuid as _uuid
            await db.matches.update_one(
                {"fixture_id": int(fid)},
                {"$set": update_doc, "$setOnInsert": {"id": str(_uuid.uuid4())}},
                upsert=True,
            )
            matches_by_fid[int(fid)] = {**(row or {}), **update_doc}
            backfills_succeeded += 1
    if backfills_attempted:
        logger.info(
            "[double] %s backfilled %d/%d gap fixtures from API-Sports",
            date_str, backfills_succeeded, backfills_attempted,
        )

    # Iter 145ao — re-evaluate ALL legs (do NOT skip already-graded
    # ones) so a false-MISS stamped by old buggy code self-heals.
    for leg in legs:
        m = matches_by_fid.get(leg.get("fixture_id"))
        if not m:
            # Row still missing after backfill — leave whatever the
            # leg currently is.  Don't blindly mark pending and risk
            # erasing a correct prior grade.
            if leg.get("outcome") not in ("hit", "miss"):
                leg["outcome"] = "pending"
            continue
        status = (m.get("status") or "")
        gh = m.get("goals_home")
        ga = m.get("goals_away")
        hh = m.get("ht_home")
        ha = m.get("ht_away")
        key = _odds_key_for(leg["market"], leg["prediction"])
        is_ht_market = (key or "").startswith("ht_")

        if is_ht_market:
            if status not in _POST_HT_STATUSES or hh is None or ha is None:
                if leg.get("outcome") not in ("hit", "miss"):
                    leg["outcome"] = "pending"
                continue
        else:
            if status not in _FINAL_STATUSES or gh is None or ga is None:
                if leg.get("outcome") not in ("hit", "miss"):
                    leg["outcome"] = "pending"
                continue

        won = False
        # Full-time markets.
        if key == "home":
            won = gh > ga
        elif key == "away":
            won = ga > gh
        elif key == "btts_yes":
            won = gh > 0 and ga > 0
        elif key == "btts_no":
            won = gh == 0 or ga == 0
        elif key == "over_25":
            won = (gh + ga) > 2.5
        elif key == "under_25":
            won = (gh + ga) < 2.5
        # Halftime markets (Iter 145ak).
        elif key in ("ht_home", "ht_draw", "ht_away",
                     "ht_btts_yes", "ht_btts_no",
                     "ht_over_05", "ht_under_05",
                     "ht_over_15", "ht_under_15"):
            if hh is None or ha is None:
                # No HT score recorded — leave pending so a later
                # sync can grade it cleanly.
                continue
            if key == "ht_home":
                won = hh > ha
            elif key == "ht_draw":
                won = hh == ha
            elif key == "ht_away":
                won = ha > hh
            elif key == "ht_btts_yes":
                won = hh > 0 and ha > 0
            elif key == "ht_btts_no":
                won = hh == 0 or ha == 0
            elif key == "ht_over_05":
                won = (hh + ha) > 0.5
            elif key == "ht_under_05":
                won = (hh + ha) < 0.5
            elif key == "ht_over_15":
                won = (hh + ha) > 1.5
            elif key == "ht_under_15":
                won = (hh + ha) < 1.5
        else:
            # Unknown market key — leave pending rather than guess.
            continue
        leg["outcome"] = "hit" if won else "miss"
        # Iter 145am — HT-graded legs (FT not yet known) get a HT-only
        # actual string; once FT lands, the leg already settled and we
        # don't overwrite it.
        if is_ht_market and (gh is None or ga is None):
            leg["actual"] = f"HT {hh}-{ha}"
        else:
            leg["actual"] = f"{gh}-{ga}" + (
                f" (HT {hh}-{ha})" if hh is not None and ha is not None else ""
            )

    # Bug (b) fix — derive slip outcome from FINAL leg state, not
    # from this-pass deltas.  This stays correct on every re-settle.
    any_pending = any(l.get("outcome") not in ("hit", "miss") for l in legs)
    any_lost = any(l.get("outcome") == "miss" for l in legs)
    all_won = all(l.get("outcome") == "hit" for l in legs)

    if any_lost:
        doc["outcome"] = "lost"
    elif all_won and not any_pending:
        doc["outcome"] = "won"
    else:
        doc["outcome"] = "pending"
    doc["settled"] = not any_pending
    doc["legs"] = legs

    await db.daily_double_slip.update_one(
        {"date": date_str},
        {"$set": {
            "legs": legs,
            "outcome": doc["outcome"],
            "settled": doc["settled"],
        }},
    )

    # Iter 145av — Mirror settled legs into prediction_results so
    # accuracy-by-league + calibration learn from Daily-Double picks.
    mirror_stats: Dict[str, Any] = {}
    try:
        from accuracy_mirror import mirror_daily_double_to_prediction_results
        mirror_stats = await mirror_daily_double_to_prediction_results(db, date_str)
    except Exception as e:
        logger.warning("[double-settle] %s mirror to prediction_results failed: %s", date_str, e)

    return {
        "updated": True,
        "outcome": doc["outcome"],
        "settled": doc["settled"],
        "n_legs": len(legs),
        "backfills": {"attempted": backfills_attempted, "succeeded": backfills_succeeded},
        "mirror": mirror_stats,
    }



# ─────────────────────────────────────────────────────────────────────
# Iter 145au — Reusable leg-grading helpers.  The same logic is used
# by `settle_daily_double` (persisted official slip) and by the new
# `grade_legs_stateless` path (user-generated slips that live only
# in localStorage on the user's device).  Extracting into a helper
# keeps both code paths in lock-step on rule changes.
# ─────────────────────────────────────────────────────────────────────

_POST_HT_STATUSES = {"HT", "2H", "BT", "P", "ET", "AET", "PEN", "FT", "AWD"}
_FINAL_STATUSES = {"FT", "AET", "PEN", "AWD"}


def _grade_one_leg(leg: Dict[str, Any], match: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Grade a single leg against a match row.  Mutates `leg` in place
    (sets `outcome` ∈ {hit, miss, pending} and `actual`) and returns it.
    """
    if not match:
        if leg.get("outcome") not in ("hit", "miss"):
            leg["outcome"] = "pending"
        return leg
    status = (match.get("status") or "")
    gh = match.get("goals_home")
    ga = match.get("goals_away")
    hh = match.get("ht_home")
    ha = match.get("ht_away")
    key = _odds_key_for(leg["market"], leg["prediction"])
    is_ht_market = (key or "").startswith("ht_")

    if is_ht_market:
        if status not in _POST_HT_STATUSES or hh is None or ha is None:
            if leg.get("outcome") not in ("hit", "miss"):
                leg["outcome"] = "pending"
            return leg
    else:
        if status not in _FINAL_STATUSES or gh is None or ga is None:
            if leg.get("outcome") not in ("hit", "miss"):
                leg["outcome"] = "pending"
            return leg

    won = False
    if key == "home":
        won = gh > ga
    elif key == "away":
        won = ga > gh
    elif key == "btts_yes":
        won = gh > 0 and ga > 0
    elif key == "btts_no":
        won = gh == 0 or ga == 0
    elif key == "over_25":
        won = (gh + ga) > 2.5
    elif key == "under_25":
        won = (gh + ga) < 2.5
    elif key in ("ht_home", "ht_draw", "ht_away",
                 "ht_btts_yes", "ht_btts_no",
                 "ht_over_05", "ht_under_05",
                 "ht_over_15", "ht_under_15"):
        if hh is None or ha is None:
            return leg
        if key == "ht_home":     won = hh > ha
        elif key == "ht_draw":   won = hh == ha
        elif key == "ht_away":   won = ha > hh
        elif key == "ht_btts_yes": won = hh > 0 and ha > 0
        elif key == "ht_btts_no":  won = hh == 0 or ha == 0
        elif key == "ht_over_05":  won = (hh + ha) > 0.5
        elif key == "ht_under_05": won = (hh + ha) < 0.5
        elif key == "ht_over_15":  won = (hh + ha) > 1.5
        elif key == "ht_under_15": won = (hh + ha) < 1.5
    else:
        return leg

    leg["outcome"] = "hit" if won else "miss"
    if is_ht_market and (gh is None or ga is None):
        leg["actual"] = f"HT {hh}-{ha}"
    else:
        leg["actual"] = f"{gh}-{ga}" + (
            f" (HT {hh}-{ha})" if hh is not None and ha is not None else ""
        )
    return leg


async def _backfill_missing_matches(
    db, leg_fids: List[Any], api_key: Optional[str]
) -> Dict[Any, Dict[str, Any]]:
    """Pre-load `db.matches` for every leg, then call API-Sports per-
    fixture for any row that's missing OR has null HT/FT in a final
    status.  Returns the merged {fid: match_row} map.  Idempotent.
    """
    matches_by_fid: Dict[Any, Dict[str, Any]] = {}
    if not leg_fids:
        return matches_by_fid
    async for m in db.matches.find(
        {"fixture_id": {"$in": leg_fids}},
        {"_id": 0, "fixture_id": 1, "goals_home": 1, "goals_away": 1,
         "ht_home": 1, "ht_away": 1, "status": 1},
    ):
        matches_by_fid[m["fixture_id"]] = m

    if not api_key:
        return matches_by_fid

    from fixtures_sync import _fetch_fixture_by_id
    for fid in leg_fids:
        row = matches_by_fid.get(fid)
        status = (row or {}).get("status") or ""
        hh = (row or {}).get("ht_home")
        ha = (row or {}).get("ht_away")
        gh = (row or {}).get("goals_home")
        ga = (row or {}).get("goals_away")
        needs = (
            row is None
            or (status in _POST_HT_STATUSES and (hh is None or ha is None))
            or (status in _FINAL_STATUSES and (gh is None or ga is None))
        )
        if not needs:
            continue
        try:
            fx = await _fetch_fixture_by_id(api_key, int(fid))
        except Exception:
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
        if row is None:
            teams = fx.get("teams") or {}
            league = fx.get("league") or {}
            update_doc.update({
                "home_team": {"id": (teams.get("home") or {}).get("id"),
                              "name": (teams.get("home") or {}).get("name")},
                "away_team": {"id": (teams.get("away") or {}).get("id"),
                              "name": (teams.get("away") or {}).get("name")},
                "league": {"id": league.get("id"), "name": league.get("name"),
                           "country": league.get("country")},
                "date": (fx.get("fixture") or {}).get("date"),
            })
        import uuid as _uuid
        await db.matches.update_one(
            {"fixture_id": int(fid)},
            {"$set": update_doc, "$setOnInsert": {"id": str(_uuid.uuid4())}},
            upsert=True,
        )
        matches_by_fid[int(fid)] = {**(row or {}), **update_doc}
    return matches_by_fid


async def grade_legs_stateless(
    db, legs: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Iter 145au — Stateless slip grader.  Used by the user-generated
    "your track record" path: takes a frozen list of legs (kept in the
    user's localStorage) and returns each leg's CURRENT outcome plus
    the slip-level outcome.  Does NOT touch `db.daily_double_slip` so
    one user's history can never alter the global daily slot.
    """
    if not legs:
        return {"legs": [], "outcome": "pending", "settled": False, "n_legs": 0}
    api_key = os.environ.get("RAPIDAPI_KEY") or os.environ.get("API_FOOTBALL_KEY")
    fids = [int(l["fixture_id"]) for l in legs if l.get("fixture_id")]
    matches = await _backfill_missing_matches(db, fids, api_key)
    graded = [_grade_one_leg({**l}, matches.get(l.get("fixture_id"))) for l in legs]

    any_pending = any(l.get("outcome") not in ("hit", "miss") for l in graded)
    any_lost = any(l.get("outcome") == "miss" for l in graded)
    all_won = all(l.get("outcome") == "hit" for l in graded)
    if any_lost:
        slip_outcome = "lost"
    elif all_won and not any_pending:
        slip_outcome = "won"
    else:
        slip_outcome = "pending"

    return {
        "legs": graded,
        "outcome": slip_outcome,
        "settled": not any_pending,
        "n_legs": len(graded),
    }


# ─────────────────────────────────────────────────────────────────────
# Iter 145al — Public Daily-Double track-record stats.
# ─────────────────────────────────────────────────────────────────────

async def get_daily_double_history(
    db, days: int = 30, stake: float = 100.0
) -> Dict[str, Any]:
    """Return the last `days` settled daily-double slips plus aggregate
    track-record stats (hit rate, ROI, win streak, average odds).

    Public/anonymous — used by the /double/history page for social
    proof.  Slips with status != 'live' (no_slip, skipped) and slips
    that are still pending are excluded from the win-rate maths.
    """
    days = max(1, min(int(days or 30), 365))
    cursor = db.daily_double_slip.find(
        {"status": "live"},
        {"_id": 0},
    ).sort("date", -1).limit(days)

    slips: List[Dict[str, Any]] = []
    async for d in cursor:
        slips.append(d)

    # Settled = WON or LOST (not pending).
    settled = [s for s in slips if (s.get("outcome") in ("won", "lost"))]
    won = [s for s in settled if s["outcome"] == "won"]
    lost = [s for s in settled if s["outcome"] == "lost"]

    n_settled = len(settled)
    n_won = len(won)
    n_lost = len(lost)
    hit_rate = round((n_won / n_settled) * 100.0, 1) if n_settled else None

    # ROI = (Σ returns − Σ stake) / Σ stake.  A loss returns 0, a win
    # returns stake × combined_odds.
    total_stake = stake * n_settled
    total_return = sum((stake * float(s.get("combined_odds") or 0.0)) for s in won)
    profit = round(total_return - total_stake, 2)
    roi = round((profit / total_stake) * 100.0, 1) if total_stake else None

    avg_odds = (
        round(sum(float(s.get("combined_odds") or 0.0) for s in settled) / n_settled, 2)
        if n_settled else None
    )

    # Longest win streak in the settled window (oldest → newest).
    longest = 0
    current = 0
    for s in sorted(settled, key=lambda x: x.get("date") or ""):
        if s["outcome"] == "won":
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    # Current streak from the most recent settled slip working back.
    current_streak = 0
    for s in settled:  # already newest-first
        if s["outcome"] == "won":
            current_streak += 1
        else:
            break

    # Slim each slip down for the wire — drop heavy fields the UI doesn't need.
    pretty = []
    for s in slips:
        pretty.append({
            "date": s.get("date"),
            "status": s.get("status"),
            "outcome": s.get("outcome"),
            "settled": s.get("settled"),
            "combined_odds": s.get("combined_odds"),
            "n_legs": s.get("n_legs") or len(s.get("legs") or []),
            "avg_confidence": s.get("avg_confidence"),
            "min_leg_confidence": s.get("min_leg_confidence"),
            "legs": [
                {
                    "fixture_id": l.get("fixture_id"),
                    "home_team": l.get("home_team") or {},
                    "away_team": l.get("away_team") or {},
                    "league": l.get("league") or {},
                    "kickoff": l.get("kickoff"),
                    "market": l.get("market"),
                    "prediction": l.get("prediction"),
                    "confidence": l.get("confidence"),
                    "odds": l.get("odds"),
                    "bookmaker": l.get("bookmaker"),
                    "outcome": l.get("outcome"),
                    "actual": l.get("actual"),
                }
                for l in (s.get("legs") or [])
            ],
        })

    return {
        "window_days": days,
        "stake": stake,
        "stats": {
            "n_slips": len(slips),
            "n_settled": n_settled,
            "n_won": n_won,
            "n_lost": n_lost,
            "hit_rate": hit_rate,
            "avg_combined_odds": avg_odds,
            "total_stake": round(total_stake, 2),
            "total_return": round(total_return, 2),
            "profit": profit,
            "roi": roi,
            "longest_win_streak": longest,
            "current_win_streak": current_streak,
        },
        "slips": pretty,
    }
