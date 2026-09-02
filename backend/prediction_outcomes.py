"""
prediction_outcomes.py — Iter 108

Walk a fixture's settled markets and tag every prediction chip with one
of: `hit` | `miss` | `void` | `pending` | `live`.

Surfaced on the match details page so users immediately see whether our
pre-match picks are tracking — replaces the missing "live hit tracker"
the user reported.

Determined entirely from the final scoreline (home_g, away_g) + status,
no third-party settlement required.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


def _pick_id(p: Dict[str, Any]) -> str:
    """A stable per-pick key used by the frontend to render the
    coloured tracker badge."""
    market = (p.get("market_type") or p.get("market") or "").lower()
    pick = (p.get("prediction") or p.get("pick") or "").lower()
    return f"{market}::{pick}"


def _judge(market: str, pick: str, hg: int, ag: int) -> Optional[bool]:
    """Returns True / False / None — None means we don't model this
    market and the chip is left as `pending`."""
    market = (market or "").lower()
    pick = (pick or "").upper().strip()
    if hg is None or ag is None:
        return None
    total = hg + ag
    btts = hg > 0 and ag > 0

    # 1X2 / Match Winner
    if market in ("1x2", "match_winner", "winner", "match_result"):
        winner = "1" if hg > ag else ("2" if ag > hg else "X")
        if pick in ("1", "2", "X"):
            return pick == winner
        if pick in ("HOME", "AWAY", "DRAW"):
            return (
                (pick == "HOME" and winner == "1")
                or (pick == "AWAY" and winner == "2")
                or (pick == "DRAW" and winner == "X")
            )
        return None

    # Draw No Bet
    if market in ("dnb", "draw_no_bet"):
        if hg == ag:
            return None  # void
        if pick in ("1", "HOME"):
            return hg > ag
        if pick in ("2", "AWAY"):
            return ag > hg
        return None

    # BTTS
    if market in ("btts", "both_teams_to_score"):
        yes_pick = pick in ("YES", "BTTS_YES", "Y")
        no_pick = pick in ("NO", "BTTS_NO", "N")
        if yes_pick:
            return btts
        if no_pick:
            return not btts
        return None

    # Over / Under  (e.g. "OVER_2.5", "UNDER_2.5", "O25", "U25")
    if "over" in market or "under" in market or market in ("ou", "totals", "over_under"):
        cleaned = pick.replace(",", ".").replace("_", " ")
        line = None
        if "OVER" in cleaned:
            try:
                line = float("".join(c for c in cleaned if c.isdigit() or c == "."))
            except (ValueError, TypeError):
                line = None
            if line is not None:
                return total > line
        if "UNDER" in cleaned:
            try:
                line = float("".join(c for c in cleaned if c.isdigit() or c == "."))
            except (ValueError, TypeError):
                line = None
            if line is not None:
                return total < line
        return None

    # Halftime markets — only judge if half-time goals are surfaced;
    # otherwise pending.
    if "halftime" in market or market.startswith("ht_"):
        return None

    # Correct Score
    if market in ("correct_score", "cs", "score"):
        cs = pick.replace(" ", "").replace(":", "-")
        try:
            ph, pa = cs.split("-")
            return int(ph) == hg and int(pa) == ag
        except Exception:
            return None

    return None  # market not modelled — leaves frontend pending


def annotate_outcomes(
    pred: Dict[str, Any], match: Dict[str, Any]
) -> Dict[str, Any]:
    """Mutate + return `pred` with `tracker` info on each market chip."""
    status = (match.get("status") or "").upper()
    is_finished = status in ("FT", "AET", "PEN", "FINISHED")
    is_live = status in ("1H", "2H", "ET", "HT", "LIVE", "P")

    score = match.get("score") or {}
    hg = score.get("home")
    ag = score.get("away")
    if hg is None or ag is None:
        # Iter 78 — Match docs sourced from API-Sports store goals under
        # `goals_home` / `goals_away` (note the `goals_` prefix).  The
        # old fallback used `home_goals` / `away_goals` which never exist
        # on those docs, so every finished match ended up with `hg=None`
        # and every chip stayed pending.  Try both spellings.
        hg = match.get("goals_home")
        ag = match.get("goals_away")
        if hg is None or ag is None:
            hg = match.get("home_goals")
            ag = match.get("away_goals")

    chips = pred.get("top_predictions") or pred.get("markets") or pred.get("predictions") or []
    summary = {"hit": 0, "miss": 0, "void": 0, "pending": 0, "live": 0, "total": 0}
    annotated: List[Dict[str, Any]] = []
    for p in chips:
        chip = dict(p)
        market = chip.get("market_type") or chip.get("market") or ""
        pick = chip.get("prediction") or chip.get("pick") or ""
        if is_finished and hg is not None and ag is not None:
            # Iter 78 — Use the same grader as accuracy_tracker so the
            # tracker chips on the dossier agree with the Accuracy page.
            # The legacy `_judge` here matched none of the real market
            # names ("Draw No Bet (DNB)", "1X2 Match Result", "HT BTTS",
            # etc.) so finished-match chips were nearly all voided.
            try:
                from accuracy_tracker import _evaluate_prediction
                ht_h = match.get("ht_home")
                ht_a = match.get("ht_away")
                if ht_h is None:
                    ht_h = (match.get("score") or {}).get("ht_home")
                if ht_a is None:
                    ht_a = (match.get("score") or {}).get("ht_away")
                judged = _evaluate_prediction(
                    {"market_type": market, "prediction": pick},
                    int(hg), int(ag),
                    int(ht_h) if isinstance(ht_h, (int, float)) else None,
                    int(ht_a) if isinstance(ht_a, (int, float)) else None,
                )
            except Exception:
                judged = _judge(market, pick, hg, ag)
            if judged is True:
                tracker = "hit"
                summary["hit"] += 1
            elif judged is False:
                tracker = "miss"
                summary["miss"] += 1
            else:
                tracker = "void"
                summary["void"] += 1
        elif is_live:
            tracker = "live"
            summary["live"] += 1
        else:
            tracker = "pending"
            summary["pending"] += 1
        chip["tracker"] = tracker
        chip["pick_id"] = _pick_id(chip)
        annotated.append(chip)
        summary["total"] += 1

    # Reflect the annotated chips back into both shapes the frontend
    # might be reading.
    if "top_predictions" in pred:
        pred["top_predictions"] = annotated
    if "markets" in pred and pred is not None:
        pred["markets"] = annotated

    pred["tracker_summary"] = summary
    pred["tracker_status"] = (
        "finished" if is_finished
        else "live" if is_live
        else "pending"
    )
    return pred
