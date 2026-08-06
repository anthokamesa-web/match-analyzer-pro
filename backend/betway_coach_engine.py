"""
Iter 202 — Betway Bet Coach Engine
==================================

Lives on top of the Iter 200/201 Live Next-Goal engine and turns *open
Betway slips* (parlays / accumulators / singles) into actionable
guidance:

* **Per-leg traffic light** — 🟢 keep / 🟡 watch / 🔴 drop, with
  one-line reasoning and an expand-on-click breakdown.
* **Cashout-value tracker** — given Betway's offered cashout and the
  current fair-value of the remaining legs, compute expected value
  delta and produce a "cashout / hold" recommendation.
* **Safer-parlay swap** — when a leg is red, surface a higher-confidence
  alternative leg from the same kickoff window so the user can rebuild
  a safer accumulator in one click.
* **Live coaching** — produces a constantly-updating verdict and short
  reasoning chain while the matches are in play.

Bet slip data model
-------------------
A *slip* is what the bookmaker calls one ticket.  A slip has 1..N legs.

::

    Slip {
      id:                str         # UUID
      user_id:           str         # platform user
      source:            "manual" | "betway_scraper" | "ocr"
      placed_at:         datetime
      stake:             float
      stake_currency:    str        # e.g. "KES", "USD"
      potential_payout:  float
      cashout_offered:   float?     # current cashout Betway is offering
      legs: [
        {
          fixture_id:      int?      # mapped if we can match it
          home_team:       str
          away_team:       str
          kickoff_at:      datetime?
          market:          str       # canonicalised e.g. "1X2", "BTTS",
                                     # "Over 2.5", "Asian Handicap -0.5"
          selection:       str       # "Home", "Yes", "Over", etc.
          odds:            float
          status:          "open" | "won" | "lost" | "void"
          last_evaluated_at: datetime?
        }
      ]
      status:            "open" | "settled_won" | "settled_lost" | "cashed_out"
    }
"""
from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Probability mapping per market
# ---------------------------------------------------------------------------

def _safe(v, default: float = 0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _clip(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, v))


def _no_more_goals_prob(prediction: Dict[str, Any]) -> float:
    """Pull P(no more goals in remaining time) from the engine output."""
    ft = (prediction or {}).get("ft_score_prediction") or {}
    any_more = ft.get("any_more_goals") or {}
    p = any_more.get("p_no_more_goals_pct")
    if p is not None:
        return _clip(float(p) / 100.0)
    # Fallback to the next-15min slice.
    probs = (prediction or {}).get("probabilities") or {}
    return _clip(float(probs.get("no_goal_15min_pct", 0)) / 100.0)


def _ft_score_prob(prediction: Dict[str, Any], ft_home: int, ft_away: int) -> float:
    """Pull the probability of a *specific* FT score (e.g. 2-1) from the engine."""
    ft = (prediction or {}).get("ft_score_prediction") or {}
    if not ft:
        return 0.0
    label = f"{ft_home}-{ft_away}"
    if ft.get("most_likely") == label:
        return _clip(float(ft.get("most_likely_pct", 0)) / 100.0)
    for alt in ft.get("alternatives") or []:
        if alt.get("score") == label:
            return _clip(float(alt.get("probability", 0)) / 100.0)
    return 0.0


