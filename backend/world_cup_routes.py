"""Iter 145bo — FIFA World Cup 2026 dedicated routes.

Surface the full tournament schedule grouped by stage (Group Stage,
Round of 16, Quarter-Finals (q8), Semi-Finals (q4), Final (q2)) and
build a "predicted champion" by recursively projecting Quantum's
match winners through the bracket.

Endpoints:
  GET /api/world-cup/overview         → status + round counts
  GET /api/world-cup/round/{stage}    → fixtures + per-match picks
  GET /api/world-cup/champion         → predicted winner + full path
  POST /api/world-cup/sync            → admin-trigger fixture refresh

Persistence:
  - Match docs live in `db.matches` (shared with the rest of the app).
  - Quantum predictions in `db.quantum_predictions` — built on demand,
    cached forever (matches the new no-TTL archive policy from 145bm).
  - Champion projection in `db.world_cup_projection` so the calendar
    on the front-end can fetch the up-to-date pick in one round-trip.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query

# Iter 145bo — Track in-flight lazy background generation so concurrent
# page loads don't fan out duplicate work.  Module-level set of fixture
# IDs currently being filled.  Cleared automatically once the task
# finishes (success OR failure).
_LAZY_INFLIGHT: set = set()
_LAZY_LOCK = asyncio.Lock()

logger = logging.getLogger(__name__)

WC_LEAGUE_ID = 1                # FIFA World Cup canonical id on API-Sports
WC_SEASON = 2026                # Active edition

# Round-label patterns from API-Sports.  Lowercase comparison.
ROUND_PATTERNS = {
    "group": [r"group stage", r"group [a-l]"],
    # Iter 240 — the 2026 World Cup is the first 48-team edition, so
    # the knockout bracket starts at Round of 32 (top-2 + best 8 thirds
    # from 12 groups = 32 teams).  Existing 32-team editions kept their
    # original Round of 16 labelling — both patterns coexist here.
    "r32":   [r"round of 32", r"1/16"],
    "r16":   [r"round of 16", r"1/8"],
    "qf":    [r"quarter[- ]?final", r"1/4"],
    "sf":    [r"semi[- ]?final", r"1/2"],
    "final": [r"^final$", r"3rd place|third[- ]?place"],
}


def _classify_round(round_label: Optional[str]) -> Optional[str]:
    if not round_label:
        return None
    rl = round_label.lower()
    for stage, patterns in ROUND_PATTERNS.items():
        if any(re.search(p, rl) for p in patterns):
            # 3rd-place play-off rides with the Final stage.
            return stage
    return None


def _pick_winner_from_markets(markets: List[Dict[str, Any]],
                              home_name: str, away_name: str) -> Tuple[str, float]:
    """Walk the Quantum/Classic market list, prefer DNB / Match Result
    picks, and return (winning_team_name, confidence_pct)."""
    by_mt = {(m.get("market_type") or ""): m for m in markets or []}
    # Knockout matches always have a winner (extra time + pens), so
    # DNB picks are most informative.
    for key in ("Draw No Bet (DNB)", "Match Result", "1X2"):
        m = by_mt.get(key)
        if not m:
            continue
        pred = (m.get("prediction") or "").lower()
        conf = float(m.get("confidence") or 0)
        if "home" in pred:
            return home_name, conf
        if "away" in pred:
            return away_name, conf
        # Plain "draw" — fall through; knockouts go to PKs.
    # Fallback: just pick the home team with 50/50 confidence.
    return home_name, 50.0


def _top_markets(markets: List[Dict[str, Any]], n: int = 6) -> List[Dict[str, Any]]:
    """Return the top-N markets ranked by confidence — same shape used
    by HomePage's `top_predictions` so the WC card can reuse the
    multi-market list."""
    out = []
    for m in (markets or []):
        if not m.get("market_type") or not m.get("prediction"):
            continue
        out.append({
            "market_type": m.get("market_type"),
            "prediction": m.get("prediction"),
            "confidence": round(float(m.get("confidence") or 0), 1),
            "risk_level": m.get("risk_level"),
            "rationale": m.get("rationale") or "",
            "raw_confidence": m.get("raw_confidence"),
            "calibration_pp": m.get("calibration_pp"),
            "kelly_stake_pct": m.get("kelly_stake_pct"),
        })
    out.sort(key=lambda x: -x["confidence"])
    return out[:n]


def _format_picks(home_name: str, away_name: str,
                  classic: Dict[str, Any], quantum: Dict[str, Any]) -> Dict[str, Any]:
    """Build a tidy `pick` object for the UI showing Classic vs Quantum.

    Iter 145bo — Returns BOTH a single-winner summary (used by the
    bracket projection) AND the full top-markets list (used by the
    match card so users see all markets like Today's picks).
    """
    out: Dict[str, Any] = {}
    classic_markets = (classic or {}).get("markets") or []
    quantum_markets = (quantum or {}).get("markets") or []
    if classic_markets:
        winner, conf = _pick_winner_from_markets(classic_markets, home_name, away_name)
        out["classic"] = {
            "winner": winner,
            "confidence": round(conf, 1),
            "top_predictions": _top_markets(classic_markets),
        }
    if quantum_markets:
        winner, conf = _pick_winner_from_markets(quantum_markets, home_name, away_name)
        out["quantum"] = {
            "winner": winner,
            "confidence": round(conf, 1),
            "top_predictions": _top_markets(quantum_markets),
        }
    return out


def _is_knockout(stage: str) -> bool:
    return stage in {"r32", "r16", "qf", "sf", "final"}


async def _fetch_wc_matches(db) -> List[Dict[str, Any]]:
    """Pull every World Cup fixture from db.matches.  Includes finished
    matches so completed knockouts feed into the bracket projection."""
    docs = []
    async for m in db.matches.find(
        {"league.id": WC_LEAGUE_ID},
        {"_id": 0},
    ).sort("date", 1):
        docs.append(m)
    return docs


async def _generate_quantum_for_fixture(db, m: Dict[str, Any]) -> None:
    """Background helper — generate + persist one Quantum prediction."""
    fid = int(m.get("fixture_id"))
    try:
        from quantum_engine import predict_match
        home = m.get("home_team") or {}
        away = m.get("away_team") or {}
        league = m.get("league") or {}
        result = await predict_match(
            db,
            home_team_id=home.get("id"),
            away_team_id=away.get("id"),
            home_team_name=home.get("name") or "Home",
            away_team_name=away.get("name") or "Away",
            league_id=league.get("id"),
            league_name=league.get("name") or "",
            upcoming_kickoff_iso=m.get("date"),
        )
        result["fixture_id"] = fid
        result["generated_at"] = datetime.now(timezone.utc).isoformat()
        result["lazy_world_cup"] = True
        await db.quantum_predictions.update_one(
            {"fixture_id": fid}, {"$set": result}, upsert=True,
        )
    except Exception as e:
        logger.debug("[wc-bg] quantum fid=%s failed: %s", fid, e)


async def _generate_classic_for_fixture(db, m: Dict[str, Any]) -> None:
    """Background helper — generate + persist one Classic prediction.

    Iter 145bo — Runs `generate_professional_prediction` (heavy, ~3-5s
    per match) without blocking the HTTP route.  Persists ALL markets
    from the prediction so the WC card can surface full top-markets
    just like Today's picks.
    """
    fid = int(m.get("fixture_id"))
    try:
        from server import generate_professional_prediction
        from types import SimpleNamespace
        match_shim = SimpleNamespace(
            id=str(m.get("id") or m.get("fixture_id")),
            fixture_id=m.get("fixture_id"),
            home_team=SimpleNamespace(**(m.get("home_team") or {})),
            away_team=SimpleNamespace(**(m.get("away_team") or {})),
            league=SimpleNamespace(**(m.get("league") or {})),
            date=m.get("date"),
            match_date=m.get("date"),
            kickoff_time=m.get("date"),
            status=m.get("status"),
        )
        pred = await generate_professional_prediction(match_shim)
        if not pred:
            return
        pred_doc = {
            "fixture_id": fid,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "lazy_world_cup": True,
            "markets": [
                {
                    "market_type": mk.market_type,
                    "prediction": mk.prediction,
                    "confidence": mk.confidence,
                    "risk_level": mk.risk_level,
                    "rationale": getattr(mk, "rationale", "") or "",
                }
                for mk in (pred.markets or [])
            ],
        }
        await db.predictions.update_one(
            {"fixture_id": fid}, {"$set": pred_doc}, upsert=True,
        )
    except Exception as e:
        logger.debug("[wc-bg] classic fid=%s failed: %s", fid, e)


async def _lazy_backfill_loop(db, missing_q: List[int], missing_c: List[int]) -> None:
    """Background worker — process missing predictions sequentially in
    one task so we don't fan out N parallel heavy calls.  Caps each
    engine to 24 fixtures per invocation; tracks in-flight FIDs in
    `_LAZY_INFLIGHT` to dedupe concurrent page loads."""
    try:
        needed = set(missing_q) | set(missing_c)
        if not needed:
            return
        match_by_fid: Dict[int, Dict[str, Any]] = {}
        async for m in db.matches.find(
            {"fixture_id": {"$in": list(needed)}}, {"_id": 0},
        ):
            match_by_fid[int(m["fixture_id"])] = m

        for fid in missing_q[:24]:
            m = match_by_fid.get(fid)
            if m:
                await _generate_quantum_for_fixture(db, m)

        for fid in missing_c[:24]:
            m = match_by_fid.get(fid)
            if m:
                await _generate_classic_for_fixture(db, m)
    except Exception as e:
        logger.warning("[wc-bg] lazy backfill outer failure: %s", e)
    finally:
        # Release in-flight slots.
        async with _LAZY_LOCK:
            for fid in list(missing_q) + list(missing_c):
                _LAZY_INFLIGHT.discard(fid)


async def _resolve_predictions(db, fixture_ids: List[int]) -> Tuple[Dict, Dict]:
    """Return ({fid: classic_pred}, {fid: quantum_pred}).

    Iter 145bo — Returns whatever is already cached IMMEDIATELY and
    spawns a fire-and-forget background task to generate any missing
    predictions.  Subsequent page loads will surface the new picks.
    This keeps the HTTP route well under the 60s ingress timeout, even
    for the full 24-match World Cup slate.
    """
    if not fixture_ids:
        return {}, {}
    classic_by_fid: Dict[int, Dict[str, Any]] = {}
    quantum_by_fid: Dict[int, Dict[str, Any]] = {}
    async for p in db.predictions.find(
        {"fixture_id": {"$in": fixture_ids}}, {"_id": 0},
    ):
        classic_by_fid[int(p["fixture_id"])] = p
    async for q in db.quantum_predictions.find(
        {"fixture_id": {"$in": fixture_ids}}, {"_id": 0},
    ):
        quantum_by_fid[int(q["fixture_id"])] = q

    missing_q = [fid for fid in fixture_ids if fid not in quantum_by_fid]
    missing_c = [fid for fid in fixture_ids if fid not in classic_by_fid]
    if not (missing_q or missing_c):
        return classic_by_fid, quantum_by_fid

    # Skip any FIDs that are already being generated by another concurrent
    # request — prevents duplicate heavy work on parallel page loads.
    async with _LAZY_LOCK:
        missing_q = [fid for fid in missing_q if fid not in _LAZY_INFLIGHT]
        missing_c = [fid for fid in missing_c if fid not in _LAZY_INFLIGHT]
        for fid in missing_q[:24] + missing_c[:24]:
            _LAZY_INFLIGHT.add(fid)

    if missing_q or missing_c:
        # Fire-and-forget — the route returns immediately; background
        # task fills the cache so the next page load shows the picks.
        try:
            asyncio.create_task(_lazy_backfill_loop(db, missing_q, missing_c))
        except Exception as e:
            logger.warning("[wc] failed to schedule lazy backfill: %s", e)

    return classic_by_fid, quantum_by_fid


def _classify_matches(matches: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    """Bucket WC fixtures into our 5 stages."""
    buckets = defaultdict(list)
    for m in matches:
        stage = _classify_round((m.get("league") or {}).get("round"))
        if stage:
            buckets[stage].append(m)
    for st in buckets:
        buckets[st].sort(key=lambda m: m.get("date") or "")
    return buckets


async def _project_champion(
    db, buckets: Dict[str, List[Dict[str, Any]]],
) -> Optional[Dict[str, Any]]:
    """Walk r32 → r16 → qf → sf → final and build a champion projection.

    For each match in the earliest unsettled stage we use Quantum's pick.
    If a knockout slot has a real settled result we use it instead of
    the projection (so completed wins anchor the bracket).
    """
    # Order: r32 → r16 → qf → sf → final  (R32 only present in 48-team
    # WC editions; for older 32-team editions buckets["r32"] is empty
    # and the projection naturally starts at R16, so the same code
    # path handles both formats.)
    stages_ordered = ["r32", "r16", "qf", "sf", "final"]
    fids = []
    for st in stages_ordered:
        for m in buckets.get(st, []):
            fids.append(int(m.get("fixture_id")))
    classic, quantum = await _resolve_predictions(db, fids)

    # Build path as a list of {stage, fixture_id, winner, confidence, settled}.
    path: List[Dict[str, Any]] = []

    def _project_match(m: Dict[str, Any], stage: str) -> Dict[str, Any]:
        home = (m.get("home_team") or {}).get("name") or "Home"
        away = (m.get("away_team") or {}).get("name") or "Away"
        fid = int(m.get("fixture_id"))
        if (m.get("status") or "") in {"FT", "AET", "PEN"}:
            gh, ga = m.get("goals_home"), m.get("goals_away")
            if gh is not None and ga is not None:
                if gh > ga:
                    return {"stage": stage, "fixture_id": fid, "winner": home,
                            "confidence": 100.0, "settled": True,
                            "score": f"{gh}-{ga}"}
                if ga > gh:
                    return {"stage": stage, "fixture_id": fid, "winner": away,
                            "confidence": 100.0, "settled": True,
                            "score": f"{gh}-{ga}"}
        q = quantum.get(fid)
        winner, conf = _pick_winner_from_markets(
            (q or {}).get("markets") or [], home, away,
        )
        return {"stage": stage, "fixture_id": fid, "winner": winner,
                "confidence": round(conf, 1), "settled": False}

    for st in stages_ordered:
        for m in buckets.get(st, []):
            path.append(_project_match(m, st))

    if not path:
        return None

    # Champion is winner of the Final.  Look up the last "final" entry
    # that isn't the third-place play-off (we don't try to disambiguate
    # here — first chronological final entry is the championship game).
    final_picks = [p for p in path if p["stage"] == "final"]
    champion = final_picks[0] if final_picks else path[-1]

    # Compute compound confidence as product across the path of the
    # champion (rough — the champion has to win every remaining KO match).
    champ_name = champion["winner"]
    compound = 1.0
    contributing_matches = 0
    for p in path:
        if p["winner"] == champ_name and not p.get("settled"):
            compound *= max(0.01, min(0.99, p["confidence"] / 100.0))
            contributing_matches += 1
    if contributing_matches == 0:
        compound_pct = champion["confidence"]
    else:
        compound_pct = round(compound * 100, 1)

    projection = {
        "champion": champ_name,
        "champion_confidence": compound_pct,
        "matches_to_win": contributing_matches,
        "path": path,
        "projected_at": datetime.now(timezone.utc).isoformat(),
    }
    # Persist projection so the homepage banner can read it in one query.
    try:
        await db.world_cup_projection.update_one(
            {"_id": "current"},
            {"$set": projection},
            upsert=True,
        )
    except Exception as _e:
        logger.debug("[wc] projection persist failed: %s", _e)
    return projection


def build_world_cup_router(db, get_current_admin) -> APIRouter:
    router = APIRouter()

    @router.get("/world-cup/overview")
    async def world_cup_overview():
        """High-level status — counts per stage + champion projection."""
        matches = await _fetch_wc_matches(db)
        buckets = _classify_matches(matches)
        projection = await _project_champion(db, buckets)
        return {
            "league_id": WC_LEAGUE_ID,
            "season": WC_SEASON,
            "total_fixtures": len(matches),
            "by_stage": {
                k: {
                    "count": len(buckets.get(k, [])),
                    "settled": sum(
                        1 for m in buckets.get(k, [])
                        if (m.get("status") or "") in {"FT", "AET", "PEN"}
                    ),
                }
                for k in ("group", "r32", "r16", "qf", "sf", "final")
            },
            "champion_projection": projection,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    @router.get("/world-cup/round/{stage}")
    async def world_cup_round(stage: str):
        """Return fixtures + Classic/Quantum picks for one stage.

        stage ∈ {group, r32, r16, qf, sf, final}
        """
        if stage not in {"group", "r32", "r16", "qf", "sf", "final"}:
            raise HTTPException(status_code=400, detail="bad stage")
        matches = await _fetch_wc_matches(db)
        buckets = _classify_matches(matches)
        items = buckets.get(stage, [])
        fids = [int(m.get("fixture_id")) for m in items if m.get("fixture_id")]
        classic, quantum = await _resolve_predictions(db, fids)

        out_items = []
        for m in items:
            fid = int(m.get("fixture_id"))
            home = (m.get("home_team") or {}).get("name") or "Home"
            away = (m.get("away_team") or {}).get("name") or "Away"
            picks = _format_picks(home, away, classic.get(fid), quantum.get(fid))
            status = m.get("status") or "NS"
            gh, ga = m.get("goals_home"), m.get("goals_away")
            actual = (
                f"{gh}-{ga}" if status in {"FT", "AET", "PEN"} and gh is not None else None
            )
            # Iter 145bn — Hit tracking: compare Classic/Quantum picks
            # against the actual winner once the match settles.
            hit = {}
            if actual and status in {"FT", "AET", "PEN"}:
                if gh is not None and ga is not None:
                    actual_winner = home if gh > ga else away if ga > gh else "Draw"
                    for engine_key in ("classic", "quantum"):
                        ep = picks.get(engine_key)
                        if ep:
                            hit[engine_key] = (
                                "hit" if ep["winner"] == actual_winner
                                else "miss" if actual_winner != "Draw"
                                else "void"
                            )
            out_items.append({
                "fixture_id": fid,
                "kickoff": m.get("date"),
                "status": status,
                "home_team": m.get("home_team"),
                "away_team": m.get("away_team"),
                "venue": m.get("venue"),
                "round": (m.get("league") or {}).get("round"),
                "goals_home": gh, "goals_away": ga,
                "actual": actual,
                "picks": picks,
                "hit": hit,
            })
        return {
            "stage": stage,
            "count": len(out_items),
            "items": out_items,
            "lazy_pending": {
                "classic": sum(1 for it in out_items if not it["picks"].get("classic")),
                "quantum": sum(1 for it in out_items if not it["picks"].get("quantum")),
            },
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

    @router.get("/world-cup/champion")
    async def world_cup_champion():
        """Latest persisted champion projection — fast, no recompute."""
        doc = await db.world_cup_projection.find_one({"_id": "current"}, {"_id": 0})
        if not doc:
            # Trigger an on-demand compute so first hit isn't empty.
            matches = await _fetch_wc_matches(db)
            buckets = _classify_matches(matches)
            doc = await _project_champion(db, buckets)
        return doc or {"champion": None, "champion_confidence": None, "path": []}

    @router.post("/world-cup/sync")
    async def world_cup_sync(
        current_user=Depends(get_current_admin),
    ):
        """Admin: pull every FIFA World Cup 2026 fixture from API-Sports.

        Uses the season-scoped query so we capture the full 104-match
        slate (group + R16 + QF + SF + Final + 3rd-place) in one call,
        rather than the `next=N` window which caps at 99 fixtures.
        Idempotent — upserts into `db.matches`.
        """
        import asyncio
        import requests
        from fixtures_sync import _to_match_doc

        api_key = os.environ.get("RAPIDAPI_KEY")
        if not api_key:
            raise HTTPException(status_code=500, detail="RAPIDAPI_KEY missing in env")

        def _fetch():
            try:
                r = requests.get(
                    "https://v3.football.api-sports.io/fixtures",
                    headers={"x-apisports-key": api_key},
                    params={"league": WC_LEAGUE_ID, "season": WC_SEASON},
                    timeout=25,
                )
                if r.status_code != 200:
                    return {"error": f"HTTP {r.status_code}"}
                d = r.json()
                if d.get("errors"):
                    return {"error": str(d["errors"])}
                return {"fixtures": d.get("response") or []}
            except Exception as e:
                return {"error": str(e)}

        result = await asyncio.to_thread(_fetch)
        if result.get("error"):
            raise HTTPException(status_code=502, detail=result["error"])

        fixtures = result.get("fixtures") or []
        upserts = 0
        for fx in fixtures:
            # Use match_day derived from fixture date so the schedule
            # page can group them.
            dt_iso = (fx.get("fixture") or {}).get("date") or ""
            match_day = dt_iso[:10] if dt_iso else "unknown"
            doc = _to_match_doc(fx, match_day)
            if not doc:
                continue
            await db.matches.update_one(
                {"fixture_id": doc["fixture_id"]},
                {"$set": doc},
                upsert=True,
            )
            upserts += 1

        # Invalidate the cached projection so the next /overview call
        # rebuilds with the new fixtures.
        try:
            await db.world_cup_projection.delete_one({"_id": "current"})
        except Exception:
            pass

        return {
            "success": True,
            "league_id": WC_LEAGUE_ID,
            "season": WC_SEASON,
            "fetched": len(fixtures),
            "upserted": upserts,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        }

    return router
