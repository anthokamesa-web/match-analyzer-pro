"""
Strategy & Betway-bet settler — backfills `settlement.verdict`/`payout`
into both `betway_bets` and `progressive_strategy_runs` so the
`/api/strategy/review` ROI calc actually has numbers to work with.

Reads from `prediction_results.results[]` (the existing settled
prediction store) and joins on (fixture_id, market_type, prediction).

Verdict semantics:
  * "won"     — every selection's outcome is True
  * "lost"    — at least one selection's outcome is False
  * "pending" — at least one selection has no result row yet
  * "void"    — every selection has outcome==None (push / refund)
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalise(s: str) -> str:
    if not s:
        return ""
    n = unicodedata.normalize("NFKD", s)
    n = "".join(c for c in n if not unicodedata.combining(c))
    n = n.lower().strip()
    n = re.sub(r"[^a-z0-9]+", " ", n).strip()
    return n


# Market-name aliases between Betway labels (the parlay selections store)
# and the internal `prediction_results.results.market_type` namespace.
_MARKET_ALIASES: Dict[str, List[str]] = {
    "double chance": ["double chance"],
    "match winner": ["1x2 match result", "match winner", "1x2"],
    "1x2 match result": ["1x2 match result", "match winner", "1x2"],
    "btts": ["both teams to score (btts)", "both teams to score"],
    "both teams to score": ["both teams to score (btts)", "both teams to score"],
    "dnb": ["draw no bet (dnb)", "draw no bet"],
    "draw no bet": ["draw no bet (dnb)", "draw no bet"],
    "ht o u 0 5": ["ht o/u 0.5", "halftime over under 0.5", "halftime o/u 0.5"],
    "ht o u 1 5": ["ht o/u 1.5"],
    "ht btts": ["ht btts", "halftime both teams to score"],
    "correct score": ["correct score"],
    "over under 2 5": ["over/under 2.5", "total goals over/under 2.5"],
    "asian handicap": ["asian handicap"],
    "corners": ["corners"],
    "cards": ["cards"],
}


def _candidate_markets(label: str) -> List[str]:
    """Return normalised market labels that may match a single Betway
    `market_label`.  The matcher is fuzzy because users can store many
    variants ("BTTS" vs "Both Teams to Score (BTTS)")."""
    n = _normalise(label)
    if n in _MARKET_ALIASES:
        return [_normalise(x) for x in _MARKET_ALIASES[n]]
    # bucket by keyword
    if "double chance" in n: return [_normalise(x) for x in _MARKET_ALIASES["double chance"]]
    if "match winner" in n or "1x2" in n: return [_normalise(x) for x in _MARKET_ALIASES["match winner"]]
    if "btts" in n or "both teams" in n: return [_normalise(x) for x in _MARKET_ALIASES["btts"]]
    if "dnb" in n or "draw no bet" in n: return [_normalise(x) for x in _MARKET_ALIASES["dnb"]]
    if "ht" in n and "0 5" in n: return [_normalise(x) for x in _MARKET_ALIASES["ht o u 0 5"]]
    if "ht" in n and "btts" in n: return [_normalise(x) for x in _MARKET_ALIASES["ht btts"]]
    if "correct score" in n: return [_normalise(x) for x in _MARKET_ALIASES["correct score"]]
    if "over" in n or "under" in n: return [_normalise(x) for x in _MARKET_ALIASES["over under 2 5"]]
    if "handicap" in n: return [_normalise(x) for x in _MARKET_ALIASES["asian handicap"]]
    if "corner" in n: return [_normalise(x) for x in _MARKET_ALIASES["corners"]]
    if "card" in n or "booking" in n: return [_normalise(x) for x in _MARKET_ALIASES["cards"]]
    return [n] if n else []


# Map Betway short picks ("1X", "X2", "2") to the same canonical strings
# used by `prediction_results.results.prediction`.
_PICK_ALIASES: Dict[str, List[str]] = {
    "1x": ["home win or draw", "1x"],
    "x2": ["away win or draw", "x2"],
    "12": ["home win or away win", "12"],
    "1": ["home win", "home", "1"],
    "x": ["draw", "x"],
    "2": ["away win", "away", "2"],
    "yes": ["yes"],
    "no": ["no"],
}


def _candidate_picks(pick: str) -> List[str]:
    n = _normalise(pick)
    if n in _PICK_ALIASES:
        return [_normalise(x) for x in _PICK_ALIASES[n]]
    return [n] if n else []


def _match_result_row(
    results: List[Dict[str, Any]],
    market_label: str,
    pick: str,
) -> Optional[Dict[str, Any]]:
    """Locate the prediction_results row that corresponds to a Betway
    selection.  Returns None if no row exists yet (pending) or no row
    matches the pick (ambiguous)."""
    candidates_market = _candidate_markets(market_label)
    candidates_pick = _candidate_picks(pick)
    for row in results or []:
        mt = _normalise(row.get("market_type") or "")
        if not any(c == mt or c in mt or mt in c for c in candidates_market):
            continue
        pr = _normalise(row.get("prediction") or "")
        if not candidates_pick:
            return row
        if any(c == pr or c in pr or pr in c for c in candidates_pick):
            return row
    return None


def _verdict_for_parlay(selection_outcomes: List[Optional[bool]]) -> str:
    """All-or-nothing parlay verdict.

    * Empty list → pending.
    * Any None  → still pending (a leg hasn't graded yet).
    * Any False → lost.
    * All True  → won.
    """
    if not selection_outcomes:
        return "pending"
    if any(o is None for o in selection_outcomes):
        return "pending"
    if any(o is False for o in selection_outcomes):
        return "lost"
    if all(o is True for o in selection_outcomes):
        return "won"
    return "pending"


async def _grade_single_bet(
    db, bet_doc: Dict[str, Any]
) -> Optional[Tuple[str, float, List[Dict[str, Any]]]]:
    """Inspect every selection in the parlay, look up its outcome from
    `prediction_results`, and return (verdict, payout, leg_verdicts).
    Returns None when no progress can be made yet."""
    selections = bet_doc.get("selections") or []
    skipped_pks = {(s.get("home_team"), s.get("away_team")) for s in
                   (bet_doc.get("skipped_selections") or [])}
    leg_results: List[Dict[str, Any]] = []
    outcomes: List[Optional[bool]] = []
    combined_odds = 1.0
    has_any_odds = False

    for sel in selections:
        # If this leg was skipped by the bot, exclude it from settlement.
        if (sel.get("home_team"), sel.get("away_team")) in skipped_pks:
            continue
        fid = sel.get("fixture_id") or sel.get("match_id")
        try:
            fid_int = int(fid) if fid else None
        except (TypeError, ValueError):
            fid_int = None
        result_doc = None
        if fid_int is not None:
            result_doc = await db.prediction_results.find_one(
                {"fixture_id": fid_int}, {"_id": 0, "results": 1}
            )
        if not result_doc:
            # Try match_id string fallback.
            result_doc = await db.prediction_results.find_one(
                {"match_id": sel.get("match_id")}, {"_id": 0, "results": 1}
            )
        rows = (result_doc or {}).get("results") or []
        row = _match_result_row(rows, sel.get("market_label") or "", sel.get("pick") or "")
        outcome = row.get("outcome") if row else None
        outcomes.append(outcome)
        leg_results.append({
            "home_team": sel.get("home_team"),
            "away_team": sel.get("away_team"),
            "market_label": sel.get("market_label"),
            "pick": sel.get("pick"),
            "outcome": outcome,
        })
        if sel.get("odds"):
            try:
                combined_odds *= float(sel["odds"])
                has_any_odds = True
            except (TypeError, ValueError):
                pass

    verdict = _verdict_for_parlay(outcomes)
    if verdict == "pending":
        return None  # nothing to write yet
    stake = float(bet_doc.get("stake") or 0.0)
    if verdict == "won":
        payout = (stake * combined_odds) if has_any_odds else stake * 2.0  # conservative fallback
    else:  # lost
        payout = 0.0
    return verdict, round(payout, 2), leg_results


async def settle_betway_and_strategy(
    db, lookback_days: int = 7, max_per_run: int = 100
) -> Dict[str, Any]:
    """Walk recent placed parlays and try to settle each one."""
    cutoff = datetime.now(timezone.utc).timestamp() - lookback_days * 86400
    cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()

    cur = db.betway_bets.find(
        {
            "status": "placed",
            "$or": [
                {"settlement.verdict": {"$exists": False}},
                {"settlement.verdict": "pending"},
            ],
            "created_at": {"$gte": cutoff_iso},
        },
        {"_id": 0},
    ).sort("created_at", 1).limit(max_per_run)

    bets: List[Dict[str, Any]] = [d async for d in cur]
    out = {"scanned": len(bets), "settled": 0, "still_pending": 0,
           "by_verdict": {"won": 0, "lost": 0}}

    for bet in bets:
        try:
            graded = await _grade_single_bet(db, bet)
        except Exception as e:
            logger.exception(f"grade failed for bet {bet.get('id')}: {e}")
            continue
        if not graded:
            out["still_pending"] += 1
            continue
        verdict, payout, leg_results = graded
        settle_doc = {
            "verdict": verdict,
            "payout": payout,
            "leg_results": leg_results,
            "settled_at": _iso_now(),
        }
        await db.betway_bets.update_one(
            {"id": bet["id"]},
            {"$set": {"settlement": settle_doc, "updated_at": _iso_now()}},
        )
        # Mirror onto the strategy run if this bet was source=strategy.
        run_id = bet.get("strategy_run_id")
        if run_id:
            await db.progressive_strategy_runs.update_one(
                {"id": run_id},
                {"$set": {
                    "verdict": verdict,
                    "payout": payout,
                    "settled_at": _iso_now(),
                }},
            )
        out["settled"] += 1
        out["by_verdict"][verdict] = out["by_verdict"].get(verdict, 0) + 1

    return out