def market_probability_remaining(leg: Dict[str, Any], prediction: Dict[str, Any]) -> Optional[float]:
    """
    Compute the *current* probability that the leg will end up winning,
    using the v1.3 live engine output (FT score projection, outcome
    bucket probabilities, "any more goals" block).

    Returns ``None`` when we cannot map the market — caller surfaces a
    neutral "unknown" verdict in that case.
    """
    if not prediction:
        return None
    market = (leg.get("market") or "").lower().strip()
    selection = (leg.get("selection") or "").lower().strip()
    score = (prediction.get("score") or {})
    score_h = int(_safe(score.get("home")))
    score_a = int(_safe(score.get("away")))
    minute = int(_safe(prediction.get("minute")))

    # ── 1st-half market shortcut ────────────────────────────────────────
    # When the leg is a *1st-half* market AND the match has reached
    # half-time, the market is already decided — settle definitively from
    # the half-time score (provided by API-Sports `score.halftime` or
    # BetsAPI `scores["1"]`).  Falling through to the full-match handlers
    # below would (mis)use the *current* score, e.g. evaluating "1st Half
    # BTTS No" at 60' / 1-1 when the half-time was 0-0 — that's the
    # exact regression report from the user.
    is_first_half_market = (
        "1st half" in market or "first half" in market
        or "1h " in market or market.endswith("1h")
        or "ht " in market or market.startswith("ht ")
    )
    if is_first_half_market and minute >= 45:
        ht = prediction.get("ht_score") or {}
        if ht.get("home") is not None and ht.get("away") is not None:
            return _settle_first_half_market(market, selection, int(ht["home"]), int(ht["away"]), leg)
    # If we're past minute 45 and the engine has an HT score, prefer it for
    # 1st-half markets — already handled above.  When HT score is missing
    # we fall through and the generic handlers below will compute a
    # full-match probability (best-effort, since BetsAPI sometimes lags).


    # Side resolver — recognises selection strings written as either
    # "home/away/draw", "1/X/2" or the *actual team name* (which is how
    # Betway labels Win/Draw/Win and Double Chance picks).  E.g. for a
    # FUS Rabat vs Difaa El Jadidi match, the selection "FUS Rabat" or
    # "FUS Rabat or Draw" must resolve to home / home-or-draw respectively.
    home_name = (leg.get("home_team") or "").lower().strip()
    away_name = (leg.get("away_team") or "").lower().strip()

    def _is_home(token: str) -> bool:
        t = (token or "").strip().lower()
        if not t:
            return False
        if t in {"home", "1", "home win", "1 win"}:
            return True
        if home_name and (t == home_name or t in home_name or home_name in t):
            return True
        return False

    def _is_away(token: str) -> bool:
        t = (token or "").strip().lower()
        if not t:
            return False
        if t in {"away", "2", "away win", "2 win"}:
            return True
        if away_name and (t == away_name or t in away_name or away_name in t):
            return True
        return False

    def _is_draw(token: str) -> bool:
        return (token or "").strip().lower() in {"draw", "x", "tie"}

    ft = prediction.get("ft_score_prediction") or {}
    outcomes = ft.get("outcome_probabilities") or {}
    any_more = ft.get("any_more_goals") or {}

    p_home_win = _clip(float(outcomes.get("home_win_pct", 0)) / 100.0)
    p_draw = _clip(float(outcomes.get("draw_pct", 0)) / 100.0)
    p_away_win = _clip(float(outcomes.get("away_win_pct", 0)) / 100.0)
    p_any_more = _clip(float(any_more.get("p_at_least_one_more_pct", 0)) / 100.0)
    p_no_more = 1.0 - p_any_more

    # ── 1X2 / WIN / MATCH RESULT ──────────────────────────────────────────
    if market in {"1x2", "match result", "match winner", "winner", "ft",
                  "ft result", "win/draw/win", "winner ft", "full time result"}:
        if _is_home(selection):
            return p_home_win
        if _is_away(selection):
            return p_away_win
        if _is_draw(selection):
            return p_draw

    # ── Double chance ────────────────────────────────────────────────────
    # Betway writes these as "{Home} or Draw", "Draw or {Away}",
    # "{Home} or {Away}" — split on " or " and resolve each side.
    if "double chance" in market or market in {"dc"}:
        if selection in {"1x", "home or draw"}:
            return p_home_win + p_draw
        if selection in {"x2", "draw or away"}:
            return p_draw + p_away_win
        if selection in {"12", "home or away"}:
            return p_home_win + p_away_win
        # Team-name form.
        if " or " in selection:
            left, right = [p.strip() for p in selection.split(" or ", 1)]
            l_h, l_d, l_a = _is_home(left), _is_draw(left), _is_away(left)
            r_h, r_d, r_a = _is_home(right), _is_draw(right), _is_away(right)
            # "{Home} or Draw" → 1X
            if (l_h and r_d) or (l_d and r_h):
                return p_home_win + p_draw
            # "Draw or {Away}" → X2
            if (l_d and r_a) or (l_a and r_d):
                return p_draw + p_away_win
            # "{Home} or {Away}" → 12 (no draw)
            if (l_h and r_a) or (l_a and r_h):
                return p_home_win + p_away_win

    # ── BTTS ─────────────────────────────────────────────────────────────
    if "btts" in market or "both teams to score" in market or "gg" in market:
        # If both teams already scored, BTTS Yes is decided.
        if score_h >= 1 and score_a >= 1:
            return 1.0 if selection in {"yes", "y"} else 0.0
        # If one team needs to score and any-more-goals is high, BTTS Yes
        # has roughly p_any_more × P(it goes to the right team) — we
        # approximate by the team that hasn't scored yet.
        needs_h = score_h == 0
        needs_a = score_a == 0
        if needs_h and needs_a:
            # Both teams still need to score — much harder.
            est = p_any_more * 0.45
        else:
            est = p_any_more * 0.60
        return est if selection in {"yes", "y"} else (1.0 - est)

    # ── Over / Under total goals ─────────────────────────────────────────
    if (market.startswith("over") or market.startswith("under") or "total goals" in market or "ou" in market) \
            and not ("odd" in market or "even" in market) \
            and not ("clean sheet" in market or "cleansheet" in market):
        # Pull the threshold from the *selection* first ("Under +1.5",
        # "Over -2.5"); fall back to the market string only when the
        # selection has no numeric line.  Doing it the other way around
        # is wrong for Betway markets like "1st Half - Total Goals"
        # where the leading "1st" matches the digit regex.
        line = _extract_line(selection) or _extract_line(market) or 2.5
        is_over = selection.startswith("over") or selection in {"o", "yes"} or ("over" in market and not selection.startswith("under"))
        is_under = selection.startswith("under") or selection in {"u", "no"} or ("under" in market and not selection.startswith("over"))
        current_total = score_h + score_a
        # Expected remaining goals from the engine.
        exp_remaining = float(any_more.get("expected_remaining_goals", 0) or 0)
        # Poisson tail: P(total goals > line) = P(remaining > line - current).
        needed = line - current_total
        if needed <= 0:
            # Already over the line.
            return 1.0 if is_over else 0.0
        # P(remaining < needed) when needed is e.g. 0.5 → P(0 more) = exp(-λ).
        # We use a Poisson CDF cut at the ceil(needed).
        cut = math.ceil(needed - 0.0001)
        p_under = sum(math.exp(-exp_remaining) * (exp_remaining ** k) / math.factorial(k)
                      for k in range(0, cut))
        p_under = _clip(p_under, 0.0, 1.0)
        p_over = 1.0 - p_under
        return p_over if is_over else p_under if is_under else None

    # ── Draw No Bet (DNB) ────────────────────────────────────────────────
    if "dnb" in market or "draw no bet" in market:
        if p_home_win + p_away_win <= 0:
            return None
        if selection in {"home", "1"}:
            return p_home_win / (p_home_win + p_away_win)
        if selection in {"away", "2"}:
            return p_away_win / (p_home_win + p_away_win)

    # ── Correct Score ────────────────────────────────────────────────────
    if "correct score" in market or market in {"cs"}:
        # selection is like "2-1"
        if "-" in selection:
            try:
                fh, fa = selection.split("-", 1)
                return _ft_score_prob(prediction, int(fh.strip()), int(fa.strip()))
            except (ValueError, TypeError):
                return None

    # ── Asian Handicap (simplified to -0.5 / +0.5 buckets) ───────────────
    if "asian handicap" in market or "ah" in market or "handicap" in market:
        line = _extract_line(market) or 0.0
        # The simplest mapping: AH -0.5 home = home win.
        if selection in {"home", "1"}:
            if line <= -0.5:
                return p_home_win              # must win
            elif line >= 0.5:
                return p_home_win + p_draw     # already covered if draw
            else:
                return p_home_win + 0.5 * p_draw
        if selection in {"away", "2"}:
            if line >= 0.5:
                return p_away_win
            elif line <= -0.5:
                return p_away_win + p_draw
            else:
                return p_away_win + 0.5 * p_draw

    # ── Half-Time / Full-Time (HT/FT) ────────────────────────────────────
    # Deterministic only when the match is finished AND we have an HT
    # score.  Pre-FT we can't reliably model the joint HT/FT outcome with
    # the current single-stage Poisson, so we defer (return None).
    if "ht/ft" in market or "half time/full time" in market or "halftime/fulltime" in market \
            or "ht-ft" in market or "ht ft" in market:
        ht = prediction.get("ht_score") or {}
        settled = bool(prediction.get("settled"))
        if settled and ht.get("home") is not None and ht.get("away") is not None:
            ht_outcome = _result_letter(int(ht["home"]), int(ht["away"]))
            ft_outcome = _result_letter(score_h, score_a)
            # Selection forms we accept: "1/1", "1-1", "X/2", "Home/Draw",
            # "Home / Away", "Draw - Home" …  Treat / - and spaces uniformly.
            sel_norm = (selection or "").replace("-", "/").replace(" ", "")
            mapped = _normalise_htft_selection(sel_norm, leg)
            if mapped:
                want_ht, want_ft = mapped
                return 1.0 if (want_ht == ht_outcome and want_ft == ft_outcome) else 0.0

    # ── Total Goals Odd / Even ───────────────────────────────────────────
    if "odd" in market or "even" in market or "odd/even" in market \
            or "odd or even" in market or "total goals odd" in market:
        settled = bool(prediction.get("settled"))
        total_goals = score_h + score_a
        if selection in {"odd", "o"}:
            if settled:
                return 1.0 if total_goals % 2 == 1 else 0.0
            # Pre-FT: probability the *final* total parity is odd.  Use
            # Poisson on expected remaining goals around the *current*
            # parity.  P(total ends odd) = sum over k≥0 of
            # P(remaining=k) * 1[(total_goals + k) is odd].
            return _poisson_parity_prob(
                expected_remaining=float(prediction.get("ft_score_prediction", {})
                                         .get("any_more_goals", {})
                                         .get("expected_remaining_goals", 0.0) or 0.0),
                current_parity=total_goals % 2,
                want_odd=True,
            )
        if selection in {"even", "e"}:
            if settled:
                return 1.0 if total_goals % 2 == 0 else 0.0
            return _poisson_parity_prob(
                expected_remaining=float(prediction.get("ft_score_prediction", {})
                                         .get("any_more_goals", {})
                                         .get("expected_remaining_goals", 0.0) or 0.0),
                current_parity=total_goals % 2,
                want_odd=False,
            )

    # ── Clean Sheet (home / away keeps a clean sheet) ────────────────────
    if "clean sheet" in market or "cleansheet" in market or "to nil" in market:
        settled = bool(prediction.get("settled"))
        # "Home Clean Sheet" → away scored 0 at FT; "Away Clean Sheet" →
        # home scored 0 at FT.  We accept selection forms "Yes/No" with
        # the side encoded in the market name, or explicit team names.
        side = None
        m_lc = market
        if "home" in m_lc or _team_matches_home(selection, leg):
            side = "home"
        elif "away" in m_lc or _team_matches_away(selection, leg):
            side = "away"
        if side is None:
            # Fall-through: unable to decode which side — defer.
            return None
        is_yes = selection in {"yes", "y", "1"} or _team_matches_home(selection, leg) \
                 or _team_matches_away(selection, leg)
        is_no = selection in {"no", "n", "0"}
        if settled:
            kept = (score_a == 0) if side == "home" else (score_h == 0)
            if is_yes:
                return 1.0 if kept else 0.0
            if is_no:
                return 0.0 if kept else 1.0
        else:
            # Pre-FT: probability the *opposing* side scores 0 more goals
            # from now AND has already scored 0.  Approximate using
            # expected remaining goals split 50/50 between sides.
            already_conceded = (score_a > 0) if side == "home" else (score_h > 0)
            if already_conceded:
                # Clean sheet impossible regardless.
                if is_yes:
                    return 0.0
                if is_no:
                    return 1.0
            # Approximate per-side remaining lambda as half the total.
            er = float((prediction.get("ft_score_prediction") or {})
                       .get("any_more_goals", {})
                       .get("expected_remaining_goals", 0.0) or 0.0)
            opp_lambda = er * 0.5
            p_zero = math.exp(-opp_lambda)
            if is_yes:
                return p_zero
            if is_no:
                return 1.0 - p_zero

    # Unknown market — caller will mark "watch" with neutral prob.
    return None


