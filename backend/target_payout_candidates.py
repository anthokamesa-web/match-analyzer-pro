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
from hidden_picks import is_hidden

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


async def _load_compiled_for_date(db, date_str: str) -> List[Dict[str, Any]]:
    """Fetch every tier's ``compiled_predictions`` doc whose
    authoritative ``date`` field (ISO datetime at UTC midnight)
    matches the given ``YYYY-MM-DD``.  LEGACY path — kept as a
    fallback for the small (10-doc) per-day tiered snapshot.
    The live-data path lives in ``_load_live_for_date`` below.
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    try:
        day = _dt.strptime(date_str.strip()[:10], "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        raise ValueError(
            f"Invalid prediction_date {date_str!r} — expected YYYY-MM-DD."
        )
    start = _dt(day.year, day.month, day.day, tzinfo=_tz.utc)
    end = start + _td(days=1)
    start_iso = start.isoformat()
    end_iso = end.isoformat()
    out: List[Dict[str, Any]] = []
    cursor = db.compiled_predictions.find(
        {"date": {"$gte": start_iso, "$lt": end_iso}},
        {"_id": 0},
    )
    async for doc in cursor:
        out.append(doc)
    return out


async def _load_live_for_date(db, date_str: str) -> List[Dict[str, Any]]:
    """Live path: join ``db.matches`` × ``db.predictions`` for
    the given UTC calendar day and return a single
    compiled_predictions-shaped doc the existing flatten + dedupe
    + filter logic can consume unchanged.

    This is the authoritative source the Schedule page reads.
    ``compiled_predictions`` is a sparse per-day tiered snapshot
    that may be days or weeks stale (one doc per tier per label),
    whereas ``db.predictions`` carries ~142k rolling per-fixture
    prediction docs that mirror the live engine output.

    Returns an empty list when the selected day has no fixtures
    with predictions — NEVER falls through to kickoff or to a
    different date.
    """
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    try:
        day = _dt.strptime(date_str.strip()[:10], "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        raise ValueError(
            f"Invalid prediction_date {date_str!r} — expected YYYY-MM-DD."
        )
    start = _dt(day.year, day.month, day.day, tzinfo=_tz.utc)
    end = start + _td(days=1)
    start_iso = start.isoformat()
    end_iso = end.isoformat()

    # 1) Matches playing on this UTC day.
    match_rows: List[Dict[str, Any]] = []
    try:
        cursor = db.matches.find(
            {"date": {"$gte": start_iso, "$lt": end_iso}},
            {"_id": 0, "id": 1, "fixture_id": 1, "status": 1,
             "date": 1, "league": 1, "home_team": 1, "away_team": 1,
             "timestamp": 1, "match_day": 1},
        )
        async for m in cursor:
            match_rows.append(m)
    except Exception:
        return []
    if not match_rows:
        return []
    match_ids = [m.get("id") for m in match_rows if m.get("id")]

    # 2) Predictions for these matches — one $in query.
    pred_by_match: Dict[str, Dict[str, Any]] = {}
    try:
        cursor = db.predictions.find(
            {"match_id": {"$in": match_ids}},
            {"_id": 0, "match_id": 1, "markets": 1, "generated_at": 1},
        )
        async for p in cursor:
            pred_by_match[str(p.get("match_id") or "")] = p
    except Exception:
        return []

    # 3) Assemble into the compiled_predictions shape the existing
    # flatten + dedupe + filter logic expects.
    preds: List[Dict[str, Any]] = []
    for m in match_rows:
        mid = str(m.get("id") or "")
        p = pred_by_match.get(mid)
        if not p or not p.get("markets"):
            continue
        preds.append({
            "match": m,
            "top_predictions": p.get("markets") or [],
            "generated_at": p.get("generated_at"),
        })
    if not preds:
        return []
    return [{
        "day": "custom_date",
        "tier": "gold",
        "date": start_iso,
        "predictions": preds,
    }]


async def available_prediction_dates(db) -> List[Dict[str, Any]]:
    """Return every distinct UTC calendar day for which the
    Schedule's live prediction store (``db.predictions``) has at
    least one match-level prediction row.  Powers the UI's
    date-picker availability list.

    Shape:
        [{date: "YYYY-MM-DD", total_predictions: int},
         ...]  sorted by date descending.

    Semantics: ``date`` is the MATCH DATE (the UTC day the fixture
    is played) — same semantic the Schedule page uses.  Counts
    reflect the number of matches on that day that have >= 1
    prediction row (not the raw count of market entries, which
    would inflate numbers).

    Also merges in any dates that only exist in the legacy
    ``compiled_predictions`` snapshot so nothing is lost when the
    live store is pruned.
    """
    counts: Dict[str, int] = {}

    # ── Live path: db.predictions × db.matches ────────────────────
    try:
        pred_match_ids = await db.predictions.distinct("match_id")
    except Exception:
        pred_match_ids = []
    if pred_match_ids:
        try:
            cursor = db.matches.find(
                {"id": {"$in": pred_match_ids}},
                {"_id": 0, "id": 1, "date": 1},
            )
            async for m in cursor:
                d = str(m.get("date") or "")[:10]
                if not d:
                    continue
                counts[d] = counts.get(d, 0) + 1
        except Exception:
            pass

    # ── Legacy compiled_predictions snapshot (additive) ───────────
    try:
        cursor = db.compiled_predictions.find(
            {}, {"_id": 0, "date": 1, "predictions": 1},
        )
        async for doc in cursor:
            raw_date = str(doc.get("date") or "")[:10]
            if not raw_date:
                continue
            count = len(doc.get("predictions") or [])
            # Legacy docs are per-tier; the live path already
            # accounts for unique matches, so only use the legacy
            # count when the live path missed the date entirely.
            if raw_date not in counts and count > 0:
                counts[raw_date] = count
    except Exception:
        pass

    out = [
        {"date": d, "total_predictions": n}
        for d, n in counts.items()
    ]
    return sorted(out, key=lambda r: r["date"], reverse=True)


async def assemble_candidate_pool(
    db,
    *,
    date_window: str = "today",
    prediction_date: Optional[str] = None,
    min_confidence: float = 55.0,
    league_whitelist: Optional[Iterable[str]] = None,
    league_blacklist: Optional[Iterable[str]] = None,
    market_whitelist: Optional[Iterable[str]] = None,
    exclude_live: bool = True,
) -> Dict[str, Any]:
    """Build the ranked, deduped, filtered candidate pool.

    See module docstring for the full data-flow.

    Correction (2026-02):
        ``prediction_date`` — explicit ``YYYY-MM-DD`` targeting a
        historical / future bucket by the AUTHORITATIVE per-doc
        ``date`` field (not kickoff).  When provided, overrides
        ``date_window`` and performs a single scoped query.  No
        fallback to match-kickoff date; empty result → empty pool.

    Returns a dict:
        {
          "date_window": str,
          "prediction_date": str|None,
          "generated_at": iso8601,
          "total_candidates": int,
          "filtered_out": {min_confidence, league, market, ht_memo,
                           live, status},
          "candidates": [<candidate>, ...],
        }
    """
    # Date resolution.  ``prediction_date`` wins when provided.
    docs_by_label: List[Dict[str, Any]] = []
    effective_prediction_date: Optional[str] = None
    if prediction_date:
        # Live path first (joins ``db.matches`` × ``db.predictions``
        # — the same source the Schedule renders from); fall back
        # to the legacy ``compiled_predictions`` tiered snapshot
        # only when the live store has nothing for that day.  We
        # NEVER synthesise predictions — both paths return [] when
        # no data exists for the chosen date.
        docs_by_label = await _load_live_for_date(db, prediction_date)
        if not docs_by_label:
            docs_by_label = await _load_compiled_for_date(db, prediction_date)
        effective_prediction_date = str(prediction_date).strip()[:10]
        dw = "custom_date"
    else:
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
        for day in days:
            docs_by_label.extend(await _load_compiled_tiers(db, day))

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

    # 2026-11-III — Betway calendar pre-filter.  The candidate pool
    # must never contain legs whose (country, league) pair isn't
    # currently on Betway's menu — otherwise Target Payout builds
    # slips that always fail "Add to BetSlip" with
    # ``fixture_not_on_betway_calendar``.  ``betway_league_last_seen``
    # is the same collection BetSlip eligibility uses.
    # Fail-open: if the collection is empty or the import fails,
    # skip this gate so an availability-service hiccup doesn't
    # wipe out every candidate.
    betway_live_keys: Optional[Set[Tuple[str, str]]] = None
    try:
        from betway_league_last_seen import (
            recently_seen_keys, _norm as _bw_norm,
            _country_norm as _bw_country_norm,
        )
        betway_live_keys = await recently_seen_keys(db)
        if not betway_live_keys:
            betway_live_keys = None   # fail-open
    except Exception:
        betway_live_keys = None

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
        "not_on_betway_calendar": 0,
    }

    for doc in docs_by_label:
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

                # 2026-11-III — Betway-calendar gate.  Skip every
                # candidate whose (country, league) hasn't been seen
                # on Betway's menu in the last recency window.
                # Counted per fixture (once, before the markets loop)
                # so ``dropped["not_on_betway_calendar"]`` reflects
                # real fixture counts, not inflated per-market counts.
                betway_pass = True
                if betway_live_keys is not None:
                    _ck = _bw_country_norm(country)
                    _nk = _bw_norm(league)
                    if _nk and (_ck, _nk) not in betway_live_keys:
                        betway_pass = False

                for mkt in pred.get("top_predictions") or []:
                    market_type = str(mkt.get("market_type") or "").strip()
                    prediction = str(mkt.get("prediction") or "").strip()
                    if not market_type or not prediction or is_hidden(market_type, prediction):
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
                    if not betway_pass:
                        dropped["not_on_betway_calendar"] += 1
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
        "prediction_date": effective_prediction_date,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_candidates": len(candidates),
        "filtered_out": dropped,
        "candidates": candidates,
    }
