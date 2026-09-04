"""Iter 55 — Head-to-Head Engine.

Comprehensive H2H intelligence layer used by every NDAKUBET prediction
pipeline (Classic, Quantum, /gold).  H2H is NOT an optional UI stat: it
is a first-class input to the prediction algorithms alongside form,
xG, tactical, market and context features.

Design principles
-----------------
* One source of truth. All three engines call this module — none
  re-implements H2H heuristics.
* Learns the matchup, doesn't just tally W/D/L. Features include venue
  splits, previous-season vs previous-2-seasons breakouts, goal-timing
  buckets, BTTS/O-U rates, conversion, competition context, dominance
  score, and recency-vs-long-term drift.
* Competition-aware. Reuses `competition_context.relevance_weight` so
  friendlies do not contaminate a league prediction's H2H (but flip to
  high-weight when the upcoming fixture is itself a friendly).
* Bounded influence. Adjustments are capped so H2H never overrides
  form/xG/market. Small samples receive a lower confidence bump.
* Fail-open. Missing H2H returns a "no evidence" payload with
  zero-magnitude deltas — the caller is unaffected.

Public API
----------
    fetch_h2h_meetings(db, home_id, away_id, upcoming_kickoff_iso,
                       max_history=25)
        → list[dict] ordered date-desc, ready for feature extraction.

    compute_h2h_features(meetings, home_id, away_id, *,
                         upcoming_ctx="LEAGUE",
                         upcoming_kickoff_iso=None)
        → dict of 30+ H2H features (see FEATURE_KEYS below).

    compute_h2h_adjustments(features, *,
                             p_1x2=(ph, pd, pa),
                             home_xg=None, away_xg=None,
                             home_form_ppg=None, away_form_ppg=None)
        → dict with market probability deltas + xG shifts + conflict
          flag. Bounded so no market can be pushed >5pp or xG >0.25.

    apply_h2h_to_probs(p_1x2, adj)
        → helper: renormalised (ph, pd, pa) after applying deltas.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from competition_context import (
        classify_context as _cx_classify,
        relevance_weight as _cx_weight,
        LEAGUE as _CX_LEAGUE,
    )
except Exception:  # pragma: no cover
    def _cx_classify(_m): return "LEAGUE"
    def _cx_weight(_a, _b): return 1.0
    _CX_LEAGUE = "LEAGUE"

logger = logging.getLogger(__name__)

# ── Tuning constants (centralised) ─────────────────────────────────
MAX_HISTORY_DEFAULT = 25          # pull up to 25 to make "last 20" available even after filters
DEFAULT_MIN_MEETINGS = 3          # below this we consider H2H "no evidence"
FULL_TRUST_MEETINGS = 12          # ≥ this many → adjustments applied at full magnitude
# Iter 80 — H2H elevated to a first-class predictive factor.  Prior caps
# (5pp / 0.25g / 6pp) capped H2H's contribution well below current form.
# Per user directive, H2H now sits alongside form as a major signal
# while every other existing factor (xG, tactical, squad, referee,
# odds, calibration, market-league veto, etc.) stays untouched.  The
# 50% conflict-damping in `detect_h2h_conflict` still fires when form
# strongly disagrees so H2H never overrides a red-hot form signal.
P1X2_MAX_SHIFT_PP = 10.0          # was 5 — H2H can now shift 1X2 by ±10pp
XG_MAX_SHIFT = 0.40               # was 0.25 — H2H can now shift xG by ±0.40g
BTTS_MAX_SHIFT = 0.10             # was 0.06 — ±10pp
OU_MAX_SHIFT = 0.10               # was 0.06 — ±10pp
HT_MAX_SHIFT = 0.08               # was 0.05 — ±8pp for HT-family markets
RECENT_WINDOW = 5                 # "recent" H2H window for trend detection


FEATURE_KEYS = (
    # Sample sizes
    "h2h_total_matches", "h2h_effective_matches", "h2h_recent_matches",
    "h2h_prev_season_matches", "h2h_prev_two_seasons_matches",
    "h2h_venue_home_matches", "h2h_venue_away_matches",
    # Long-term record
    "h2h_home_wins", "h2h_away_wins", "h2h_draws",
    "h2h_home_win_rate", "h2h_away_win_rate", "h2h_draw_rate",
    # Recent (last N) record
    "h2h_recent_home_wins", "h2h_recent_away_wins", "h2h_recent_draws",
    # Venue-specific
    "h2h_home_venue_home_wins", "h2h_home_venue_away_wins", "h2h_home_venue_draws",
    "h2h_home_venue_win_rate",
    "h2h_away_venue_home_wins", "h2h_away_venue_away_wins", "h2h_away_venue_draws",
    "h2h_home_venue_avg_home_goals", "h2h_home_venue_avg_away_goals",
    # Goals
    "h2h_avg_total_goals", "h2h_avg_home_goals", "h2h_avg_away_goals",
    "h2h_goal_diff_per_match",
    # Market rates
    "h2h_btts_rate", "h2h_over_15_rate", "h2h_over_25_rate", "h2h_over_35_rate",
    "h2h_under_25_rate", "h2h_home_clean_sheet_rate", "h2h_away_clean_sheet_rate",
    # HT/2H
    "h2h_first_half_goal_rate", "h2h_second_half_goal_rate",
    "h2h_ht_btts_rate", "h2h_ht_over_05_rate",
    # Trend
    "h2h_recent_trend_delta_home_pp",  # recent home wr − long-term home wr
    "h2h_long_term_trend",              # "home_dominant" | "away_dominant" | "balanced"
    "h2h_dominance_score",              # −100..+100 (positive = home dominant)
    # Season splits (last season, last 2 seasons)
    "h2h_prev_season_home_wr", "h2h_prev_season_away_wr", "h2h_prev_season_avg_goals",
    "h2h_prev_two_seasons_avg_goals",
    # Confidence
    "h2h_confidence",                    # 0..1 — magnitude of any adjustment
    # Audit
    "h2h_sample_source",                 # "db.matches" | "empty"
)


# ══════════════════════════════════════════════════════════════════
# 1. Data retrieval
# ══════════════════════════════════════════════════════════════════
async def fetch_h2h_meetings(
    db,
    home_id: int,
    away_id: int,
    upcoming_kickoff_iso: Optional[str] = None,
    *,
    max_history: int = MAX_HISTORY_DEFAULT,
) -> List[Dict[str, Any]]:
    """Pull up to `max_history` prior meetings between the two teams
    from `db.matches` (settled fixtures only). Ordered date-desc so
    the caller can slice `[:5]` for recent or `[:20]` for long-term.

    Also filters out any meetings scheduled AFTER `upcoming_kickoff_iso`
    (so we never leak a future fixture into the H2H feature set).
    """
    if not home_id or not away_id or home_id == away_id:
        return []
    # Accept BOTH schema shapes: legacy `status.short` (nested doc from
    # early API-Sports ingest) AND the newer `status: "FT"` string form
    # (used by the fixtures-sync pipeline since Iter 145).
    status_settled = {"$in": ["FT", "AET", "PEN"]}
    query: Dict[str, Any] = {
        "$or": [
            {"home_team.id": int(home_id), "away_team.id": int(away_id),
             "$or": [{"status.short": status_settled}, {"status": status_settled}]},
            {"home_team.id": int(away_id), "away_team.id": int(home_id),
             "$or": [{"status.short": status_settled}, {"status": status_settled}]},
        ],
    }
    # Iter 55 — anti-leakage: only prior meetings.
    if upcoming_kickoff_iso:
        try:
            query["date"] = {"$lt": upcoming_kickoff_iso}
        except Exception:
            pass

    try:
        cursor = db["matches"].find(
            query,
            {
                "_id": 0, "fixture_id": 1, "date": 1,
                "home_team": 1, "away_team": 1,
                "goals": 1, "goals_home": 1, "goals_away": 1,
                "score": 1, "ht_home": 1, "ht_away": 1,
                "league": 1, "status": 1, "venue": 1,
            },
        ).sort("date", -1).limit(int(max_history))
        rows = await cursor.to_list(length=int(max_history))
        return rows or []
    except Exception as e:
        logger.debug("h2h fetch failed home=%s away=%s: %s", home_id, away_id, e)
        return []


# ══════════════════════════════════════════════════════════════════
# 2. Feature engineering
# ══════════════════════════════════════════════════════════════════
def _goals_from(m: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    """Return (home_goals, away_goals) tolerating multiple schema shapes."""
    if "goals_home" in m and m.get("goals_home") is not None:
        gh = m.get("goals_home")
        ga = m.get("goals_away")
    else:
        g = m.get("goals") or (m.get("score") or {}).get("fulltime") or {}
        gh = g.get("home") if isinstance(g, dict) else None
        ga = g.get("away") if isinstance(g, dict) else None
    try:
        return int(gh), int(ga)
    except (TypeError, ValueError):
        return None, None


def _ht_goals_from(m: Dict[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    if "ht_home" in m and m.get("ht_home") is not None:
        try:
            return int(m["ht_home"]), int(m["ht_away"])
        except (TypeError, ValueError):
            pass
    g = (m.get("score") or {}).get("halftime") or {}
    if isinstance(g, dict):
        try:
            return int(g.get("home")), int(g.get("away"))
        except (TypeError, ValueError):
            return None, None
    return None, None


def _kickoff_dt(m: Dict[str, Any]) -> Optional[datetime]:
    d = m.get("date")
    if not d:
        return None
    try:
        # API-Sports uses ISO strings with "Z" or offset
        if isinstance(d, str):
            return datetime.fromisoformat(d.replace("Z", "+00:00"))
        if isinstance(d, datetime):
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None
    return None


def _season_bucket(dt: datetime, ref: datetime) -> str:
    """Return 'current', 'prev', 'prev2', 'older' relative to `ref`.

    Football seasons roughly Aug→May. Bucket by 12-month rolling windows
    from `ref`.
    """
    if not dt:
        return "older"
    delta_days = (ref - dt).days
    if delta_days < 0:
        return "current"  # future — shouldn't happen after upcoming filter
    if delta_days <= 365:
        return "prev"       # within 1 year of upcoming
    if delta_days <= 730:
        return "prev2"      # 1-2 years back
    return "older"


def _blank_features() -> Dict[str, Any]:
    """Zero-evidence feature set. All rates default to neutral 0.5, all
    counts to 0, confidence 0."""
    out = {k: 0 for k in FEATURE_KEYS}
    # Set rate defaults to neutral (0.5) so downstream code has a sane
    # fallback if it forgets to check confidence.
    for k in FEATURE_KEYS:
        if k.endswith("_rate") or k.endswith("_wr"):
            out[k] = 0.5
    out["h2h_avg_total_goals"] = 2.6
    out["h2h_avg_home_goals"] = 1.3
    out["h2h_avg_away_goals"] = 1.3
    out["h2h_goal_diff_per_match"] = 0.0
    out["h2h_dominance_score"] = 0.0
    out["h2h_recent_trend_delta_home_pp"] = 0.0
    out["h2h_long_term_trend"] = "no_evidence"
    out["h2h_confidence"] = 0.0
    out["h2h_sample_source"] = "empty"
    out["h2h_prev_season_avg_goals"] = 2.6
    out["h2h_prev_two_seasons_avg_goals"] = 2.6
    return out


def compute_h2h_features(
    meetings: List[Dict[str, Any]],
    home_id: int,
    away_id: int,
    *,
    upcoming_ctx: str = _CX_LEAGUE,
    upcoming_kickoff_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Turn a list of prior meetings into a feature dict.

    Args
    ----
    meetings           list ordered date-desc from `fetch_h2h_meetings`
    home_id, away_id   the team IDs for the UPCOMING fixture (used to
                       orient wins from the upcoming home team's POV)
    upcoming_ctx       context of the upcoming fixture (competition_context)
    upcoming_kickoff_iso  reference date for season bucketing.
    """
    if not meetings:
        return _blank_features()

    ref_dt = None
    if upcoming_kickoff_iso:
        try:
            ref_dt = datetime.fromisoformat(upcoming_kickoff_iso.replace("Z", "+00:00"))
        except Exception:
            ref_dt = None
    if ref_dt is None:
        ref_dt = datetime.now(timezone.utc)

    # Accumulators (from the UPCOMING home team's POV).
    n_total = 0
    n_effective_w = 0.0   # weighted by competition-context relevance
    home_wins = away_wins = draws = 0
    goals_home_total = goals_away_total = 0
    ht_goal_matches = sh_goal_matches = 0
    ht_btts_matches = ht_over05_matches = 0
    btts_matches = over15 = over25 = over35 = 0
    home_cs = away_cs = 0

    venue_home_n = venue_home_home_w = venue_home_away_w = venue_home_draws = 0
    venue_home_home_g = venue_home_away_g = 0
    venue_away_n = venue_away_home_w = venue_away_away_w = venue_away_draws = 0

    prev_n = prev_home_w = prev_away_w = prev_draws = prev_total_goals = 0
    prev2_n = prev2_total_goals = 0

    recent_home_w = recent_away_w = recent_draws = 0

    for idx, m in enumerate(meetings):
        gh, ga = _goals_from(m)
        if gh is None or ga is None:
            continue
        stored_home_id = int((m.get("home_team") or {}).get("id") or 0)
        if stored_home_id == 0:
            continue
        # Orient: convert to (upcoming_home_goals, upcoming_away_goals).
        if stored_home_id == home_id:
            hg, ag = gh, ga
            venue_matches_upcoming_home = True   # upcoming home team WAS home in this meeting
        elif stored_home_id == away_id:
            hg, ag = ga, gh
            venue_matches_upcoming_home = False
        else:
            continue  # neither team was home — malformed row

        # Competition-context weight.
        w = _cx_weight(_cx_classify(m), upcoming_ctx)
        n_total += 1
        n_effective_w += w

        # Long-term W/D/L (from upcoming home POV, unweighted)
        if hg > ag: home_wins += 1
        elif hg < ag: away_wins += 1
        else: draws += 1

        # Goals
        goals_home_total += hg
        goals_away_total += ag
        if hg + ag >= 2: over15 += 1
        if hg + ag >= 3: over25 += 1
        if hg + ag >= 4: over35 += 1
        if hg >= 1 and ag >= 1: btts_matches += 1
        if ag == 0 and hg >= 0: home_cs += 1
        if hg == 0 and ag >= 0: away_cs += 1

        # HT / 2H
        ht_h, ht_a = _ht_goals_from(m)
        if ht_h is not None and ht_a is not None:
            if (ht_h + ht_a) >= 1: ht_goal_matches += 1
            if (ht_h + ht_a) >= 1: ht_over05_matches += 1
            if ht_h >= 1 and ht_a >= 1: ht_btts_matches += 1
            sh_total = (hg - ht_h) + (ag - ht_a)
            if sh_total >= 1: sh_goal_matches += 1

        # Venue splits (was the upcoming home team home in this meeting?)
        if venue_matches_upcoming_home:
            venue_home_n += 1
            if hg > ag: venue_home_home_w += 1
            elif hg < ag: venue_home_away_w += 1
            else: venue_home_draws += 1
            venue_home_home_g += hg
            venue_home_away_g += ag
        else:
            venue_away_n += 1
            # Note: "home team playing AWAY at their opponent" — from upcoming home POV.
            if hg > ag: venue_away_home_w += 1
            elif hg < ag: venue_away_away_w += 1
            else: venue_away_draws += 1

        # Season bucketing
        dt = _kickoff_dt(m)
        if dt:
            bucket = _season_bucket(dt, ref_dt)
            if bucket == "prev":
                prev_n += 1
                prev_total_goals += (hg + ag)
                if hg > ag: prev_home_w += 1
                elif hg < ag: prev_away_w += 1
                else: prev_draws += 1
            elif bucket == "prev2":
                prev2_n += 1
                prev2_total_goals += (hg + ag)

        # Recent (first N in date-desc list)
        if idx < RECENT_WINDOW:
            if hg > ag: recent_home_w += 1
            elif hg < ag: recent_away_w += 1
            else: recent_draws += 1

    if n_total == 0:
        return _blank_features()

    def _rate(num: int, den: int, default: float = 0.5) -> float:
        return round(num / den, 4) if den > 0 else default

    home_wr = _rate(home_wins, n_total)
    away_wr = _rate(away_wins, n_total)
    draw_wr = _rate(draws, n_total)
    recent_n = min(RECENT_WINDOW, n_total)
    recent_home_wr = _rate(recent_home_w, recent_n)
    trend_delta = round((recent_home_wr - home_wr) * 100, 2)

    dominance = round(100 * (home_wins - away_wins) / n_total, 1)
    if dominance >= 30:
        long_term = "home_dominant"
    elif dominance <= -30:
        long_term = "away_dominant"
    else:
        long_term = "balanced"

    # Confidence: scales with effective sample size, clipped 0..1.
    confidence = min(1.0, n_effective_w / FULL_TRUST_MEETINGS)

    return {
        "h2h_total_matches": n_total,
        "h2h_effective_matches": round(n_effective_w, 2),
        "h2h_recent_matches": recent_n,
        "h2h_prev_season_matches": prev_n,
        "h2h_prev_two_seasons_matches": prev2_n,
        "h2h_venue_home_matches": venue_home_n,
        "h2h_venue_away_matches": venue_away_n,
        "h2h_home_wins": home_wins,
        "h2h_away_wins": away_wins,
        "h2h_draws": draws,
        "h2h_home_win_rate": home_wr,
        "h2h_away_win_rate": away_wr,
        "h2h_draw_rate": draw_wr,
        "h2h_recent_home_wins": recent_home_w,
        "h2h_recent_away_wins": recent_away_w,
        "h2h_recent_draws": recent_draws,
        "h2h_home_venue_home_wins": venue_home_home_w,
        "h2h_home_venue_away_wins": venue_home_away_w,
        "h2h_home_venue_draws": venue_home_draws,
        "h2h_home_venue_win_rate": _rate(venue_home_home_w, venue_home_n),
        "h2h_away_venue_home_wins": venue_away_home_w,
        "h2h_away_venue_away_wins": venue_away_away_w,
        "h2h_away_venue_draws": venue_away_draws,
        "h2h_home_venue_avg_home_goals": round(venue_home_home_g / venue_home_n, 2) if venue_home_n else 0.0,
        "h2h_home_venue_avg_away_goals": round(venue_home_away_g / venue_home_n, 2) if venue_home_n else 0.0,
        "h2h_avg_total_goals": round((goals_home_total + goals_away_total) / n_total, 2),
        "h2h_avg_home_goals": round(goals_home_total / n_total, 2),
        "h2h_avg_away_goals": round(goals_away_total / n_total, 2),
        "h2h_goal_diff_per_match": round((goals_home_total - goals_away_total) / n_total, 2),
        "h2h_btts_rate": _rate(btts_matches, n_total),
        "h2h_over_15_rate": _rate(over15, n_total),
        "h2h_over_25_rate": _rate(over25, n_total),
        "h2h_over_35_rate": _rate(over35, n_total),
        "h2h_under_25_rate": _rate(n_total - over25, n_total),
        "h2h_home_clean_sheet_rate": _rate(home_cs, n_total),
        "h2h_away_clean_sheet_rate": _rate(away_cs, n_total),
        "h2h_first_half_goal_rate": _rate(ht_goal_matches, n_total),
        "h2h_second_half_goal_rate": _rate(sh_goal_matches, n_total),
        "h2h_ht_btts_rate": _rate(ht_btts_matches, n_total),
        "h2h_ht_over_05_rate": _rate(ht_over05_matches, n_total),
        "h2h_recent_trend_delta_home_pp": trend_delta,
        "h2h_long_term_trend": long_term,
        "h2h_dominance_score": dominance,
        "h2h_prev_season_home_wr": _rate(prev_home_w, prev_n),
        "h2h_prev_season_away_wr": _rate(prev_away_w, prev_n),
        "h2h_prev_season_avg_goals": round(prev_total_goals / prev_n, 2) if prev_n else 2.6,
        "h2h_prev_two_seasons_avg_goals": round(prev2_total_goals / prev2_n, 2) if prev2_n else 2.6,
        "h2h_confidence": round(confidence, 3),
        "h2h_sample_source": "db.matches",
    }