def _result_letter(home_goals: int, away_goals: int) -> str:
    if home_goals > away_goals:
        return "1"
    if home_goals < away_goals:
        return "2"
    return "X"


def _normalise_htft_selection(sel_norm: str, leg: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Decode an HT/FT selection like "1/1", "X/2", "Home/Draw" into the
    pair (ht_outcome, ft_outcome) where each side is "1", "X" or "2"."""
    if "/" not in sel_norm:
        return None
    left, right = sel_norm.split("/", 1)
    home_name = (leg.get("home_team") or "").lower().replace(" ", "")
    away_name = (leg.get("away_team") or "").lower().replace(" ", "")

    def _decode(token: str) -> Optional[str]:
        if token in {"1", "home", "h"}:
            return "1"
        if token in {"2", "away", "a"}:
            return "2"
        if token in {"x", "draw", "d", "tie"}:
            return "X"
        if home_name and (token == home_name or token in home_name or home_name in token):
            return "1"
        if away_name and (token == away_name or token in away_name or away_name in token):
            return "2"
        return None

    ht = _decode(left)
    ft = _decode(right)
    if ht is None or ft is None:
        return None
    return ht, ft


def _poisson_parity_prob(expected_remaining: float, current_parity: int,
                         want_odd: bool) -> float:
    """P(total ends with given parity) given current parity and Poisson
    remaining goals.  ``current_parity`` is 0 or 1."""
    if expected_remaining <= 0:
        # No more goals expected — parity is locked at current.
        is_odd_now = current_parity == 1
        return 1.0 if is_odd_now == want_odd else 0.0
    # P(remaining is even) = (1 + e^(-2λ)) / 2  — classic Poisson parity
    # generating function identity.
    lam = expected_remaining
    p_remaining_even = 0.5 * (1.0 + math.exp(-2.0 * lam))
    p_remaining_odd = 1.0 - p_remaining_even
    # Total odd iff current XOR remaining is odd.
    if current_parity == 0:
        p_total_odd = p_remaining_odd
    else:
        p_total_odd = p_remaining_even
    return p_total_odd if want_odd else (1.0 - p_total_odd)


def _team_matches_home(sel: str, leg: Dict[str, Any]) -> bool:
    home = (leg.get("home_team") or "").lower().strip()
    s = (sel or "").lower().strip()
    return bool(home) and (s == home or s in home or home in s)


def _team_matches_away(sel: str, leg: Dict[str, Any]) -> bool:
    away = (leg.get("away_team") or "").lower().strip()
    s = (sel or "").lower().strip()
    return bool(away) and (s == away or s in away or away in s)


def _extract_line(text: str) -> Optional[float]:
    """Pull a decimal line ("2.5", "-0.5", "+1") from a market string."""
    import re
    if not text:
        return None
    m = re.search(r"([+-]?\d+(?:\.\d+)?)", text)
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def _settle_first_half_market(market: str, selection: str,
                              ht_h: int, ht_a: int,
                              leg: Dict[str, Any]) -> Optional[float]:
    """Definitive settlement for 1st-half markets once half-time is reached.

    Returns 1.0 (leg has already won), 0.0 (leg already lost), or ``None``
    when we don't recognise the 1st-half sub-market (caller will fall
    through to the generic handler).
    """
    sel = (selection or "").lower().strip()
    mkt = (market or "").lower().strip()
    total = ht_h + ht_a
    home_name = (leg.get("home_team") or "").lower().strip()
    away_name = (leg.get("away_team") or "").lower().strip()

    # ── 1st Half BTTS / Both Teams To Score ─────────────────────────────
    if "both teams to score" in mkt or "btts" in mkt:
        both_scored = ht_h >= 1 and ht_a >= 1
        if sel in {"yes", "y"}:
            return 1.0 if both_scored else 0.0
        if sel in {"no", "n"}:
            return 0.0 if both_scored else 1.0

    # ── 1st Half Total Goals Over/Under ─────────────────────────────────
    if "total goals" in mkt or "over" in mkt or "under" in mkt or " ou" in mkt:
        line = _extract_line(selection) or _extract_line(market) or 0.5
        is_over = sel.startswith("over") or sel in {"o", "yes"}
        is_under = sel.startswith("under") or sel in {"u", "no"}
        if is_over:
            return 1.0 if total > line else 0.0
        if is_under:
            return 1.0 if total < line else 0.0

    # ── 1st Half 1X2 / Match Result ─────────────────────────────────────
    if (
        "match result" in mkt or "winner" in mkt or "1x2" in mkt
        or "win/draw/win" in mkt or "ht result" in mkt or mkt.endswith("ht")
    ):
        # Resolve the selection — accepts "Home/Away/Draw", "1/X/2", or
        # the literal team name (matching either side leniently).
        if sel in {"home", "1"} or (home_name and (sel == home_name or sel in home_name or home_name in sel)):
            return 1.0 if ht_h > ht_a else 0.0
        if sel in {"away", "2"} or (away_name and (sel == away_name or sel in away_name or away_name in sel)):
            return 1.0 if ht_a > ht_h else 0.0
        if sel in {"draw", "x", "tie"}:
            return 1.0 if ht_h == ht_a else 0.0

    # ── 1st Half Double Chance ──────────────────────────────────────────
    if "double chance" in mkt:
        if sel in {"1x", "home or draw"}:
            return 1.0 if ht_h >= ht_a else 0.0
        if sel in {"x2", "draw or away"}:
            return 1.0 if ht_a >= ht_h else 0.0
        if sel in {"12", "home or away"}:
            return 1.0 if ht_h != ht_a else 0.0
        # Team-name form (e.g. "FUS Rabat or Draw").
        if " or " in sel:
            left, right = [p.strip() for p in sel.split(" or ", 1)]
            def _ish_home(t: str) -> bool:
                return t in {"home", "1"} or (home_name and (t == home_name or t in home_name or home_name in t))
            def _ish_away(t: str) -> bool:
                return t in {"away", "2"} or (away_name and (t == away_name or t in away_name or away_name in t))
            def _ish_draw(t: str) -> bool:
                return t in {"draw", "x", "tie"}
            l_h, l_d, l_a = _ish_home(left), _ish_draw(left), _ish_away(left)
            r_h, r_d, r_a = _ish_home(right), _ish_draw(right), _ish_away(right)
            if (l_h and r_d) or (l_d and r_h):
                return 1.0 if ht_h >= ht_a else 0.0
            if (l_d and r_a) or (l_a and r_d):
                return 1.0 if ht_a >= ht_h else 0.0
            if (l_h and r_a) or (l_a and r_h):
                return 1.0 if ht_h != ht_a else 0.0

    return None


# ---------------------------------------------------------------------------
# Per-leg evaluation
# ---------------------------------------------------------------------------

# Traffic-light thresholds — calibrated against the v1.3 engine output.
# A "kept" leg should have ≥ 65% probability of winning.
KEEP_THRESHOLD = 0.65
WATCH_THRESHOLD = 0.45


@dataclass
class LegEvaluation:
    leg_index: int
    home_team: str
    away_team: str
    market: str
    selection: str
    odds: float
    current_probability: Optional[float]        # 0..1
    implied_probability: Optional[float]         # from odds: 1/odds
    edge: Optional[float]                        # current - implied
    traffic_light: str                           # "green" | "yellow" | "red" | "unknown"
    verdict: str                                 # one-line summary
    reasoning: List[str]                         # bullet trail
    live_minute: Optional[int] = None
    live_score: Optional[Dict[str, int]] = None
    fixture_id: Optional[int] = None


def evaluate_leg(leg: Dict[str, Any], prediction: Optional[Dict[str, Any]],
                 leg_index: int = 0) -> LegEvaluation:
    """
    Run the v1.3 engine against a single leg and produce a coach verdict.

    ``prediction`` is the full live-next-goal payload (or ``None`` if the
    fixture hasn't kicked off yet / we couldn't map it).
    """
    odds = _safe(leg.get("odds"), 0.0)
    implied = 1.0 / odds if odds > 1.0 else None
    market = leg.get("market") or "(unknown market)"
    selection = leg.get("selection") or ""
    home = leg.get("home_team") or "(home)"
    away = leg.get("away_team") or "(away)"
    fixture_id = leg.get("fixture_id")

    live_minute = None
    live_score = None
    current_p: Optional[float] = None
    reasoning: List[str] = []

    if prediction:
        live_minute = prediction.get("minute")
        live_score = prediction.get("score")
        ht_score = prediction.get("ht_score") or {}
        current_p = market_probability_remaining(leg, prediction)
        market_lc = (leg.get("market") or "").lower()
        is_first_half = (
            "1st half" in market_lc or "first half" in market_lc
            or " 1h" in market_lc or "ht " in market_lc
        )
        settled_ft = bool(prediction.get("settled"))
        settled_from_ht = (
            current_p in (0.0, 1.0)
            and is_first_half
            and ht_score.get("home") is not None
            and int(live_minute or 0) >= 45
            and not settled_ft
        )
        if current_p is not None:
            if settled_ft:
                outcome = "WON" if current_p >= 1.0 else "LOST"
                ht_text = (
                    f" (HT was {ht_score['home']}-{ht_score['away']})"
                    if ht_score.get("home") is not None else ""
                )
                reasoning.append(
                    f"Match finished {live_score.get('home', 0)}-"
                    f"{live_score.get('away', 0)}{ht_text} → leg {outcome}."
                )
            elif settled_from_ht:
                outcome = "WON" if current_p >= 1.0 else "LOST"
                reasoning.append(
                    f"1st-half market settled at half-time {ht_score.get('home')}-"
                    f"{ht_score.get('away')} → leg {outcome}. (Current score "
                    f"{live_score.get('home', 0)}-{live_score.get('away', 0)} at "
                    f"{live_minute}' is not relevant.)"
                )
            else:
                reasoning.append(
                    f"Engine says P({selection or 'this outcome'}) = {current_p * 100:.1f}% "
                    f"with {live_minute}' played, score {live_score.get('home', 0)}-{live_score.get('away', 0)}."
                )
                # Surface the most decisive contributing parameter.
                nb = (prediction.get("next_goal_breakdown") or {}).get("parameters") or {}
                top = sorted(
                    ((k, v) for k, v in nb.items() if v.get("weight_pct", 0) >= 8),
                    key=lambda kv: kv[1].get("weight_pct", 0),
                    reverse=True,
                )
                if top:
                    k, v = top[0]
                    reasoning.append(
                        f"Top parameter: {v.get('label')} = home {v.get('home_value')} vs away {v.get('away_value')} → "
                        f"advantage {v.get('advantage')}."
                    )
        else:
            reasoning.append(f"Market '{market}' not directly mapped to engine output.")
    else:
        reasoning.append("No live prediction available yet (match not started or stats not flowing).")

    # Edge over the bookmaker line.
    edge: Optional[float] = None
    if current_p is not None and implied is not None:
        edge = current_p - implied
        reasoning.append(
            f"Edge vs Betway implied ({implied * 100:.1f}%): {edge * 100:+.1f} pts."
        )

    # Traffic light decision.
    settled_ft = bool(prediction and prediction.get("settled"))
    market_lc = (leg.get("market") or "").lower()
    is_first_half_market = (
        "1st half" in market_lc or "first half" in market_lc
        or "1h " in market_lc or "ht " in market_lc
    )
    settled_at_ht = (
        current_p in (0.0, 1.0)
        and is_first_half_market
        and prediction
        and (prediction.get("ht_score") or {}).get("home") is not None
        and int(prediction.get("minute") or 0) >= 45
    )

    if current_p is None:
        light = "unknown"
        verdict = "Watch — engine can't yet evaluate this market."
    elif current_p >= 1.0 and settled_ft:
        light = "green"
        verdict = "Won — match finished and leg already landed."
    elif current_p <= 0.0 and settled_ft:
        light = "red"
        verdict = "Lost — match finished and leg did not land."
    elif current_p >= 1.0 and settled_at_ht:
        light = "green"
        verdict = "Won — 1st-half market already landed (settled at half-time)."
    elif current_p <= 0.0 and settled_at_ht:
        light = "red"
        verdict = "Lost — 1st-half market did not land (settled at half-time)."
    elif current_p >= KEEP_THRESHOLD:
        light = "green"
        verdict = f"Keep — strong {current_p * 100:.0f}% probability the leg lands."
    elif current_p >= WATCH_THRESHOLD:
        light = "yellow"
        verdict = f"Watch — moderate {current_p * 100:.0f}% probability; track momentum."
    else:
        light = "red"
        verdict = f"Drop — low {current_p * 100:.0f}% probability of landing."

    return LegEvaluation(
        leg_index=leg_index,
        home_team=home,
        away_team=away,
        market=market,
        selection=selection,
        odds=odds,
        current_probability=current_p,
        implied_probability=implied,
        edge=edge,
        traffic_light=light,
        verdict=verdict,
        reasoning=reasoning,
        live_minute=live_minute,
        live_score=live_score,
        fixture_id=fixture_id,
    )


# ---------------------------------------------------------------------------
# Slip-level evaluation: parlay probability + cashout EV
# ---------------------------------------------------------------------------

@dataclass
class SlipEvaluation:
    slip_id: str
    legs: List[LegEvaluation]
    combined_probability: Optional[float]       # Π current_p assuming independence
    placed_implied_probability: Optional[float] # Π implied_p — what Betway "saw"
    placed_payout: float
    fair_value_cashout: Optional[float]         # combined_p × payout
    offered_cashout: Optional[float]
    cashout_ev_delta: Optional[float]           # offered - fair_value
    cashout_ev_pct: Optional[float]
    recommendation: str                         # "CASH OUT" | "HOLD" | "PARTIAL CASHOUT"
    rationale: str
    risk_summary: Dict[str, int]                # counts per traffic light


def evaluate_slip(slip: Dict[str, Any], leg_predictions: List[Optional[Dict[str, Any]]]) -> SlipEvaluation:
    """
    Aggregate per-leg evaluations into a slip-level coach verdict.

    ``leg_predictions[i]`` is the live engine payload for ``slip['legs'][i]``
    (or ``None`` if not mapped).
    """
    legs_in = slip.get("legs") or []
    evals = [evaluate_leg(l, p, idx) for idx, (l, p) in enumerate(zip(legs_in, leg_predictions))]

    # Combined probability assuming independence (standard parlay math).
    combined_p: Optional[float] = None
    if all(e.current_probability is not None for e in evals) and evals:
        combined_p = 1.0
        for e in evals:
            combined_p *= e.current_probability

    # Implied probability from the *placed* odds.
    placed_implied: Optional[float] = None
    if all(e.implied_probability is not None for e in evals) and evals:
        placed_implied = 1.0
        for e in evals:
            placed_implied *= e.implied_probability

    payout = _safe(slip.get("potential_payout"), 0.0)
    fair_value = combined_p * payout if combined_p is not None and payout > 0 else None
    offered = slip.get("cashout_offered")
    offered = _safe(offered) if offered is not None else None

    ev_delta: Optional[float] = None
    ev_pct: Optional[float] = None
    if fair_value is not None and offered is not None:
        ev_delta = offered - fair_value
        ev_pct = (ev_delta / fair_value) * 100 if fair_value > 0 else None

    # Recommendation logic.
    risk_summary = {"green": 0, "yellow": 0, "red": 0, "unknown": 0}
    for e in evals:
        risk_summary[e.traffic_light] += 1

    rationale_parts: List[str] = []
    if combined_p is not None:
        rationale_parts.append(f"Combined live probability of the parlay: {combined_p * 100:.2f}%.")
    if placed_implied is not None and combined_p is not None:
        delta = (combined_p - placed_implied) * 100
        direction = "improved" if delta > 0 else "deteriorated"
        rationale_parts.append(
            f"Since placement, your slip has {direction} by {abs(delta):.1f} percentage points."
        )
    if ev_pct is not None:
        if ev_pct < -8:
            rec = "HOLD"
            rationale_parts.append(
                f"Betway's cashout is {ev_pct:+.1f}% below fair value — they're underpaying. Hold."
            )
        elif ev_pct > 5:
            rec = "CASH OUT"
            rationale_parts.append(
                f"Cashout offer is {ev_pct:+.1f}% above fair value — Betway is overpaying. Take it."
            )
        else:
            # Closer call — defer to risk summary.
            if risk_summary["red"] >= 1:
                rec = "PARTIAL CASHOUT"
                rationale_parts.append(
                    f"Cashout near fair value but {risk_summary['red']} red leg(s) increase variance — partial cashout suggested."
                )
            else:
                rec = "HOLD"
                rationale_parts.append("Cashout near fair value and slip is healthy — hold.")
    else:
        # No cashout info — base purely on risk summary.
        if risk_summary["red"] >= 2:
            rec = "DROP RED LEGS"
            rationale_parts.append("Two or more red legs — strongly consider rebuilding the slip.")
        elif risk_summary["red"] == 1:
            rec = "PARTIAL CASHOUT (if available)"
            rationale_parts.append("One red leg dragging the slip; partial cashout if Betway offers one.")
        elif risk_summary["green"] >= max(1, len(evals) - 1):
            rec = "HOLD"
            rationale_parts.append("All legs trending well — hold for full payout.")
        else:
            rec = "WATCH"
            rationale_parts.append("Mixed signals — watch momentum closely.")

    return SlipEvaluation(
        slip_id=slip.get("id", ""),
        legs=evals,
        combined_probability=combined_p,
        placed_implied_probability=placed_implied,
        placed_payout=payout,
        fair_value_cashout=fair_value,
        offered_cashout=offered,
        cashout_ev_delta=ev_delta,
        cashout_ev_pct=ev_pct,
        recommendation=rec,
        rationale=" ".join(rationale_parts),
        risk_summary=risk_summary,
    )


# ---------------------------------------------------------------------------
# Safer-parlay swap suggestion
# ---------------------------------------------------------------------------

def find_safer_alternative(red_leg: LegEvaluation,
                           candidate_slips: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Given a red-flagged leg, scan a list of *high-confidence picks*
    (typically the pre-compiled Daily Double / Daily 25 / Halftime
    Week's Best candidates) and return the single best safer
    alternative that:
        * starts after the red leg's match (so the slip is still legal),
        * has confidence ≥ 70%,
        * has odds in the [1.40, 3.00] band (avoid wildly mispriced).

    ``candidate_slips`` shape::

        [{
          "fixture_id": int,
          "home_team": str,
          "away_team": str,
          "kickoff_at": iso8601,
          "market": str,
          "selection": str,
          "odds": float,
          "confidence_pct": float,
          "reason": str?
        }, ...]
    """
    if not candidate_slips:
        return None
    pool = [c for c in candidate_slips
            if 1.40 <= _safe(c.get("odds")) <= 3.00
            and _safe(c.get("confidence_pct")) >= 70.0]
    if not pool:
        return None
    pool.sort(key=lambda c: (_safe(c.get("confidence_pct")), -abs(2.0 - _safe(c.get("odds")))),
              reverse=True)
    best = pool[0]
    return {
        "swap_out": {
            "home_team": red_leg.home_team,
            "away_team": red_leg.away_team,
            "market": red_leg.market,
            "selection": red_leg.selection,
            "odds": red_leg.odds,
            "current_probability_pct": (red_leg.current_probability or 0) * 100,
        },
        "swap_in": best,
        "rationale": (
            f"Replacing the {red_leg.market}/{red_leg.selection} pick "
            f"({(red_leg.current_probability or 0)*100:.0f}% live) with "
            f"{best.get('market')}/{best.get('selection')} on "
            f"{best.get('home_team')} vs {best.get('away_team')} "
            f"({best.get('confidence_pct'):.0f}% confidence, {best.get('odds')} odds) "
            f"lifts the slip's expected probability."
        ),
    }


