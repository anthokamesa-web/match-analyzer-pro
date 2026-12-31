"""
Iter 258 — GOLD Daily Picks compiler.

Uses the full 20-layer intelligence engine (`full_market_predictor.py`) to
produce three curated slates of 30 picks each for the day:

  1. **Picks of the Day**   — top-30 highest confidence 1X2 / main-market picks
  2. **Halftime Picks**     — top-30 highest confidence HT-market picks
  3. **Double Chance Picks** — top-30 highest confidence Double Chance picks

Each pick carries the fixture context, the chosen market_type + prediction,
and the model-derived confidence.  A settle pass grades outcomes against
`db.matches` finished scores and stamps `hit` / `miss` / `void` / `pending`.

Aggregated hit-rates (overall, by league, by market) power the GOLD
Accuracy Overview panel.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from hidden_picks import drop_hidden, is_hidden, mongo_row_filter, refresh as refresh_hidden

from full_market_predictor import predict_all_markets

logger = logging.getLogger(__name__)

COLLECTION = "gold_daily_picks"

# Picks per category
SLATE_SIZE = 30

# Iter 260 — history is kept forever.  On boot we defensively drop any
# TTL index on `gold_daily_picks` and strip any `expires_at` field from
# existing docs so no future migration can silently expire history.
async def ensure_history_forever(db):
    """Idempotent — drop TTL indexes + `expires_at` so history is permanent."""
    try:
        idxs = await db[COLLECTION].index_information()
        for name, info in idxs.items():
            if any(k[0] == "expires_at" for k in info.get("key", [])):
                await db[COLLECTION].drop_index(name)
                logger.info("[gold-daily] dropped TTL index %s from %s", name, COLLECTION)
        await db[COLLECTION].update_many(
            {"expires_at": {"$exists": True}}, {"$unset": {"expires_at": ""}}
        )
    except Exception as e:
        logger.warning("[gold-daily] ensure_history_forever failed: %s", e)

# Minimum confidence to qualify (kept low so we always have enough for 30).
MIN_MAIN_CONF = 45.0
MIN_HT_CONF = 45.0
MIN_DC_CONF = 55.0
MIN_BTTS_CONF = 55.0
MIN_HT_BTTS_CONF = 60.0

# Semaphore to bound concurrent predictions.
_PREDICT_CONCURRENCY = 12


# ── Helper — extract best picks from a `predict_all_markets` payload ─────

def _extract_main_pick(pred: Dict[str, Any]) -> Optional[Tuple[str, str, float]]:
    """Return (market_type, prediction_label, confidence_pct) for the best
    main-market pick (1X2, or DNB when it edges out a low-confidence draw)."""
    markets = (pred or {}).get("markets") or {}
    m_1x2 = markets.get("1x2") or {}
    conf = float(m_1x2.get("confidence") or 0)
    label = m_1x2.get("prediction") or ""
    if not label:
        return None
    # If the 1X2 pick IS a draw and DNB confidence is higher, upgrade to DNB.
    dnb = markets.get("draw_no_bet") or {}
    if label.lower().startswith("draw"):
        rec = dnb.get("recommended")
        if rec:
            side_prob = dnb.get(rec) or 0
            dnb_conf = float(side_prob) * 100
            if dnb_conf > conf:
                return ("DNB", f"{rec.capitalize()}", round(dnb_conf, 2))
    return ("1X2", label, round(conf, 2))


def _extract_ht_pick(pred: Dict[str, Any]) -> Optional[Tuple[str, str, float]]:
    """Return the best halftime market pick.

    Considers HT Result (1X2), HT Over/Under 0.5, HT Over/Under 1.5.
    Picks the one with highest probability among the plausibly bettable
    options (skips implausibly bad draws)."""
    markets = (pred or {}).get("markets") or {}
    ht = markets.get("half_time_result") or {}
    fh = markets.get("first_half_goals") or {}

    candidates: List[Tuple[str, str, float]] = []
    # HT 1X2
    ht_h = float(ht.get("home") or 0)
    ht_d = float(ht.get("draw") or 0)
    ht_a = float(ht.get("away") or 0)
    if ht_h or ht_d or ht_a:
        best = max([("Home Win", ht_h), ("Draw", ht_d), ("Away Win", ht_a)], key=lambda x: x[1])
        # HT draw is often very high but not a great bet; only include if not draw
        if best[0] != "Draw":
            candidates.append(("HT Result", best[0], round(best[1] * 100, 2)))
    # HT Over/Under
    o05 = float(fh.get("over_0_5") or 0)
    if o05:
        u05 = 1.0 - o05
        if o05 >= u05:
            candidates.append(("HT Over/Under 0.5", "Over 0.5", round(o05 * 100, 2)))
        else:
            candidates.append(("HT Over/Under 0.5", "Under 0.5", round(u05 * 100, 2)))
    o15 = float(fh.get("over_1_5") or 0)
    if o15:
        u15 = 1.0 - o15
        if o15 >= u15:
            candidates.append(("HT Over/Under 1.5", "Over 1.5", round(o15 * 100, 2)))
        else:
            candidates.append(("HT Over/Under 1.5", "Under 1.5", round(u15 * 100, 2)))
    candidates = [c for c in candidates if not is_hidden(c[0], c[1])]
    if not candidates:
        return None
    return max(candidates, key=lambda x: x[2])


def _extract_dc_pick(pred: Dict[str, Any]) -> Optional[Tuple[str, str, float]]:
    """Return the best Double Chance pick (1X, 12, X2)."""
    dc = ((pred or {}).get("markets") or {}).get("double_chance") or {}
    opts = [
        ("Home Win or Draw (1X)", float(dc.get("1X") or 0)),
        ("Home or Away (12)", float(dc.get("12") or 0)),
        ("Away Win or Draw (X2)", float(dc.get("X2") or 0)),
    ]
    label, prob = max(opts, key=lambda x: x[1])
    if prob <= 0:
        return None
    return ("Double Chance", label, round(prob * 100, 2))


def _extract_btts_pick(pred: Dict[str, Any]) -> Optional[Tuple[str, str, float]]:
    """Iter 259 — Best full-time BTTS pick (Yes / No)."""
    btts = ((pred or {}).get("markets") or {}).get("btts") or {}
    y = float(btts.get("yes") or 0)
    n = float(btts.get("no") or 0)
    if y == 0 and n == 0:
        return None
    if y >= n:
        return ("BTTS", "Yes", round(y * 100, 2))
    return ("BTTS", "No", round(n * 100, 2))


def _extract_ht_btts_pick(pred: Dict[str, Any]) -> Optional[Tuple[str, str, float]]:
    """Iter 259 — Best halftime BTTS pick (Yes / No). Half-time BTTS
    probabilities are low overall — HT No dominates most fixtures."""
    ht_btts = ((pred or {}).get("markets") or {}).get("half_time_btts") or {}
    y = float(ht_btts.get("yes") or 0)
    n = float(ht_btts.get("no") or 0)
    if y == 0 and n == 0:
        return None
    if y >= n:
        # Never swap in the weaker side when the best side is hidden.
        return None if is_hidden("HT BTTS", "Yes") else ("HT BTTS", "Yes", round(y * 100, 2))
    return ("HT BTTS", "No", round(n * 100, 2))


# ── Compile ────────────────────────────────────────────────────────────

async def _run_prediction(db, m: Dict[str, Any], sem: asyncio.Semaphore) -> Optional[Dict[str, Any]]:
    async with sem:
        try:
            fid = int(m.get("fixture_id"))
            home = m.get("home_team") or {}
            away = m.get("away_team") or {}
            league = m.get("league") or {}
            hid = int(home.get("id") or 0)
            aid = int(away.get("id") or 0)
            lid = int(league.get("id") or 0)
            if not (fid and hid and aid):
                return None
            pred = await predict_all_markets(
                db, fid, lid, hid, aid,
                referee=(m.get("referee") or m.get("ctx_referee_id")),
                kickoff_iso=(m.get("date") or m.get("kickoff")),
            )
            return {"fixture": m, "pred": pred}
        except Exception as e:
            logger.debug("[gold-daily] predict failed fid=%s err=%s", m.get("fixture_id"), e)
            return None


def _fixture_meta(m: Dict[str, Any]) -> Dict[str, Any]:
    home = m.get("home_team") or {}
    away = m.get("away_team") or {}
    league = m.get("league") or {}
    return {
        "fixture_id": int(m.get("fixture_id")),
        "home": home.get("name"),
        "away": away.get("name"),
        "home_id": home.get("id"),
        "away_id": away.get("id"),
        "league_id": league.get("id"),
        "league_name": league.get("name"),
        "country": league.get("country"),
        "kickoff": m.get("date"),
        "status": m.get("status"),
    }


async def compile_gold_daily_picks(db, date_str: Optional[str] = None) -> Dict[str, Any]:
    """Build today's GOLD picks slates.  Idempotent — overwrites the doc.

    Iter 264 — restrict the pick universe to leagues Betway currently
    lists so users can actually stake every recommended pick.  Falls
    back gracefully when the Betway cache is cold (returns picks from
    all leagues so we don't publish an empty slate).
    """
    await refresh_hidden(db)
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    day_start = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    day_end = day_start + timedelta(days=1)

    # Iter 258 — pull ALL fixtures for the day.  We keep only those with a
    # league_id (skips friendlies with malformed metadata).
    cursor = db["matches"].find(
        {"date": {"$gte": day_start.isoformat(), "$lt": day_end.isoformat()},
         "league.id": {"$exists": True}},
        {"fixture_id": 1, "home_team": 1, "away_team": 1, "league": 1,
         "date": 1, "status": 1, "goals_home": 1, "goals_away": 1,
         "ht_home": 1, "ht_away": 1},
    ).limit(600)
    fixtures = [m async for m in cursor]
    logger.info("[gold-daily] %s fixtures to predict for %s", len(fixtures), date_str)

    # Iter 264 — restrict to leagues Betway currently lists (falls back
    # to the Betway seed whitelist when the live cache is cold).
    # Iter 266 — apply the country exclusion set on top of that.
    try:
        from betway_availability import is_league_available, get_betway_cache_meta
        try:
            from betway_league_catalog import is_country_excluded
        except Exception:
            def is_country_excluded(_c): return False
        meta = get_betway_cache_meta()
        eligible_source = ("live" if meta.get("league_count", 0) > 0
                             else ("seed" if meta.get("seed_league_count", 0) > 0 else "none"))
        if eligible_source != "none":
            before = len(fixtures)
            filtered = []
            excluded_country_count = 0
            for m in fixtures:
                lg = m.get("league") or {}
                if is_country_excluded(lg.get("country")):
                    excluded_country_count += 1
                    continue
                if is_league_available(lg.get("name"), lg.get("country")) is True:
                    filtered.append(m)
            if filtered:
                logger.info("[gold-daily] Betway filter (source=%s) kept %d/%d fixtures (excluded=%d countries)",
                            eligible_source, len(filtered), before, excluded_country_count)
                fixtures = filtered
            else:
                logger.warning("[gold-daily] Betway filter (source=%s) kept 0 fixtures — "
                                "using all %d", eligible_source, before)
    except Exception as e:
        logger.warning("[gold-daily] Betway filter skipped: %s", e)

    sem = asyncio.Semaphore(_PREDICT_CONCURRENCY)
    results = await asyncio.gather(*[_run_prediction(db, m, sem) for m in fixtures])
    results = [r for r in results if r]

    main_candidates: List[Dict[str, Any]] = []
    ht_candidates: List[Dict[str, Any]] = []
    dc_candidates: List[Dict[str, Any]] = []
    btts_candidates: List[Dict[str, Any]] = []
    ht_btts_candidates: List[Dict[str, Any]] = []

    for r in results:
        fx, pred = r["fixture"], r["pred"]
        meta = _fixture_meta(fx)
        # Main
        mp = _extract_main_pick(pred)
        if mp and mp[2] >= MIN_MAIN_CONF:
            main_candidates.append({
                **meta,
                "market_type": mp[0],
                "prediction": mp[1],
                "confidence": mp[2],
                "risk_rating": pred.get("risk_rating"),
                "outcome": "pending",
            })
        # HT
        hp = _extract_ht_pick(pred)
        if hp and hp[2] >= MIN_HT_CONF:
            ht_candidates.append({
                **meta,
                "market_type": hp[0],
                "prediction": hp[1],
                "confidence": hp[2],
                "risk_rating": pred.get("risk_rating"),
                "outcome": "pending",
            })
        # DC
        dp = _extract_dc_pick(pred)
        if dp and dp[2] >= MIN_DC_CONF:
            dc_candidates.append({
                **meta,
                "market_type": dp[0],
                "prediction": dp[1],
                "confidence": dp[2],
                "risk_rating": pred.get("risk_rating"),
                "outcome": "pending",
            })
        # BTTS (Iter 259)
        bp = _extract_btts_pick(pred)
        if bp and bp[2] >= MIN_BTTS_CONF:
            btts_candidates.append({
                **meta,
                "market_type": bp[0],
                "prediction": bp[1],
                "confidence": bp[2],
                "risk_rating": pred.get("risk_rating"),
                "outcome": "pending",
            })
        # HT BTTS (Iter 259)
        hbp = _extract_ht_btts_pick(pred)
        if hbp and hbp[2] >= MIN_HT_BTTS_CONF:
            ht_btts_candidates.append({
                **meta,
                "market_type": hbp[0],
                "prediction": hbp[1],
                "confidence": hbp[2],
                "risk_rating": pred.get("risk_rating"),
                "outcome": "pending",
            })

    # Iter 262 — Diversity across slates.  User complained that a fixture
    # with an outstanding all-round profile occupied the top slot in all
    # five markets, making the slates feel redundant.  Strategy:
    #   1. Sort all candidates globally by confidence.
    #   2. Assign each fixture to its strongest category first (strict
    #      uniqueness — a fixture picked as Main is banned from HT, DC,
    #      BTTS, HT BTTS unless…).
    #   3. …the fixture's confidence in a second category is >=OVERLAP
    #      threshold (default 90%) — in that case an overlap is allowed
    #      because the pick is genuinely exceptional.
    #   4. Cap each slate at SLATE_SIZE.
    #   5. If any slate falls short, backfill with runner-up candidates
    #      (allowing overlaps) so users always get 30 per category.
    slates_map = {
        "main": main_candidates,
        "halftime": ht_candidates,
        "double_chance": dc_candidates,
        "btts": btts_candidates,
        "halftime_btts": ht_btts_candidates,
    }
    OVERLAP_CONF_THRESHOLD = 90.0
    picked_slates: Dict[str, List[Dict[str, Any]]] = {k: [] for k in slates_map}
    fixture_assigned: Dict[int, str] = {}  # fixture_id → its top slate

    # Phase 1 — sort all (slate, candidate) pairs by confidence desc.
    flat = []
    for slate_id, cands in slates_map.items():
        for c in cands:
            flat.append((slate_id, c))
    flat.sort(key=lambda x: -x[1]["confidence"])

    for slate_id, cand in flat:
        fid = int(cand["fixture_id"])
        if len(picked_slates[slate_id]) >= SLATE_SIZE:
            continue
        first_slate = fixture_assigned.get(fid)
        if first_slate is None:
            # First time we see this fixture — assign it here (strongest slate)
            picked_slates[slate_id].append(cand)
            fixture_assigned[fid] = slate_id
        elif first_slate != slate_id and cand["confidence"] >= OVERLAP_CONF_THRESHOLD:
            # Truly exceptional — allow overlap
            picked_slates[slate_id].append(cand)

    # Phase 2 — backfill any slate not yet at SLATE_SIZE by relaxing the
    # uniqueness rule (candidate not already present in the same slate).
    for slate_id, cands in slates_map.items():
        current_fids = {int(c["fixture_id"]) for c in picked_slates[slate_id]}
        for c in cands:
            if len(picked_slates[slate_id]) >= SLATE_SIZE:
                break
            if int(c["fixture_id"]) in current_fids:
                continue
            picked_slates[slate_id].append(c)
            current_fids.add(int(c["fixture_id"]))
        picked_slates[slate_id].sort(key=lambda x: -x["confidence"])

    main_slate = picked_slates["main"]
    ht_slate = picked_slates["halftime"]
    dc_slate = picked_slates["double_chance"]
    btts_slate = picked_slates["btts"]
    ht_btts_slate = picked_slates["halftime_btts"]

    doc = {
        "date": date_str,
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "engine": "full_market_ensemble_v1",
        "betway_filtered": True,
        "fixtures_scanned": len(fixtures),
        "fixtures_predicted": len(results),
        "main_picks": main_slate,
        "halftime_picks": ht_slate,
        "double_chance_picks": dc_slate,
        "btts_picks": btts_slate,
        "halftime_btts_picks": ht_btts_slate,
        "summary": _summarise(main_slate, ht_slate, dc_slate, btts_slate, ht_btts_slate),
    }
    await db[COLLECTION].update_one({"date": date_str}, {"$set": doc}, upsert=True)
    logger.info("[gold-daily] compiled %s — main=%d ht=%d dc=%d btts=%d ht_btts=%d",
                date_str, len(main_slate), len(ht_slate), len(dc_slate),
                len(btts_slate), len(ht_btts_slate))
    return doc


def _summarise(main: List[Dict], ht: List[Dict], dc: List[Dict],
                btts: Optional[List[Dict]] = None,
                ht_btts: Optional[List[Dict]] = None) -> Dict[str, Any]:
    def _stats(rows: List[Dict]) -> Dict[str, Any]:
        n = len(rows)
        hits = sum(1 for r in rows if r.get("outcome") == "hit")
        misses = sum(1 for r in rows if r.get("outcome") == "miss")
        voids = sum(1 for r in rows if r.get("outcome") == "void")
        cancelled = sum(1 for r in rows if r.get("outcome") == "cancelled")
        postponed = sum(1 for r in rows if r.get("outcome") == "postponed")
        pending = sum(1 for r in rows if r.get("outcome") == "pending")
        graded = hits + misses
        return {
            "total": n, "hits": hits, "misses": misses, "voids": voids,
            "cancelled": cancelled, "postponed": postponed,
            "pending": pending, "graded": graded,
            "hit_rate_pct": round(100 * hits / graded, 1) if graded else None,
            "avg_confidence": round(sum(r.get("confidence", 0) for r in rows) / n, 1) if n else 0,
        }
    return {
        "main": _stats(main),
        "halftime": _stats(ht),
        "double_chance": _stats(dc),
        "btts": _stats(btts or []),
        "halftime_btts": _stats(ht_btts or []),
    }


# ── Settle ────────────────────────────────────────────────────────────

def _grade_pick(pick: Dict[str, Any], m: Dict[str, Any]) -> str:
    """Grade a single pick using match final scores.

    Returns one of:
      - 'hit' / 'miss'   — market resolved with a definite outcome
      - 'void'           — market pushed (e.g. DNB on a draw)
      - 'cancelled'      — game cancelled / abandoned / walkover / awarded
      - 'postponed'      — game rescheduled OR stuck in NS >6h after kickoff
      - 'pending'        — game not yet finished
    """
    from accuracy_tracker import _evaluate_prediction
    status = (m.get("status") or "").upper()

    # Iter 260 — surface cancelled / postponed distinctly so the UI can
    # show a specific label instead of a generic PENDING that never resolves.
    if status in {"CANC", "ABD", "WO"}:
        return "cancelled"
    if status in {"PST", "SUSP"}:
        return "postponed"
    # AWD (awarded score, e.g. 3-0 forfeit) has real goals — grade normally.

    if status not in {"FT", "AET", "PEN", "AWD"}:
        # Iter 260 — if game is still NS/TBD but kickoff was >6h ago,
        # API-Sports has effectively given up tracking it: it was almost
        # certainly cancelled, rescheduled, or abandoned without an
        # official flag.  Mark as postponed so the user sees a real
        # status instead of a never-resolving PENDING.
        if status in {"NS", "TBD", ""}:
            kickoff = pick.get("kickoff") or m.get("date")
            if kickoff:
                try:
                    ko_dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
                    if ko_dt.tzinfo is None:
                        ko_dt = ko_dt.replace(tzinfo=timezone.utc)
                    age = (datetime.now(timezone.utc) - ko_dt).total_seconds() / 3600.0
                    if age > 6:
                        return "postponed"
                except Exception:
                    pass
        return "pending"
    gh, ga = m.get("goals_home"), m.get("goals_away")
    if gh is None or ga is None:
        return "pending"
    market_stub = {"market_type": pick.get("market_type"), "prediction": pick.get("prediction")}
    ht_h = m.get("ht_home")
    ht_a = m.get("ht_away")
    try:
        result = _evaluate_prediction(
            market_stub,
            int(gh), int(ga),
            ht_home=int(ht_h) if ht_h is not None else None,
            ht_away=int(ht_a) if ht_a is not None else None,
        )
    except Exception as e:
        logger.debug("[gold-daily-settle] grade failed: %s", e)
        return "pending"
    if result is None:
        return "void"
    return "hit" if result else "miss"


async def settle_gold_daily_picks(db, date_str: Optional[str] = None) -> Dict[str, Any]:
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db[COLLECTION].find_one({"date": date_str})
    if not doc:
        return {"date": date_str, "updated": False, "reason": "no_slate"}

    fx_ids = {p["fixture_id"] for cat in ("main_picks", "halftime_picks", "double_chance_picks",
                                             "btts_picks", "halftime_btts_picks")
              for p in (doc.get(cat) or []) if p.get("fixture_id")}
    if not fx_ids:
        return {"date": date_str, "updated": False, "reason": "no_picks"}

    # Fetch all fixtures in one query
    matches_by_id: Dict[int, Dict[str, Any]] = {}
    cursor = db["matches"].find(
        {"fixture_id": {"$in": [int(x) for x in fx_ids]}},
        {"fixture_id": 1, "status": 1, "goals_home": 1, "goals_away": 1,
         "ht_home": 1, "ht_away": 1},
    )
    async for m in cursor:
        matches_by_id[int(m["fixture_id"])] = m

    changes = 0
    for cat in ("main_picks", "halftime_picks", "double_chance_picks",
                 "btts_picks", "halftime_btts_picks"):
        picks = doc.get(cat) or []
        for p in picks:
            fid = p.get("fixture_id")
            if fid is None:
                continue
            m = matches_by_id.get(int(fid))
            if not m:
                continue
            new_outcome = _grade_pick(p, m)
            if new_outcome != p.get("outcome"):
                p["outcome"] = new_outcome
                p["status"] = m.get("status")
                if new_outcome in ("hit", "miss"):
                    p["actual_home"] = m.get("goals_home")
                    p["actual_away"] = m.get("goals_away")
                    p["ht_home"] = m.get("ht_home")
                    p["ht_away"] = m.get("ht_away")
                    p["settled_at"] = datetime.now(timezone.utc).isoformat()
                elif new_outcome in ("cancelled", "postponed"):
                    p["settled_at"] = datetime.now(timezone.utc).isoformat()
                changes += 1

    doc["summary"] = _summarise(
        doc.get("main_picks") or [],
        doc.get("halftime_picks") or [],
        doc.get("double_chance_picks") or [],
        doc.get("btts_picks") or [],
        doc.get("halftime_btts_picks") or [],
    )
    doc["last_settled_at"] = datetime.now(timezone.utc).isoformat()
    await db[COLLECTION].update_one({"date": date_str}, {"$set": doc}, upsert=True)
    return {"date": date_str, "updated": True, "changes": changes,
            "summary": doc["summary"]}


# ── Read ──────────────────────────────────────────────────────────────

async def get_gold_daily_picks(db, date_str: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db[COLLECTION].find_one({"date": date_str}, {"_id": 0})
    return doc


# ── Accuracy overview (by league + by market, across all history) ─────

async def gold_accuracy_overview(
    db,
    days: int = 30,
    category: Optional[str] = None,
    min_samples: int = 1,
) -> Dict[str, Any]:
    """Aggregate hit-rates across the last `days` of GOLD graded markets.

    Returns: {global, by_league[], by_market[], by_category{}, by_day[]}.

    Iter 274 — The primary source is now ``gold_fixture_grades``: EVERY
    fixture on the GOLD schedule with ALL its gradable markets (~19 per
    game).  Dates that predate the full-coverage pipeline fall back to the
    legacy curated ``gold_daily_picks`` slates so history is preserved
    without double counting.

    Args:
        category: Optional filter — one of ``main``, ``halftime``,
            ``double_chance``, ``btts``, ``goals``, ``specials``.
        min_samples: Minimum ``graded`` (hits + misses) required for a
            league row to be returned.
    """
    from gold_fixture_grades import COLLECTION as GRADES_COLL, market_category

    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")

    OUTCOME_KEYS = ("hits", "misses", "voids", "cancelled", "postponed", "pending")
    OUTCOME_KEY = {
        "hit": "hits", "miss": "misses", "void": "voids",
        "cancelled": "cancelled", "postponed": "postponed",
        "pending": "pending",
    }

    def _empty() -> Dict[str, int]:
        return {k: 0 for k in OUTCOME_KEYS}

    global_totals = _empty()
    by_league: Dict[str, Dict[str, Any]] = {}
    by_market: Dict[str, Dict[str, Any]] = {}
    by_category: Dict[str, Dict[str, Any]] = {
        "main": _empty(),
        "halftime": _empty(),
        "double_chance": _empty(),
        "btts": _empty(),
        "goals": _empty(),
        "specials": _empty(),
    }
    by_day: Dict[str, Dict[str, Any]] = {}

    def _accumulate(day: str, league: str, country, league_id, market: str,
                    counts: Dict[str, int]):
        cat = market_category(market)
        if category and category != cat:
            return
        if day not in by_day:
            by_day[day] = {"date": day, **_empty()}
        if league not in by_league:
            by_league[league] = {
                "league_name": league, "country": country,
                "league_id": league_id, "by_market": {}, **_empty(),
            }
        lg_markets = by_league[league]["by_market"]
        if market not in lg_markets:
            lg_markets[market] = {"market_type": market, "category": cat, **_empty()}
        if market not in by_market:
            by_market[market] = {"market_type": market, "category": cat, **_empty()}
        for k in OUTCOME_KEYS:
            n = int(counts.get(k) or 0)
            if not n:
                continue
            global_totals[k] += n
            by_day[day][k] += n
            by_league[league][k] += n
            lg_markets[market][k] += n
            by_market[market][k] += n
            by_category[cat][k] += n

    # ── 1. Full-coverage source: gold_fixture_grades ──────────────────
    grade_dates: set = set()
    pipeline = [
        {"$match": {"date": {"$gte": since}}},
        {"$unwind": "$markets"},
        {"$match": mongo_row_filter("markets.")},
        {"$group": {
            "_id": {"date": "$date", "league": "$league_name",
                    "country": "$country", "league_id": "$league_id",
                    "market": "$markets.market_type"},
            "hits": {"$sum": {"$cond": [{"$eq": ["$markets.outcome", "hit"]}, 1, 0]}},
            "misses": {"$sum": {"$cond": [{"$eq": ["$markets.outcome", "miss"]}, 1, 0]}},
            "voids": {"$sum": {"$cond": [{"$eq": ["$markets.outcome", "void"]}, 1, 0]}},
            "cancelled": {"$sum": {"$cond": [{"$eq": ["$markets.outcome", "cancelled"]}, 1, 0]}},
            "postponed": {"$sum": {"$cond": [{"$eq": ["$markets.outcome", "postponed"]}, 1, 0]}},
            "pending": {"$sum": {"$cond": [{"$in": ["$markets.outcome", ["pending", None]]}, 1, 0]}},
        }},
    ]
    async for g in db[GRADES_COLL].aggregate(pipeline):
        gid = g["_id"]
        day = gid.get("date") or "?"
        grade_dates.add(day)
        _accumulate(day, gid.get("league") or "?", gid.get("country"),
                    gid.get("league_id"), gid.get("market") or "?", g)

    # ── 2. Legacy fallback: curated daily-pick slates (older dates) ───
    cursor = db[COLLECTION].find({"date": {"$gte": since}}, {"_id": 0})
    async for doc in cursor:
        day = doc.get("date")
        if day in grade_dates:
            continue  # full coverage exists — avoid double counting
        for cat_key in ("main_picks", "halftime_picks", "double_chance_picks",
                        "btts_picks", "halftime_btts_picks"):
            for p in drop_hidden(doc.get(cat_key) or []):
                key = OUTCOME_KEY.get(p.get("outcome", "pending"), "pending")
                _accumulate(day, p.get("league_name") or "?", p.get("country"),
                            p.get("league_id"), p.get("market_type") or "?",
                            {key: 1})

    def _finalise(row: Dict[str, Any]) -> Dict[str, Any]:
        g = row["hits"] + row["misses"]
        row["graded"] = g
        row["total"] = g + row["voids"] + row["pending"]
        row["hit_rate_pct"] = round(100 * row["hits"] / g, 1) if g else None
        return row

    for lg in by_league.values():
        lg["by_market"] = {
            m: _finalise(dict(v)) for m, v in lg["by_market"].items()
        }

    by_league_rows = sorted(
        (_finalise(v) for v in by_league.values()),
        key=lambda x: (-(x["hit_rate_pct"] or -1), -x["graded"]),
    )
    if min_samples > 1:
        by_league_rows = [r for r in by_league_rows if r["graded"] >= min_samples]

    by_market_rows = sorted(
        (_finalise(v) for v in by_market.values()),
        key=lambda x: (-(x["hit_rate_pct"] or -1), -x["graded"]),
    )
    by_category_rows = {k: _finalise(v) for k, v in by_category.items()}
    by_day_rows = sorted((_finalise(v) for v in by_day.values()), key=lambda x: x["date"])
    global_row = _finalise(dict(global_totals))

    return {
        "days": days,
        "since": since,
        "category": category,
        "min_samples": min_samples,
        "full_coverage_dates": len(grade_dates),
        "league_count": len(by_league_rows),
        "global": global_row,
        "by_league": by_league_rows,
        "by_market": by_market_rows,
        "by_category": by_category_rows,
        "by_day": by_day_rows,
    }