# ══════════════════════════════════════════════════════════════════
# 3. Prediction adjustment
# ══════════════════════════════════════════════════════════════════
def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def detect_h2h_conflict(
    features: Dict[str, Any],
    *,
    home_form_ppg: Optional[float] = None,
    away_form_ppg: Optional[float] = None,
) -> Optional[str]:
    """Return a short description string if H2H strongly disagrees with
    current form, else None. Bounds: only flags when H2H has ≥ 8
    effective meetings AND form gap ≥ 0.6 PPG AND opposite direction.
    """
    if (features.get("h2h_effective_matches") or 0) < 8:
        return None
    if home_form_ppg is None or away_form_ppg is None:
        return None
    form_delta = float(home_form_ppg) - float(away_form_ppg)
    dominance = float(features.get("h2h_dominance_score") or 0)
    if form_delta >= 0.6 and dominance <= -30:
        return (f"conflict: home currently in stronger form (Δ{form_delta:+.2f} PPG) "
                f"but H2H shows away side dominant ({dominance:+.0f})")
    if form_delta <= -0.6 and dominance >= 30:
        return (f"conflict: away currently in stronger form (Δ{form_delta:+.2f} PPG) "
                f"but H2H shows home side dominant ({dominance:+.0f})")
    return None


def compute_h2h_adjustments(
    features: Dict[str, Any],
    *,
    p_1x2: Optional[Tuple[float, float, float]] = None,
    home_xg: Optional[float] = None,
    away_xg: Optional[float] = None,
    home_form_ppg: Optional[float] = None,
    away_form_ppg: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute bounded H2H-driven adjustments for every relevant market.

    Returns a dict:
      {
        "p_home_delta", "p_draw_delta", "p_away_delta",         # ±5pp cap
        "home_xg_delta", "away_xg_delta",                       # ±0.25 goals cap
        "btts_yes_delta", "over_25_delta", "over_15_delta",     # ±6pp cap
        "over_35_delta", "under_25_delta",
        "ht_over_05_delta", "ht_btts_delta",                    # ±5pp cap
        "conflict_flag", "conflict_note",
        "confidence", "audit"                                    # rationale strings
      }
    """
    audit: List[str] = []
    conf = float(features.get("h2h_confidence") or 0.0)
    n_matches = int(features.get("h2h_total_matches") or 0)
    if n_matches < DEFAULT_MIN_MEETINGS or conf <= 0.01:
        return {
            "p_home_delta": 0.0, "p_draw_delta": 0.0, "p_away_delta": 0.0,
            "home_xg_delta": 0.0, "away_xg_delta": 0.0,
            "btts_yes_delta": 0.0,
            "over_25_delta": 0.0, "over_15_delta": 0.0,
            "over_35_delta": 0.0, "under_25_delta": 0.0,
            "ht_over_05_delta": 0.0, "ht_btts_delta": 0.0,
            "conflict_flag": False, "conflict_note": None,
            "confidence": conf,
            "audit": ["h2h: insufficient evidence (n<%d)" % DEFAULT_MIN_MEETINGS],
        }

    # ── 1X2 skew — blend long-term dominance + recent trend + venue home rate.
    # Dominance is -100..+100 (positive = home). Scale to a ±5pp home vs
    # away skew, then reduce by (1 - draw_effect) so long-term high-draw
    # matchups also get a small draw bump.
    dominance = float(features.get("h2h_dominance_score") or 0.0)  # -100..100
    trend = float(features.get("h2h_recent_trend_delta_home_pp") or 0.0)  # pp
    venue_home_wr = float(features.get("h2h_home_venue_win_rate") or 0.5)
    venue_n = int(features.get("h2h_venue_home_matches") or 0)

    # Base pp shift toward the historically-dominant side.
    # Iter 80 — H2H is now a first-class factor; base shift can reach
    # ±10pp when dominance is extreme.  Trend and venue shifts scale
    # with the elevated cap so a strongly-drifting matchup and a
    # dominant home-venue record both matter more than before.
    base_shift = (dominance / 100.0) * P1X2_MAX_SHIFT_PP  # −10..+10 pp
    # Add trend nudge (up to ±4pp) so a shifting matchup is respected.
    trend_shift = _clamp(trend * 0.8, -4.0, 4.0)
    # Venue-specific bonus: if upcoming home team has strong home-vs-B
    # record with ≥ 3 venue-home meetings, add up to +5pp home.
    venue_shift = 0.0
    if venue_n >= 3:
        venue_shift = _clamp((venue_home_wr - 0.5) * 14.0, -5.0, 5.0)
    p_home_shift_pp = _clamp(base_shift + trend_shift + venue_shift, -P1X2_MAX_SHIFT_PP, P1X2_MAX_SHIFT_PP)
    # Draw allowance: when the H2H shows high draw rate, add a small draw boost.
    draw_rate = float(features.get("h2h_draw_rate") or 0.3)
    draw_bump = _clamp((draw_rate - 0.28) * 12.0, -3.0, 3.0)  # ±3pp
    p_draw_shift_pp = draw_bump
    p_away_shift_pp = -(p_home_shift_pp + p_draw_shift_pp)

    # Scale everything by confidence (small-sample H2H → gentler shifts).
    p_home_delta = (p_home_shift_pp * conf) / 100.0
    p_draw_delta = (p_draw_shift_pp * conf) / 100.0
    p_away_delta = (p_away_shift_pp * conf) / 100.0
    audit.append(
        f"h2h_1x2: dom={dominance:+.0f} trend={trend:+.1f}pp venue_home={venue_n}("
        f"wr={venue_home_wr:.2f}) → ΔH={p_home_delta*100:+.2f}pp "
        f"ΔD={p_draw_delta*100:+.2f}pp ΔA={p_away_delta*100:+.2f}pp"
    )

    # ── xG shift — anchor to (h2h_avg_total_goals − 2.6) with proportional split.
    # Iter 80 — Coefficient raised from 0.15 → 0.30 so a matchup with a
    # 3.5-goal average actually reaches the elevated ±0.40 cap.
    avg_goals = float(features.get("h2h_avg_total_goals") or 2.6)
    goal_delta = avg_goals - 2.6                     # −2.6..+2.6
    total_xg_shift = _clamp(goal_delta * 0.30, -XG_MAX_SHIFT * 2, XG_MAX_SHIFT * 2)
    # Split by goal-diff direction so a home-heavy scorer bias lands on home.
    gd = float(features.get("h2h_goal_diff_per_match") or 0.0)  # positive = home outscores
    home_share = 0.5 + _clamp(gd * 0.10, -0.30, 0.30)
    home_xg_delta = _clamp(total_xg_shift * home_share * conf, -XG_MAX_SHIFT, XG_MAX_SHIFT)
    away_xg_delta = _clamp(total_xg_shift * (1 - home_share) * conf, -XG_MAX_SHIFT, XG_MAX_SHIFT)
    audit.append(f"h2h_xg: avg_goals={avg_goals:.2f} gd={gd:+.2f} → ΔxG_h={home_xg_delta:+.2f} ΔxG_a={away_xg_delta:+.2f}")

    # ── BTTS shift toward historical rate.
    # Iter 80 — Coefficient 0.15 → 0.30 so a 70%-BTTS matchup reaches the
    # elevated ±10pp cap.  Existing prediction-engine BTTS logic (Poisson
    # `btts_probs`, Iter-75 drop rule, Iter-77 per-league veto) remains
    # active — this only reshapes how strongly H2H nudges the probability.
    btts_rate = float(features.get("h2h_btts_rate") or 0.5)
    btts_delta = _clamp((btts_rate - 0.5) * 0.30, -BTTS_MAX_SHIFT, BTTS_MAX_SHIFT) * conf
    # ── O/U shifts
    o25_rate = float(features.get("h2h_over_25_rate") or 0.5)
    o15_rate = float(features.get("h2h_over_15_rate") or 0.7)
    o35_rate = float(features.get("h2h_over_35_rate") or 0.3)
    over_25_delta = _clamp((o25_rate - 0.5) * 0.30, -OU_MAX_SHIFT, OU_MAX_SHIFT) * conf
    over_15_delta = _clamp((o15_rate - 0.7) * 0.20, -OU_MAX_SHIFT, OU_MAX_SHIFT) * conf
    over_35_delta = _clamp((o35_rate - 0.3) * 0.20, -OU_MAX_SHIFT, OU_MAX_SHIFT) * conf
    # ── HT shifts
    ht_o05_rate = float(features.get("h2h_ht_over_05_rate") or 0.7)
    ht_btts_rate = float(features.get("h2h_ht_btts_rate") or 0.25)
    ht_over_05_delta = _clamp((ht_o05_rate - 0.7) * 0.20, -HT_MAX_SHIFT, HT_MAX_SHIFT) * conf
    ht_btts_delta = _clamp((ht_btts_rate - 0.25) * 0.30, -HT_MAX_SHIFT, HT_MAX_SHIFT) * conf

    audit.append(
        f"h2h_markets: BTTS={btts_rate:.2f}(Δ{btts_delta*100:+.2f}pp) "
        f"O2.5={o25_rate:.2f}(Δ{over_25_delta*100:+.2f}pp) "
        f"HT0.5={ht_o05_rate:.2f}(Δ{ht_over_05_delta*100:+.2f}pp) "
        f"conf={conf:.2f}"
    )

    # ── Conflict detection (form vs H2H)
    conflict_note = detect_h2h_conflict(
        features, home_form_ppg=home_form_ppg, away_form_ppg=away_form_ppg,
    )
    if conflict_note:
        audit.append(conflict_note)
        # Dampen 1X2 shift by 50% when H2H disagrees with strong current form.
        p_home_delta *= 0.5
        p_draw_delta *= 0.5
        p_away_delta *= 0.5

    return {
        "p_home_delta": round(p_home_delta, 4),
        "p_draw_delta": round(p_draw_delta, 4),
        "p_away_delta": round(p_away_delta, 4),
        "home_xg_delta": round(home_xg_delta, 3),
        "away_xg_delta": round(away_xg_delta, 3),
        "btts_yes_delta": round(btts_delta, 4),
        "over_25_delta": round(over_25_delta, 4),
        "over_15_delta": round(over_15_delta, 4),
        "over_35_delta": round(over_35_delta, 4),
        "under_25_delta": round(-over_25_delta, 4),  # symmetric
        "ht_over_05_delta": round(ht_over_05_delta, 4),
        "ht_btts_delta": round(ht_btts_delta, 4),
        "conflict_flag": bool(conflict_note),
        "conflict_note": conflict_note,
        "confidence": conf,
        "audit": audit,
    }


def apply_h2h_to_probs(
    p_1x2: Tuple[float, float, float],
    adj: Dict[str, Any],
) -> Tuple[float, float, float]:
    """Apply H2H-derived 1X2 deltas and renormalise. Bounded per the
    cap in `compute_h2h_adjustments` so this always yields a valid
    probability triple."""
    ph, pd, pa = p_1x2
    ph = max(0.02, ph + float(adj.get("p_home_delta") or 0.0))
    pd = max(0.02, pd + float(adj.get("p_draw_delta") or 0.0))
    pa = max(0.02, pa + float(adj.get("p_away_delta") or 0.0))
    total = ph + pd + pa
    if total <= 0:
        return p_1x2
    return ph / total, pd / total, pa / total


# ══════════════════════════════════════════════════════════════════
# 4. Convenience wrapper — one-shot for callers
# ══════════════════════════════════════════════════════════════════
async def build_h2h_payload(
    db,
    *,
    home_id: int,
    away_id: int,
    upcoming_ctx: str = _CX_LEAGUE,
    upcoming_kickoff_iso: Optional[str] = None,
    home_form_ppg: Optional[float] = None,
    away_form_ppg: Optional[float] = None,
    p_1x2: Optional[Tuple[float, float, float]] = None,
    home_xg: Optional[float] = None,
    away_xg: Optional[float] = None,
    max_history: int = MAX_HISTORY_DEFAULT,
) -> Dict[str, Any]:
    """Single call that produces the full H2H payload.

    Returns:
      {
        "features": {...30+ features...},
        "adjustments": {...market deltas...},
        "meetings_used": int,
      }
    """
    meetings = await fetch_h2h_meetings(
        db, home_id, away_id, upcoming_kickoff_iso, max_history=max_history,
    )
    features = compute_h2h_features(
        meetings, home_id, away_id,
        upcoming_ctx=upcoming_ctx, upcoming_kickoff_iso=upcoming_kickoff_iso,
    )
    adj = compute_h2h_adjustments(
        features, p_1x2=p_1x2,
        home_xg=home_xg, away_xg=away_xg,
        home_form_ppg=home_form_ppg, away_form_ppg=away_form_ppg,
    )
    return {
        "features": features,
        "adjustments": adj,
        "meetings_used": len(meetings),
    }