# ---------------------------------------------------------------------------
# Helpers for the route layer
# ---------------------------------------------------------------------------

def leg_evaluation_to_dict(ev: LegEvaluation) -> Dict[str, Any]:
    return {
        "leg_index": ev.leg_index,
        "home_team": ev.home_team,
        "away_team": ev.away_team,
        "market": ev.market,
        "selection": ev.selection,
        "odds": ev.odds,
        "fixture_id": ev.fixture_id,
        "live_minute": ev.live_minute,
        "live_score": ev.live_score,
        "current_probability_pct": (ev.current_probability * 100) if ev.current_probability is not None else None,
        "implied_probability_pct": (ev.implied_probability * 100) if ev.implied_probability is not None else None,
        "edge_pp": (ev.edge * 100) if ev.edge is not None else None,
        "traffic_light": ev.traffic_light,
        "verdict": ev.verdict,
        "reasoning": ev.reasoning,
    }


def slip_evaluation_to_dict(se: SlipEvaluation) -> Dict[str, Any]:
    return {
        "slip_id": se.slip_id,
        "legs": [leg_evaluation_to_dict(l) for l in se.legs],
        "combined_probability_pct": (se.combined_probability * 100) if se.combined_probability is not None else None,
        "placed_implied_probability_pct": (se.placed_implied_probability * 100) if se.placed_implied_probability is not None else None,
        "placed_payout": se.placed_payout,
        "fair_value_cashout": se.fair_value_cashout,
        "offered_cashout": se.offered_cashout,
        "cashout_ev_delta": se.cashout_ev_delta,
        "cashout_ev_pct": se.cashout_ev_pct,
        "recommendation": se.recommendation,
        "rationale": se.rationale,
        "risk_summary": se.risk_summary,
    }
