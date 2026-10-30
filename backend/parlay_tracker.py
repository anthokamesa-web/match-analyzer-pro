"""
parlay_tracker.py — Iter (hit tracker display enrichment)

Pure DISPLAY-side helper. Given an autopilot parlay slip (or x5/t20
rollover day), enrich every leg with:

* ``tracker`` — one of "hit" | "miss" | "void" | "live" | "pending"
* ``score_home`` / ``score_away`` / ``status`` / ``minute`` / ``fixture_id``

And attach a top-level ``slip_tracker`` summarising the whole slip
(hit when every leg hit, miss on any miss, live if any leg is in play,
otherwise pending).

Reads only — never mutates ``prediction_results``, ``matches`` or any
betting / settlement collection.  Safe to call on every list refresh.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

LIVE_STATUSES = {"1H", "2H", "HT", "ET", "LIVE", "P", "BT"}
FINISHED_STATUSES = {"FT", "AET", "PEN", "FINISHED"}


def _slip_tracker(leg_trackers: List[str]) -> str:
    if not leg_trackers:
        return "pending"
    if any(t == "miss" for t in leg_trackers):
        return "miss"
    if all(t == "hit" for t in leg_trackers):
        return "hit"
    if any(t == "live" for t in leg_trackers):
        return "live"
    # No miss, no live, not all hit → mix of hit + void or all void.
    if any(t == "pending" for t in leg_trackers):
        return "pending"
    # All settled (hit / void) but not all hit → treat as void.
    return "void"


def _match_result_row(rows: List[Dict[str, Any]],
                      market_label: str,
                      pick: str) -> Optional[Dict[str, Any]]:
    """Mirror strategy_settler._match_result_row (loose compare).

    prediction_results stores one row per market with ``outcome`` as
    True/False/None.  We look it up by the leg's market_label + pick.
    """
    if not rows:
        return None
    ml = (market_label or "").strip().lower()
    pk = (pick or "").strip().lower()
    # exact match first
    for r in rows:
        if (r.get("market_label") or "").strip().lower() == ml and \
           (r.get("prediction") or r.get("pick") or "").strip().lower() == pk:
            return r
    # loose contains fallback
    for r in rows:
        rml = (r.get("market_label") or "").strip().lower()
        rpk = (r.get("prediction") or r.get("pick") or "").strip().lower()
        if ml and ml in rml and pk and pk in rpk:
            return r
    return None


async def _load_match(db, match_id: Optional[str],
                      fixture_id: Optional[Any]) -> Optional[Dict[str, Any]]:
    if match_id:
        m = await db.matches.find_one({"id": match_id}, {"_id": 0})
        if m:
            return m
    if fixture_id is not None:
        try:
            fid = int(fixture_id)
        except (TypeError, ValueError):
            fid = None
        if fid is not None:
            m = await db.matches.find_one({"fixture_id": fid}, {"_id": 0})
            if m:
                return m
    return None


async def _load_outcome(db, match_id: Optional[str],
                        fixture_id: Optional[Any],
                        market_label: str,
                        pick: str) -> Optional[bool]:
    """Return True/False/None from prediction_results for this leg."""
    try:
        fid_int = int(fixture_id) if fixture_id is not None else None
    except (TypeError, ValueError):
        fid_int = None
    doc = None
    if fid_int is not None:
        doc = await db.prediction_results.find_one(
            {"fixture_id": fid_int}, {"_id": 0, "results": 1},
        )
    if not doc and match_id:
        doc = await db.prediction_results.find_one(
            {"match_id": match_id}, {"_id": 0, "results": 1},
        )
    rows = (doc or {}).get("results") or []
    row = _match_result_row(rows, market_label, pick)
    return row.get("outcome") if row else None


def _judge_from_score(hg: Optional[int], ag: Optional[int],
                      market_label: str, pick: str) -> Optional[bool]:
    """Last-resort grader when ``prediction_results`` has no matching row.

    Mirrors ``prediction_outcomes._judge`` for the markets the autopilot
    actually places (1X2, Double Chance, DNB, BTTS, Over/Under N.5 at
    full-time and HT, Correct Score variants ignored).  Returns
    True / False / None (void).
    """
    if hg is None or ag is None:
        return None
    ml = (market_label or "").strip().lower()
    pk_raw = (pick or "").strip().lower()
    pk = pk_raw.replace(",", ".")
    total = hg + ag
    btts = hg > 0 and ag > 0
    winner = "home" if hg > ag else ("away" if ag > hg else "draw")

    # ── 1X2 / Match Result / Winner ───────────────────────────
    if any(k in ml for k in ("1x2", "match result", "match winner",
                             "full time result", "ft result", "winner")):
        if pk in ("1", "home"):
            return winner == "home"
        if pk in ("2", "away"):
            return winner == "away"
        if pk in ("x", "draw"):
            return winner == "draw"

    # ── Double Chance ─────────────────────────────────────────
    if "double chance" in ml or ml == "dc":
        norm = pk.replace(" ", "").replace("/", "")
        if norm in ("1x", "homedraw"):
            return winner in ("home", "draw")
        if norm in ("x2", "drawaway"):
            return winner in ("draw", "away")
        if norm in ("12", "homeaway"):
            return winner in ("home", "away")

    # ── Draw No Bet ───────────────────────────────────────────
    if "dnb" in ml or "draw no bet" in ml:
        if hg == ag:
            return None
        if pk in ("1", "home"):
            return hg > ag
        if pk in ("2", "away"):
            return ag > hg

    # ── Both Teams to Score ──────────────────────────────────
    if "btts" in ml or "both teams" in ml:
        if pk in ("yes", "y", "both"):
            return btts
        if pk in ("no", "n"):
            return not btts

    # ── Over / Under (FT or HT) ──────────────────────────────
    if "over" in ml or "under" in ml or "goals" in ml or "o/u" in ml:
        # Parse the line number from either the market label or the pick.
        import re
        line = None
        for src in (pk, ml):
            m = re.search(r"\d+(?:\.\d+)?", src or "")
            if m:
                try:
                    line = float(m.group())
                    break
                except ValueError:
                    continue
        if line is None:
            return None
        # HT variant uses only first-half goals; if we don't have HT
        # scores we skip (return None → void) to avoid a wrong verdict.
        if "ht" in ml or "half" in ml or "ht" in pk or "1st half" in ml:
            return None
        is_over = "over" in pk or pk.startswith("o")
        is_under = "under" in pk or pk.startswith("u")
        if is_over:
            if total > line:
                return True
            if total < line:
                return False
            return None  # push on a .0 line
        if is_under:
            if total < line:
                return True
            if total > line:
                return False
            return None

    return None


async def enrich_leg(db, leg: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``leg`` with tracker + live-score fields."""
    out = dict(leg)
    match_id = leg.get("match_id")
    fixture_id = leg.get("fixture_id")
    match = await _load_match(db, match_id, fixture_id)
    status = (match or {}).get("status") or ""
    status_up = str(status).upper()
    hg = (match or {}).get("goals_home")
    ag = (match or {}).get("goals_away")
    minute = (match or {}).get("minute")
    out["score_home"] = hg
    out["score_away"] = ag
    out["status"] = status_up or None
    out["minute"] = minute
    if match and match.get("fixture_id") and "fixture_id" not in out:
        out["fixture_id"] = match.get("fixture_id")

    # Tracker: prefer the authoritative prediction_results outcome.
    outcome = await _load_outcome(
        db, match_id, fixture_id,
        leg.get("market_label") or "",
        leg.get("pick") or "",
    )
    # Fallback: when prediction_results has no matching row (common for
    # autopilot markets that aren't on the dashboard's "accuracy" rail
    # like Over/Under 1.5 or exotic DC combos), grade the leg directly
    # from the final score.  Only used when the match is finished.
    if outcome is None and status_up in FINISHED_STATUSES:
        outcome = _judge_from_score(
            hg, ag,
            leg.get("market_label") or "",
            leg.get("pick") or "",
        )
    if outcome is True:
        tracker = "hit"
    elif outcome is False:
        tracker = "miss"
    elif status_up in FINISHED_STATUSES:
        # Finished with no graded row → void (not modelled / refunded).
        tracker = "void"
    elif status_up in LIVE_STATUSES:
        tracker = "live"
    else:
        tracker = "pending"
    out["tracker"] = tracker
    return out


async def enrich_slip(db, slip: Dict[str, Any]) -> Dict[str, Any]:
    """Enrich every leg in ``slip`` and compute ``slip_tracker``."""
    legs = slip.get("legs") or []
    if not legs:
        return slip
    enriched: List[Dict[str, Any]] = []
    for leg in legs:
        try:
            enriched.append(await enrich_leg(db, leg))
        except Exception:
            # Never block the response on a single bad row — fall back
            # to the raw leg + pending tracker so the UI still renders.
            fallback = dict(leg)
            fallback.setdefault("tracker", "pending")
            enriched.append(fallback)
    slip["legs"] = enriched
    slip["slip_tracker"] = _slip_tracker([l.get("tracker") or "pending"
                                          for l in enriched])
    return slip


async def enrich_slips(db, slips: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for s in slips:
        try:
            out.append(await enrich_slip(db, s))
        except Exception:
            out.append(s)
    return out
