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
import logging

from double_chance import classify_double_chance, grade_double_chance

logger = logging.getLogger(__name__)

LIVE_STATUSES = {"1H", "2H", "HT", "ET", "LIVE", "P", "BT"}
FINISHED_STATUSES = {"FT", "AET", "PEN", "FINISHED"}
# Statuses from which the first-half score is known (half-time reached
# or match completed).  Used to settle HT markets early so a leg
# doesn't sit pending through the whole second half.
HT_SETTLED_STATUSES = {"HT", "2H", "ET", "P", "BT", "FT", "AET", "PEN", "FINISHED"}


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
        if (r.get("market_label") or r.get("market_type") or "").strip().lower() == ml and \
           (r.get("prediction") or r.get("pick") or "").strip().lower() == pk:
            return r
    # loose contains fallback
    for r in rows:
        rml = (r.get("market_label") or r.get("market_type") or "").strip().lower()
        rpk = (r.get("prediction") or r.get("pick") or "").strip().lower()
        if rml.startswith("ht ") != ml.startswith("ht "):
            continue  # never grade a full-time leg from a half-time row (or vice versa)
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
    numeric_mid = _numeric_id(match_id)
    if numeric_mid is not None and numeric_mid != _numeric_id(fixture_id):
        return await db.matches.find_one({"fixture_id": numeric_mid}, {"_id": 0})
    return None


def _team_name(team: Any) -> Optional[str]:
    return team.get("name") if isinstance(team, dict) else team


def _numeric_id(value: Any) -> Optional[int]:
    """Betway selections carry match_id = str(fixture_id); return it as an int."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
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
    numeric_mid = _numeric_id(match_id)
    if not doc and numeric_mid is not None and numeric_mid != fid_int:
        doc = await db.prediction_results.find_one(
            {"fixture_id": numeric_mid}, {"_id": 0, "results": 1},
        )
    rows = (doc or {}).get("results") or []
    row = _match_result_row(rows, market_label, pick)
    return row.get("outcome") if row else None


def _judge_from_score(hg: Optional[int], ag: Optional[int],
                      market_label: str, pick: str,
                      ht_hg: Optional[int] = None,
                      ht_ag: Optional[int] = None,
                      home_team: Optional[str] = None,
                      away_team: Optional[str] = None) -> Optional[bool]:
    """Last-resort grader when ``prediction_results`` has no matching row.

    Mirrors ``prediction_outcomes._judge`` for the markets the autopilot
    actually places (1X2, Double Chance, DNB, BTTS, Over/Under N.5 at
    full-time and HT, Correct Score variants ignored).  Returns
    True / False / None (void).

    HT markets grade from ``ht_hg`` / ``ht_ag`` as soon as those are
    known (match reached half-time or beyond).  Double Chance never
    returns None — the three valid picks (1X, X2, 12) always resolve
    once the final result is in; Draw No Bet is the only market that voids on a draw.
    """
    ml = (market_label or "").strip().lower()
    pk_raw = (pick or "").strip().lower()
    pk = pk_raw.replace(",", ".")
    is_ht_market = ("ht" in ml or "half" in ml or "1st half" in ml
                    or "halftime" in ml or "1h" in ml.split())
    # For HT markets use the HT score when available; otherwise bail
    # (match hasn't reached HT yet).
    if is_ht_market:
        if ht_hg is None or ht_ag is None:
            return None
        shg, sag = ht_hg, ht_ag
    else:
        if hg is None or ag is None:
            return None
        shg, sag = hg, ag
    total = shg + sag
    btts = shg > 0 and sag > 0
    winner = "home" if shg > sag else ("away" if sag > shg else "draw")

    # ── 1X2 / Match Result / Winner ───────────────────────────
    if any(k in ml for k in ("1x2", "match result", "match winner",
                             "full time result", "ft result", "winner",
                             "ht result", "halftime result")):
        if pk in ("1", "home"):
            return winner == "home"
        if pk in ("2", "away"):
            return winner == "away"
        if pk in ("x", "draw"):
            return winner == "draw"

    # ── Double Chance ─────────────────────────────────────────
    # Always resolves to hit/miss — never a void.  Covers typing
    # variations like "1 X", "home/draw", "DC 1X", "home or draw", etc.
    if ("double chance" in ml or ml == "dc" or ml.startswith("dc ")
        or " dc " in f" {ml} "):
        code = classify_double_chance(pick, home_team, away_team)
        if code is None:
            logger.warning(f"[parlay-tracker] unreadable Double Chance pick {pick!r}")
            return None
        return grade_double_chance(code, shg, sag)

    # ── Draw No Bet ───────────────────────────────────────────
    if "dnb" in ml or "draw no bet" in ml:
        if shg == sag:
            return None
        if pk in ("1", "home"):
            return shg > sag
        if pk in ("2", "away"):
            return sag > shg

    # ── Both Teams to Score (incl. HT BTTS) ──────────────────
    if "btts" in ml or "both teams" in ml:
        if pk in ("yes", "y", "both"):
            return btts
        if pk in ("no", "n"):
            return not btts

    # ── Over / Under (FT or HT) ──────────────────────────────
    if "over" in ml or "under" in ml or "goals" in ml or "o/u" in ml:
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
    ht_hg = (match or {}).get("ht_home")
    ht_ag = (match or {}).get("ht_away")
    minute = (match or {}).get("minute")
    out["score_home"] = hg
    out["score_away"] = ag
    out["ht_score_home"] = ht_hg
    out["ht_score_away"] = ht_ag
    out["status"] = status_up or None
    out["minute"] = minute
    if match and match.get("fixture_id") and "fixture_id" not in out:
        out["fixture_id"] = match.get("fixture_id")

    market_label = leg.get("market_label") or ""
    pick = leg.get("pick") or ""
    ml_lower = market_label.lower()
    is_ht_market = ("ht" in ml_lower or "half" in ml_lower
                    or "1st half" in ml_lower or "halftime" in ml_lower)

    # Tracker: prefer the authoritative prediction_results outcome.
    # Ticket #288530 - parlay legs often carry only match_id. Fall back to the
    # fixture_id on the matched doc so the indexed fixture_id lookup is used
    # instead of a match_id scan over prediction_results.
    outcome_fid = fixture_id if fixture_id is not None else (match or {}).get("fixture_id")
    outcome = await _load_outcome(db, match_id, outcome_fid, market_label, pick)

    # Fallback: grade directly from the final (or half-time) score.
    # HT markets settle as soon as HT is reached (status == HT, 2H, ET,
    # FT, …) so the leg doesn't sit pending through the whole 2nd half.
    settled_by_ht = is_ht_market and status_up in HT_SETTLED_STATUSES
    settled_by_ft = status_up in FINISHED_STATUSES
    if outcome is None and (settled_by_ht or settled_by_ft):
        outcome = _judge_from_score(
            hg, ag, market_label, pick, ht_hg=ht_hg, ht_ag=ht_ag,
            home_team=leg.get("home_team") or _team_name((match or {}).get("home_team")),
            away_team=leg.get("away_team") or _team_name((match or {}).get("away_team")),
        )

    if outcome is True:
        tracker = "hit"
    elif outcome is False:
        tracker = "miss"
    elif settled_by_ft or (settled_by_ht and is_ht_market):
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
