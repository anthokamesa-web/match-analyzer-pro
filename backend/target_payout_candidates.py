"""Target Payout Builder — candidate-pool assembly (Phase 1).

A *candidate* is one (fixture, market, pick) row that the builder's
later search phase can combine into a parlay.  This module ONLY
reads existing prediction collections; it never writes, never calls
Betway, and never touches the placement path.

Primary source:   ``db.compiled_predictions``
Secondary:        —  (Phase 2 may add ``gold_fixture_grades`` for a
                      broader 7-day window; Phase 1 stays on the
                      pre-compiled per-day caches.)

Flow:
    1. Load the ``compiled_predictions`` docs for the requested day
       (``today`` and/or ``tomorrow``) across every tier.
    2. Flatten each prediction's ``top_predictions`` into one row
       per (match, market, pick) — the row carries all the fields
       the builder's scorer needs.
    3. Deduplicate: a fixture + market + pick that appears in
       multiple tiers is collapsed to the highest-confidence copy;
       the winning tier is preserved on the candidate for ranking.
    4. Filter:
         - pre-match only  (``exclude_live=True`` is the Phase 0
           lock — status must be ``NS``; fixtures in
           ``live_match_state`` are dropped)
         - ``min_confidence``
         - ``league_whitelist`` / ``league_blacklist``
         - ``market_whitelist``
         - iter-315 HT-subtab memo
    5. Sort by confidence desc.

Public API:
    ``async def assemble_candidate_pool(db, *, date_window,
            min_confidence, league_whitelist, league_blacklist,
            market_whitelist, exclude_live) -> dict``
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

TIERS = ("diamond", "platinum", "gold", "silver", "bronze")

# Statuses that mean "pre-match, placeable right now" per iter 315.
# Anything outside this set is dropped as not-upcoming.
PLACEABLE_STATUSES = {"NS", "TBD", "Not Started"}

# Statuses that indicate the fixture has already kicked off or
# finished.  Belt-and-suspenders: even if the fixture isn't in
# ``live_match_state``, these status codes exclude it.
NON_PREMATCH_STATUSES = {
    "1H", "HT", "2H", "ET", "P", "BT", "LIVE", "IN_PLAY",
    "FT", "AET", "PEN", "AWD", "WO",
    "SUSP", "INT", "CANC", "ABD", "PST",
}


def _norm_key(s: Optional[str]) -> str:
    """Lowercase + trim for whitelist/blacklist membership tests."""
    return (s or "").strip().lower()


def _norm_set(items: Optional[Iterable[str]]) -> Set[str]:
    return {_norm_key(x) for x in (items or []) if x}


def _match_status(match: Dict[str, Any]) -> str:
    """Pull the fixture status out of a ``compiled_predictions.
    predictions[*].match`` sub-doc.  The raw field is ``short``
    in some rows and ``status`` in others; both are checked."""
    return str(
        match.get("status")
        or match.get("short")
        or match.get("status_short")
        or ""
    ).strip()


def _kickoff_iso(match: Dict[str, Any]) -> Optional[str]:
    v = match.get("date") or match.get("kickoff") or match.get("kickoff_at")
    if not v:
        return None
    return str(v)


def _country_from_match(match: Dict[str, Any]) -> str:
    league = match.get("league") or {}
    if isinstance(league, dict):
        return str(league.get("country") or "").strip()
    return ""


def _league_name_from_match(match: Dict[str, Any]) -> str:
    league = match.get("league") or {}
    if isinstance(league, dict):
        return str(league.get("name") or "").strip()
    return str(league or "").strip()


def _team_name(team: Any) -> str:
    if isinstance(team, dict):
        return str(team.get("name") or "").strip()
    return str(team or "").strip()


async def _live_fixture_ids(db) -> Set[int]:
    """Fixture ids currently in ``live_match_state`` — these have
    kicked off and are excluded from the pre-match-only pool."""
    try:
        cursor = db.live_match_state.find(
            {}, {"_id": 0, "fixture_id": 1}
        )
        return {
            int(row["fixture_id"]) async for row in cursor
            if row and row.get("fixture_id") is not None
        }
    except Exception:
        return set()


def _is_pre_match(match: Dict[str, Any], live_fids: Set[int]) -> bool:
    fid = match.get("fixture_id")
    try:
        if fid is not None and int(fid) in live_fids:
            return False
    except (TypeError, ValueError):
        pass
    status = _match_status(match)
    if not status:
        # Unknown status → treat as pre-match (the pre-flight at
        # placement time catches anything still live).
        return True
    if status in NON_PREMATCH_STATUSES:
        return False
    return True  # includes PLACEABLE_STATUSES and other unknown codes


def _candidate_key(match_id: str, market_type: str,
                   prediction: str) -> Tuple[str, str, str]:
    """Identity key for deduplicating across tiers."""
    return (
        str(match_id or ""),
        str(market_type or "").strip().lower(),
        str(prediction or "").strip().lower(),
    )


async def _load_compiled_tiers(db, day: str) -> List[Dict[str, Any]]:
    """Fetch every tier's ``compiled_predictions`` doc for a day.
    Missing tiers are silently skipped."""
    out: List[Dict[str, Any]] = []
    cursor = db.compiled_predictions.find(
        {"day": day}, {"_id": 0}
    )
    async for doc in cursor:
        out.append(doc)
    return out


async def assemble_candidate_pool(
    db,
    *,
    date_window: str = "today",
    min_confidence: float = 55.0,
    league_whitelist: Optional[Iterable[str]] = None,
    league_blacklist: Optional[Iterable[str]] = None,
    market_whitelist: Optional[Iterable[str]] = None,
    exclude_live: bool = True,
) -> Dict[str, Any]:
    """Build the ranked, deduped, filtered candidate pool.

    See module docstring for the full data-flow.

    Returns a dict:
        {
          "date_window": str,
          "generated_at": iso8601,
          "total_candidates": int,
          "filtered_out": {min_confidence, league, market, ht_memo,
                           live, status},
          "candidates": [<candidate>, ...],
        }

    Each candidate:
        {
          "match_id":    str,
          "fixture_id":  int|None,
          "home_team":   str,
          "away_team":   str,
          "league":      str,
          "country":     str,
          "kickoff_at":  iso|None,
          "status":      str,
          "market_type": str,
          "prediction":  str,
          "odds":        float|None,
          "confidence":  float,
          "risk_level":  str|None,
          "tier":        "diamond"|"platinum"|"gold"|"silver"|"bronze",
          "edge":        float|None,
          "trust_score": int|None,
        }
    """
    # Date window → list of ``compiled_predictions.day`` labels.
    dw = (date_window or "today").strip().lower()
    if dw == "today":
        days = ["today"]
    elif dw == "tomorrow":
        days = ["tomorrow"]
    elif dw in ("next_7_days", "7d", "week"):
        # Phase 1 — compiled_predictions only carries today+tomorrow
        # buckets.  Return the union; Phase 2 may extend this by
        # joining ``gold_fixture_grades`` by kickoff range.
        days = ["today", "tomorrow"]
    else:
        raise ValueError(
            f"Unsupported date_window: {date_window!r} — expected "
            "'today', 'tomorrow' or 'next_7_days'."
        )

    lw = _norm_set(league_whitelist)
    lb = _norm_set(league_blacklist)
    mw = _norm_set(market_whitelist)

    # HT-memo (iter 315).
    try:
        from betway_eligibility import (
            ht_subtab_unavailable_leagues, _is_ht_market,
        )
        ht_memo = await ht_subtab_unavailable_leagues(db)
    except Exception:
        ht_memo = set()
        def _is_ht_market(label):  # fallback
            s = (label or "").strip().lower()
            return s.startswith("ht") or "first half" in s or "1st half" in s

    live_fids = await _live_fixture_ids(db) if exclude_live else set()

    # Dedupe table keyed on (match_id, market_type, prediction).
    best: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    dropped = {
        "min_confidence": 0,
        "league": 0,
        "market": 0,
        "ht_memo": 0,
        "live": 0,
        "status": 0,
    }

    for day in days:
        docs = await _load_compiled_tiers(db, day)
        for doc in docs:
            tier = str(doc.get("tier") or "").strip().lower() or "gold"
            for pred in doc.get("predictions") or []:
                match = pred.get("match") or {}
                match_id = match.get("id") or match.get("match_id")
                if not match_id:
                    continue
                # Pre-match-only gate (drop the WHOLE fixture, not
                # each of its markets).  Count once as either
                # ``live`` (fixture is in ``live_match_state``) or
                # ``status`` (status code says kicked-off / final).
                if exclude_live:
                    fid_raw = match.get("fixture_id")
                    try:
                        is_live = (fid_raw is not None
                                    and int(fid_raw) in live_fids)
                    except (TypeError, ValueError):
                        is_live = False
                    if is_live:
                        dropped["live"] += 1
                        continue
                    status_raw = _match_status(match)
                    if status_raw in NON_PREMATCH_STATUSES:
                        dropped["status"] += 1
                        continue

                league = _league_name_from_match(match)
                country = _country_from_match(match)
                league_key = _norm_key(league)
                home = _team_name(match.get("home_team"))
                away = _team_name(match.get("away_team"))
                status = _match_status(match)
                kickoff = _kickoff_iso(match)
                fixture_id = match.get("fixture_id") or match.get("id")

                league_pass = True
                if lw and league_key not in lw:
                    league_pass = False
                if lb and league_key in lb:
                    league_pass = False

                for mkt in pred.get("top_predictions") or []:
                    market_type = str(mkt.get("market_type") or "").strip()
                    prediction = str(mkt.get("prediction") or "").strip()
                    if not market_type or not prediction:
                        continue
                    try:
                        conf = float(mkt.get("confidence") or 0.0)
                    except (TypeError, ValueError):
                        conf = 0.0
                    odds = mkt.get("odds")
                    try:
                        odds = float(odds) if odds is not None else None
                    except (TypeError, ValueError):
                        odds = None

                    # Per-row drop accounting.  Order matters: we
                    # attribute to the *first* failure so totals
                    # don't double-count.  Fixture-level drops
                    # (live / finished status) have already been
                    # accounted for above.
                    if conf < float(min_confidence):
                        dropped["min_confidence"] += 1
                        continue
                    if not league_pass:
                        dropped["league"] += 1
                        continue
                    market_key = _norm_key(market_type)
                    if mw and market_key not in mw:
                        dropped["market"] += 1
                        continue
                    if _is_ht_market(market_type):
                        memo_key = f"{_norm_key(country)}|{league_key}"
                        if memo_key in ht_memo:
                            dropped["ht_memo"] += 1
                            continue

                    key = _candidate_key(match_id, market_type, prediction)
                    cand = {
                        "match_id": str(match_id),
                        "fixture_id": fixture_id,
                        "home_team": home,
                        "away_team": away,
                        "league": league,
                        "country": country,
                        "kickoff_at": kickoff,
                        "status": status,
                        "market_type": market_type,
                        "prediction": prediction,
                        "odds": odds,
                        "confidence": conf,
                        "risk_level": mkt.get("risk_level"),
                        "tier": tier,
                        "edge": mkt.get("edge"),
                        "trust_score": mkt.get("trust_score"),
                        # ── Correction (2026-02): identity passthrough ──
                        # ``prediction_key`` is the composite identity
                        # the Schedule's Quantum Engine already uses to
                        # pin a (fixture, market, pick) row.  Every
                        # downstream surface (BetSlip, Betway placement,
                        # audit) references this exact tuple — no new
                        # IDs are minted here.
                        "prediction_key": "|".join(key),
                        # Original compiled-prediction timestamp so the
                        # UI can show "generated N minutes ago" without
                        # re-reading the parent doc.
                        "generated_at": pred.get("generated_at"),
                        # Transparency marker: every candidate is a
                        # direct pass-through from the Schedule's
                        # Quantum Engine output.  No recomputation.
                        "source": "compiled_predictions",
                    }
                    prev = best.get(key)
                    if prev is None or conf > float(prev.get("confidence") or 0):
                        best[key] = cand

    candidates = sorted(
        best.values(),
        key=lambda c: (float(c.get("confidence") or 0.0)),
        reverse=True,
    )

    return {
        "date_window": dw,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_candidates": len(candidates),
        "filtered_out": dropped,
        "candidates": candidates,
    }
