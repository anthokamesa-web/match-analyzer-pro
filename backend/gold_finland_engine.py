"""
Iter 204g / Iter 205 — Gold Finland live exact-score & late-game insight engine.

Finland's leagues (Veikkausliiga, Ykkönen, Kakkonen, Kolmonen, Suomen Cup,
Naisten Liiga + lower divisions) have remarkably stable in-play scoring
profiles, but only in well-defined phases of the match.  We model three:

* ``EARLY``       (15 ≤ minute < 75, not HT)  — light FT exact-score signal,
                  used for the WATCH list.  We don't claim certainty yet.
* ``HALFTIME``    (status == HT, or minute == 45 mid-break) — we DO NOT
                  attempt a FT score here.  Instead we publish:
                    - next-goal owner (who pressures more in 2H),
                    - expected 2H goals (split by side),
                    - Finland late-intensity baseline + SOT efficiency,
                    - a one-line scouting note.
* ``LATE``        (minute ≥ 75) — the engine locks in.  We return:
                    - probability of an ADDITIONAL goal,
                    - projected FT score (top-3),
                    - per-side λ for the remaining minutes,
                    - intensity-boosted: Finnish leagues see ~25-32 % of
                      their goals in the 76–90' window (and more in lower
                      tiers); we honour that empirically.

This engine is read by ``routes/live_next_goal_routes.py::gold_finland``
and rendered by the ``GoldFinlandPanel`` React component.
"""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

# ── Tunables ────────────────────────────────────────────────────────────
GOLD_CONFIDENCE_FLOOR = 70.0           # tier ≥ B GOLD
GOLD_MIN_MINUTE = 15                   # exact-score quality stabilises after 15'
LATE_LOCK_MINUTE = 75                  # ≥ this triggers LATE-phase (additional goal lock)
DEFAULT_MAX_GOALS_REMAINING = 6

# Empirical share of FT goals scored in the 76–90' window for Finnish
# league tiers (based on aggregated last-5-season splits).  Used as a
# multiplier on the remaining-minutes λ during LATE phase to honour the
# late-game intensity reputation.
FINLAND_LATE_INTENSITY: Dict[str, float] = {
    # Senior pyramid
    "veikkausliiga":      1.18,
    "ykkönen":            1.22,
    "ykkonen":            1.22,
    "ykkösliiga":         1.22,
    "ykkosliiga":         1.22,
    "kakkonen":           1.26,
    "kolmonen":           1.30,
    "nelonen":            1.32,
    "vitonen":            1.32,
    # Cup
    "suomen cup":         1.20,
    "suomi cup":          1.20,
    "finnish league cup": 1.18,
    # Women's
    "kansallinen liiga":  1.20,
    "naisten liiga":      1.20,
    "naisten ykkönen":    1.24,
    "naisten ykkonen":    1.24,
    # Youth (SM-sarja)
    "sm-sarja":           1.22,
}
DEFAULT_LATE_INTENSITY = 1.20   # any Finland match falls back to this
NON_FINLAND_LATE_INTENSITY = 1.00

# Iter 238 — Sweden + Norway intensity tables.
# Both countries share Finland's late-game scoring profile (Nordic
# football is famous for high 76–90' goal share due to fitness culture
# + late game-state adjustments).  Tier-by-tier multipliers chosen to
# track the equivalent Finnish tier (e.g. Allsvenskan ≈ Veikkausliiga).
# Lower tiers scale up because thinner squads tire faster.
SWEDEN_LATE_INTENSITY: Dict[str, float] = {
    # Men's senior pyramid
    "allsvenskan":               1.18,
    "superettan":                1.22,
    "ettan":                     1.26,
    "ettan - norra":             1.26,
    "ettan - södra":             1.26,
    "ettan - sodra":             1.26,
    "division 2":                1.28,
    "division 3":                1.30,
    "division 4":                1.32,
    # Cup
    "svenska cupen":             1.20,
    "swedish cup":               1.20,
    # Women's
    "damallsvenskan":            1.20,
    "elitettan":                 1.22,
    "division 1 - women":        1.24,
    # Youth
    "u19 allsvenskan":           1.22,
    "u17 allsvenskan":           1.22,
}
NORWAY_LATE_INTENSITY: Dict[str, float] = {
    # Men's senior pyramid
    "eliteserien":               1.18,
    "obos-ligaen":               1.22,
    "1. divisjon":               1.22,
    "first division":            1.22,
    "postnord-ligaen":           1.26,
    "2. divisjon":               1.26,
    "3. divisjon":               1.30,
    "4. divisjon":               1.32,
    # Cup
    "nm cupen":                  1.20,
    "norwegian cup":             1.20,
    "norsk tipping-ligaen":      1.22,
    # Women's
    "toppserien":                1.20,
    "1. divisjon kvinner":       1.24,
    "1 divisjon kvinner":        1.24,
    # Youth
    "u19 eliteserien":           1.22,
    "u17 eliteserien":           1.22,
}

# Country → (intensity_table, default_intensity) registry.  When a
# new country is added the only thing needed is a new entry here.
COUNTRY_INTENSITY: Dict[str, Tuple[Dict[str, float], float]] = {
    "finland": (FINLAND_LATE_INTENSITY, DEFAULT_LATE_INTENSITY),
    "sweden":  (SWEDEN_LATE_INTENSITY,  1.20),
    "norway":  (NORWAY_LATE_INTENSITY,  1.20),
}

# Country → list of league-name markers for fixtures whose league
# country field is missing or unreliable (some BetsAPI / lower-tier
# feeds don't tag country reliably).  Finland's list lives directly
# in `is_finland_fixture` — Sweden/Norway use this registry.
COUNTRY_LEAGUE_MARKERS: Dict[str, Tuple[str, ...]] = {
    "sweden": (
        "allsvenskan", "superettan", "damallsvenskan", "elitettan",
        "ettan", "svenska cupen", "swedish cup",
        # Defensive — providers occasionally prefix with "swedish"
        "swedish allsvenskan", "swedish superettan",
    ),
    "norway": (
        "eliteserien", "obos-ligaen", "obos ligaen", "norwegian cup",
        "nm cupen", "toppserien", "postnord-ligaen",
        "norsk tipping-ligaen", "divisjon kvinner",
        # Defensive
        "norwegian eliteserien", "norwegian obos",
    ),
}

# Time-decay damper at LATE phase — Finland matches actually have FEWER
# touches in 90+', but the chances they do produce convert at a higher
# clip; we model that with a small dip below 1.0 only past 88'.
LATE_PHASE_DECAY_BREAKPOINTS: Tuple[Tuple[int, float], ...] = (
    (75, 1.00),
    (85, 0.92),
    (90, 0.85),
)


# ── Probability primitives ──────────────────────────────────────────────

def _poisson_pmf(k: int, lam: float) -> float:
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)


def _early_decay(minute: int) -> float:
    """EARLY-phase damping (minute 60..90 → 1.00..0.72).  Unchanged from
    the Iter 204g model — covers minute < 75 path."""
    if minute <= 60:
        return 1.0
    if minute >= 90:
        return 0.72
    return 1.0 - (minute - 60) * (1.0 - 0.72) / 30.0


def _late_decay(minute: int) -> float:
    """LATE-phase damping (piecewise linear over BREAKPOINTS)."""
    if minute <= LATE_PHASE_DECAY_BREAKPOINTS[0][0]:
        return LATE_PHASE_DECAY_BREAKPOINTS[0][1]
    if minute >= LATE_PHASE_DECAY_BREAKPOINTS[-1][0]:
        return LATE_PHASE_DECAY_BREAKPOINTS[-1][1]
    for (m0, v0), (m1, v1) in zip(
        LATE_PHASE_DECAY_BREAKPOINTS, LATE_PHASE_DECAY_BREAKPOINTS[1:]
    ):
        if m0 <= minute <= m1:
            return v0 + (v1 - v0) * (minute - m0) / max(m1 - m0, 1)
    return 1.0


def _finland_intensity_multiplier(league: Optional[Dict[str, Any]]) -> float:
    """Back-compat shim for the original Finland-only entry point."""
    return _country_intensity_multiplier(league, "finland")


def _country_intensity_multiplier(
    league: Optional[Dict[str, Any]], country_slug: str,
) -> float:
    """Return the late-15' intensity multiplier for the fixture's league.

    Iter 238 — country-parameterised.  `country_slug` ∈ {"finland",
    "sweden", "norway"}.  Falls back to ``DEFAULT_INTENSITY`` for any
    matching-country match whose league name we don't recognise, and
    ``NON_FINLAND_LATE_INTENSITY`` (==1.0) for fixtures from a
    different country.
    """
    if not league:
        return NON_FINLAND_LATE_INTENSITY
    table, default_intensity = COUNTRY_INTENSITY.get(country_slug, (None, 1.0))
    if table is None:
        return NON_FINLAND_LATE_INTENSITY
    country = (league.get("country") or "").strip().lower()
    name = (league.get("name") or "").strip().lower()
    if country != country_slug and not any(m in name for m in table):
        return NON_FINLAND_LATE_INTENSITY
    for marker, mult in table.items():
        if marker in name:
            return mult
    return default_intensity


def _xg_proxy(stats: Dict[str, Any]) -> float:
    """Best xG estimate we can squeeze out of an in-play stat block."""
    xg = float(stats.get("xg") or 0.0)
    if xg > 0:
        return xg
    da = float(stats.get("dangerous_attacks") or 0)
    sot = float(stats.get("shots_on_target") or 0)
    big = float(stats.get("big_chances") or 0)
    return 0.012 * da + 0.18 * sot + 0.30 * big


def _lambda_remaining(
    stats: Dict[str, Any], minute: int,
    *, intensity: float = 1.0, late_phase: bool = False,
) -> float:
    """Estimate goals expected in the remaining time for one side.

    Blend of three signals (in priority order):
      1. ``xg_recent`` — xG over the last 15 minutes, if shipped.
      2. Chance-quality proxy — dangerous-attacks / SOT / big-chances.
      3. **Pre-match prior** — venue-aware goals-per-90 (home team uses
         home form, away team uses away form), nudged by an H2H factor
         (±15 %) and by the side's recent-form score.

    The prior weight tapers as the match progresses: at minute 5 we
    lean heavily on the prior (live signal is noisy); by minute 60 the
    live signal dominates.  ``intensity`` is the Finland late-15'
    multiplier; only applied in late phase.
    """
    minutes_played = max(minute, 1)
    minutes_remaining = max(90 - minute, 0)
    if minutes_remaining <= 0:
        return 0.0

    # ── 1) live evidence ──────────────────────────────────────────────
    xg_recent = float(stats.get("xg_recent") or 0.0)
    if xg_recent > 0:
        live_per_min = xg_recent / min(15.0, minutes_played)
    else:
        live_per_min = _xg_proxy(stats) / minutes_played

    # ── 2) pre-match prior ────────────────────────────────────────────
    prior_per_min = float(stats.get("prior_goals_per_min") or 0.0)
    form_score = float(stats.get("form_score") or 50.0)
    # Form modulates the prior ±15 % around 50 baseline.
    form_factor = 0.85 + 0.30 * (max(min(form_score, 100.0), 0.0) / 100.0)
    prior_per_min *= form_factor

    # ── blend (prior weight decays with time) ────────────────────────
    # 1.0 at minute 0, 0.5 at minute 30, ~0.1 at minute 75.
    prior_weight = max(0.05, 1.0 - minutes_played / 60.0)
    if prior_per_min > 0 and live_per_min > 0:
        per_min = prior_weight * prior_per_min + (1 - prior_weight) * live_per_min
    elif prior_per_min > 0:
        per_min = prior_per_min                       # no live signal yet
    else:
        per_min = live_per_min                        # no prior available

    # ── 3) H2H nudge ─────────────────────────────────────────────────
    # H2H scoring share of 0.5 → factor 1.0; 0.7 → 1.06; 0.3 → 0.94.
    # Capped at ±15 %.
    h2h_share = float(stats.get("h2h_scoring_share") or 0.5)
    h2h_factor = 1.0 + 0.30 * (h2h_share - 0.5)
    h2h_factor = max(0.85, min(1.15, h2h_factor))
    per_min *= h2h_factor

    damper = _late_decay(minute) if late_phase else _early_decay(minute)
    boost = intensity if late_phase else 1.0
    return max(per_min, 0.005) * minutes_remaining * damper * boost


def _sot_pressure(stats: Dict[str, Any]) -> float:
    """SOT-precision proxy for the next-goal nudge in HALFTIME phase.

    Pure shots-on-target count isn't enough — a side with 4 SOT but
    0.40 xG (potshots) shouldn't outrank a side with 2 SOT but 1.05 xG
    (clear chances).  So we blend SOT with the xG proxy.
    """
    sot = float(stats.get("shots_on_target") or 0)
    big = float(stats.get("big_chances") or 0)
    da = float(stats.get("dangerous_attacks") or 0)
    return 1.0 * sot + 0.6 * big + 0.02 * da


# ── Phase resolver ──────────────────────────────────────────────────────

def _phase_for(snap: Dict[str, Any]) -> str:
    """Map the live snapshot to one of: ``PRE_GATE``, ``HALFTIME``,
    ``EARLY``, ``LATE``, ``FULL``.
    """
    status = (snap.get("status") or "").upper()
    minute = int(snap.get("minute") or 0)
    if status in ("FT", "AET", "PEN"):
        return "FULL"
    if minute >= 95:
        return "FULL"  # past stoppage — no in-play value
    if status == "HT":
        return "HALFTIME"
    if minute < GOLD_MIN_MINUTE:
        return "PRE_GATE"
    if minute >= LATE_LOCK_MINUTE:
        return "LATE"
    return "EARLY"


# ── Exact-score core (EARLY + LATE share the math) ──────────────────────

def _predict_ft_scores(
    snap: Dict[str, Any],
    *,
    late_phase: bool,
    intensity: float,
    top_n: int = 3,
    max_goals_remaining: int = DEFAULT_MAX_GOALS_REMAINING,
) -> Dict[str, Any]:
    """Enumerate FT scoreline probabilities + return ranked top-N."""
    minute = int(snap.get("minute") or 0)
    sh = int(snap.get("score_home") or 0)
    sa = int(snap.get("score_away") or 0)
    home_stats = snap.get("home") or {}
    away_stats = snap.get("away") or {}

    lam_h = _lambda_remaining(home_stats, minute,
                              intensity=intensity, late_phase=late_phase)
    lam_a = _lambda_remaining(away_stats, minute,
                              intensity=intensity, late_phase=late_phase)

    score_probs: Dict[Tuple[int, int], float] = {}
    bucket_probs = {"no_more": 0.0, "one_more": 0.0, "two_plus_more": 0.0}
    for dh in range(0, max_goals_remaining + 1):
        for da in range(0, max_goals_remaining + 1):
            p = _poisson_pmf(dh, lam_h) * _poisson_pmf(da, lam_a)
            ft = (sh + dh, sa + da)
            score_probs[ft] = score_probs.get(ft, 0.0) + p
            total_more = dh + da
            if total_more == 0:
                bucket_probs["no_more"] += p
            elif total_more == 1:
                bucket_probs["one_more"] += p
            else:
                bucket_probs["two_plus_more"] += p

    total = sum(score_probs.values()) or 1.0
    for k in score_probs:
        score_probs[k] /= total
    bsum = sum(bucket_probs.values()) or 1.0
    for k in bucket_probs:
        bucket_probs[k] /= bsum

    ranked = sorted(score_probs.items(), key=lambda kv: -kv[1])[:top_n]
    top_scores = [{
        "score": f"{ft[0]}-{ft[1]}",
        "home_goals": ft[0],
        "away_goals": ft[1],
        "probability_pct": round(p * 100.0, 1),
    } for ft, p in ranked]

    top_prob = ranked[0][1] if ranked else 0.0
    range_prob = sum(p for _, p in ranked[:2]) if len(ranked) >= 2 else top_prob
    return {
        "lam_h": lam_h, "lam_a": lam_a,
        "top_scores": top_scores,
        "top_prob": top_prob,
        "range_prob": range_prob,
        "bucket_probs": bucket_probs,
    }


# ── Phase predictors ────────────────────────────────────────────────────

def _priors_summary(home_stats: Dict[str, Any], away_stats: Dict[str, Any]) -> Dict[str, Any]:
    """Compact priors block for the engine output — surfaces venue
    form + H2H + recent-form score so the UI / scouting note can show
    why the prediction is what it is.
    """
    def _one(stats: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "venue_role":          stats.get("venue_role"),
            "venue_for_avg":       stats.get("venue_for_avg"),
            "venue_against_avg":   stats.get("venue_against_avg"),
            "prior_goals_per_min": float(stats.get("prior_goals_per_min") or 0.0),
            "form_score":          float(stats.get("form_score") or 50.0),
            "h2h_scoring_share":   float(stats.get("h2h_scoring_share") or 0.5),
            "h2h_played":          int(stats.get("h2h_played") or 0),
            "h2h_goals_for":       int(stats.get("h2h_goals_for") or 0),
        }
    return {"home": _one(home_stats), "away": _one(away_stats)}


def _early_payload(snap: Dict[str, Any], intensity: float) -> Dict[str, Any]:
    inner = _predict_ft_scores(snap, late_phase=False, intensity=intensity)
    sh = int(snap.get("score_home") or 0)
    sa = int(snap.get("score_away") or 0)
    lam_h, lam_a = inner["lam_h"], inner["lam_a"]
    next_owner = (
        "home" if lam_h > lam_a * 1.15
        else "away" if lam_a > lam_h * 1.15
        else "none"
    )
    top_prob = inner["top_prob"]
    confidence_pct = round(top_prob * 100.0, 1)
    return {
        "phase": "EARLY",
        "phase_label": "Live · early read",
        "minute": int(snap.get("minute") or 0),
        "current_score": f"{sh}-{sa}",
        "exact_scores": inner["top_scores"],
        "score_range": {
            "scores": [s["score"] for s in inner["top_scores"][:2]],
            "combined_probability_pct": round(inner["range_prob"] * 100.0, 1),
        },
        "final_bucket": {
            "no_more_goals_pct":     round(inner["bucket_probs"]["no_more"]      * 100.0, 1),
            "exactly_one_more_pct":  round(inner["bucket_probs"]["one_more"]     * 100.0, 1),
            "two_plus_more_pct":     round(inner["bucket_probs"]["two_plus_more"] * 100.0, 1),
        },
        "lambda_remaining_home": round(lam_h, 3),
        "lambda_remaining_away": round(lam_a, 3),
        "lambda_remaining_total": round(lam_h + lam_a, 3),
        "next_goal_owner": next_owner,
        "intensity_multiplier": 1.0,
        "confidence_pct": confidence_pct,
        "is_gold": confidence_pct >= GOLD_CONFIDENCE_FLOOR,
        "tier": _tier_for(confidence_pct),
        # No additional-goal lock at EARLY phase — leave it null so the
        # UI knows not to show that strip.
        "additional_goal": None,
        "halftime_insight": None,
    }


def _halftime_payload(snap: Dict[str, Any], intensity: float) -> Dict[str, Any]:
    """Build the HALFTIME-phase payload.  Explicitly NO FT score.

    Returns next-goal owner for 2nd half, expected 2H goals per side,
    SOT/DA/big-chance pressure split, plus a one-line scouting note
    grounded in the Finland late-intensity reputation.
    """
    minute = 45  # canonical HT minute regardless of `elapsed` quirks
    sh = int(snap.get("score_home") or 0)
    sa = int(snap.get("score_away") or 0)
    home_stats = snap.get("home") or {}
    away_stats = snap.get("away") or {}

    # Expected 2H goals per side — full-half model (45 minutes left).
    h2_snap = {**snap, "minute": minute, "score_home": sh, "score_away": sa}
    inner = _predict_ft_scores(h2_snap, late_phase=False, intensity=intensity)
    lam_h, lam_a = inner["lam_h"], inner["lam_a"]
    total = lam_h + lam_a

    # SOT-pressure based next-goal split (independent from λ).
    p_home = _sot_pressure(home_stats)
    p_away = _sot_pressure(away_stats)
    psum = p_home + p_away
    if psum > 0:
        share_home = p_home / psum
    else:
        # Fall back to λ split when neither side recorded SOT yet.
        share_home = lam_h / max(lam_h + lam_a, 0.001)
    share_away = 1.0 - share_home

    if abs(share_home - 0.5) < 0.06:
        next_owner = "none"
    elif share_home > share_away:
        next_owner = "home"
    else:
        next_owner = "away"

    # Bucket: probability of ≥1 more goal in the full second half.
    p_no_more = math.exp(-(lam_h + lam_a))
    p_any_more = 1.0 - p_no_more

    # Confidence here means: how confident we are about the next-goal
    # OWNER call (NOT the FT scoreline).  Blend SOT margin with λ margin.
    margin = abs(share_home - 0.5) * 2.0       # 0..1
    lam_margin = abs(lam_h - lam_a) / max(lam_h + lam_a, 0.001)
    next_goal_conf = round(min(95.0, 50.0 + 40.0 * margin + 10.0 * lam_margin), 1)

    # Plain-English scouting note.
    home_sot = int(home_stats.get("shots_on_target") or 0)
    away_sot = int(away_stats.get("shots_on_target") or 0)
    home_da = int(home_stats.get("dangerous_attacks") or 0)
    away_da = int(away_stats.get("dangerous_attacks") or 0)
    note_lines: List[str] = []
    note_lines.append(
        f"H1 closed {sh}-{sa}; expected 2H goals ≈ {round(total, 2)}"
        f" ({round(lam_h, 2)} home / {round(lam_a, 2)} away)."
    )
    if next_owner != "none":
        favoured = "home" if next_owner == "home" else "away"
        note_lines.append(
            f"Next-goal pressure tilts {favoured}: SOT {home_sot} vs {away_sot},"
            f" DA {home_da} vs {away_da}."
        )
    else:
        note_lines.append(
            f"Balanced pressure (SOT {home_sot}-{away_sot}, DA {home_da}-{away_da})"
            f" — no clear next-goal favourite."
        )
    if intensity >= 1.20:
        note_lines.append(
            f"Finnish-league late-15' intensity ×{intensity:.2f} priced in"
            f" — watch the 75' lock-in for an additional-goal call."
        )

    return {
        "phase": "HALFTIME",
        "phase_label": "Halftime · 2H scouting",
        "minute": minute,
        "current_score": f"{sh}-{sa}",
        "exact_scores": None,           # explicitly no FT score at HT
        "score_range": None,
        "final_bucket": None,
        "lambda_remaining_home": round(lam_h, 3),
        "lambda_remaining_away": round(lam_a, 3),
        "lambda_remaining_total": round(lam_h + lam_a, 3),
        "next_goal_owner": next_owner,
        "intensity_multiplier": round(intensity, 3),
        # confidence here = next-goal-owner confidence
        "confidence_pct": next_goal_conf,
        "is_gold": False,               # never gold at HT — by design
        "tier": "AT HALFTIME",
        "additional_goal": None,
        "halftime_insight": {
            "expected_2h_goals_total": round(total, 2),
            "expected_2h_goals_home":  round(lam_h, 2),
            "expected_2h_goals_away":  round(lam_a, 2),
            "any_more_goal_pct":       round(p_any_more * 100.0, 1),
            "no_more_goal_pct":        round(p_no_more * 100.0, 1),
            "next_goal_share_home_pct": round(share_home * 100.0, 1),
            "next_goal_share_away_pct": round(share_away * 100.0, 1),
            "shots_on_target": {"home": home_sot, "away": away_sot},
            "dangerous_attacks": {"home": home_da, "away": away_da},
            "note": " ".join(note_lines),
        },
    }


def _late_payload(snap: Dict[str, Any], intensity: float) -> Dict[str, Any]:
    """Build the LATE-phase (≥75') payload with additional-goal lock and
    intensity-boosted FT projection.
    """
    minute = int(snap.get("minute") or 0)
    sh = int(snap.get("score_home") or 0)
    sa = int(snap.get("score_away") or 0)
    home_stats = snap.get("home") or {}
    away_stats = snap.get("away") or {}

    inner = _predict_ft_scores(snap, late_phase=True, intensity=intensity)
    lam_h, lam_a = inner["lam_h"], inner["lam_a"]
    bucket = inner["bucket_probs"]

    p_no_more = bucket["no_more"]
    p_additional = 1.0 - p_no_more

    # Projected FT score = top exact scoreline.
    proj = inner["top_scores"][0]
    top_prob = inner["top_prob"]
    confidence_pct = round(top_prob * 100.0, 1)

    next_owner = (
        "home" if lam_h > lam_a * 1.15
        else "away" if lam_a > lam_h * 1.15
        else "none"
    )

    # Plain-English scouting note for LATE.
    sot_h = int(home_stats.get("shots_on_target") or 0)
    sot_a = int(away_stats.get("shots_on_target") or 0)
    minutes_left = max(90 - minute, 0)
    note_lines: List[str] = []
    note_lines.append(
        f"{minutes_left}' left at {sh}-{sa} · additional-goal probability"
        f" {round(p_additional * 100.0, 1)}%"
        f" (intensity ×{intensity:.2f})."
    )
    if next_owner != "none":
        note_lines.append(
            f"Pressure favours {next_owner} (SOT {sot_h}-{sot_a},"
            f" λ {round(lam_h, 2)} vs {round(lam_a, 2)})."
        )
    note_lines.append(
        f"Projected FT {proj['score']} @ {proj['probability_pct']}% "
        f"(top-2 range {round(inner['range_prob'] * 100.0, 1)}%)."
    )

    return {
        "phase": "LATE",
        "phase_label": f"Late-game lock · {minute}'",
        "minute": minute,
        "current_score": f"{sh}-{sa}",
        "exact_scores": inner["top_scores"],
        "score_range": {
            "scores": [s["score"] for s in inner["top_scores"][:2]],
            "combined_probability_pct": round(inner["range_prob"] * 100.0, 1),
        },
        "final_bucket": {
            "no_more_goals_pct":     round(bucket["no_more"]      * 100.0, 1),
            "exactly_one_more_pct":  round(bucket["one_more"]     * 100.0, 1),
            "two_plus_more_pct":     round(bucket["two_plus_more"] * 100.0, 1),
        },
        "lambda_remaining_home": round(lam_h, 3),
        "lambda_remaining_away": round(lam_a, 3),
        "lambda_remaining_total": round(lam_h + lam_a, 3),
        "next_goal_owner": next_owner,
        "intensity_multiplier": round(intensity, 3),
        "confidence_pct": confidence_pct,
        "is_gold": confidence_pct >= GOLD_CONFIDENCE_FLOOR,
        "tier": _tier_for(confidence_pct),
        "additional_goal": {
            "probability_pct":          round(p_additional * 100.0, 1),
            "no_additional_pct":        round(p_no_more * 100.0, 1),
            "projected_ft_score":       proj["score"],
            "projected_ft_probability_pct": proj["probability_pct"],
            "shots_on_target":          {"home": sot_h, "away": sot_a},
            "note":                     " ".join(note_lines),
        },
        "halftime_insight": None,
    }


def _tier_for(confidence_pct: float) -> str:
    if confidence_pct >= 85:
        return "A+ GOLD"
    if confidence_pct >= 75:
        return "A GOLD"
    if confidence_pct >= GOLD_CONFIDENCE_FLOOR:
        return "B GOLD"
    return "WATCH"


# ── Public entry points ─────────────────────────────────────────────────

def _pregate_payload(snap: Dict[str, Any], intensity: float) -> Dict[str, Any]:
    """Minimal payload for very-early matches (minute < 15).

    No prediction yet — the engine needs ≥ 15' of in-play signal to be
    useful — but we still publish the card so the user sees the fixture
    is live and being tracked.  Mirrors the shape of the other phases.
    """
    sh = int(snap.get("score_home") or 0)
    sa = int(snap.get("score_away") or 0)
    minute = int(snap.get("minute") or 0)
    home_stats = snap.get("home") or {}
    away_stats = snap.get("away") or {}
    sot_h = int(home_stats.get("shots_on_target") or 0)
    sot_a = int(away_stats.get("shots_on_target") or 0)
    da_h = int(home_stats.get("dangerous_attacks") or 0)
    da_a = int(away_stats.get("dangerous_attacks") or 0)
    note = (
        f"Match underway at minute {minute} · {sh}-{sa}.  "
        f"Engine activates from minute 15 — current SOT {sot_h}-{sot_a}, "
        f"DA {da_h}-{da_a}."
    )
    return {
        "phase": "PRE_GATE",
        "phase_label": "Live · signal stabilising",
        "minute": minute,
        "current_score": f"{sh}-{sa}",
        "exact_scores": None,
        "score_range": None,
        "final_bucket": None,
        "lambda_remaining_home": 0.0,
        "lambda_remaining_away": 0.0,
        "lambda_remaining_total": 0.0,
        "next_goal_owner": "none",
        "intensity_multiplier": round(intensity, 3),
        "confidence_pct": 0.0,
        "is_gold": False,
        "tier": "PRE-GATE",
        "additional_goal": None,
        "halftime_insight": None,
        "pregate_insight": {
            "shots_on_target": {"home": sot_h, "away": sot_a},
            "dangerous_attacks": {"home": da_h, "away": da_a},
            "note": note,
        },
    }


def predict_exact_score(snap: Dict[str, Any], *,
                        top_n: int = 3,
                        max_goals_remaining: int = DEFAULT_MAX_GOALS_REMAINING,
                        force_finland: bool = False,
                        country_slug: str = "finland",
                        ) -> Optional[Dict[str, Any]]:
    """Phase-aware live prediction.

    Returns ``None`` only when the match is already over (FT/AET/PEN /
    minute ≥ 95).  PRE_GATE matches (minute < 15) return a minimal
    "signal stabilising" payload when ``force_finland=True`` (the
    Gold country feed always surfaces them); otherwise return None for
    backward-compatibility with other engines.

    Iter 238 — ``country_slug`` selects the late-intensity table to
    use (``"finland"`` / ``"sweden"`` / ``"norway"``).  Existing
    callers that don't pass it keep the original Finland behaviour.
    """
    phase = _phase_for(snap)
    if phase == "FULL":
        return None
    intensity = _country_intensity_multiplier(snap.get("league"), country_slug)
    if phase == "PRE_GATE":
        if force_finland:
            return _pregate_payload(snap, intensity)
        return None
    if phase == "HALFTIME":
        return _halftime_payload(snap, intensity)
    if phase == "LATE":
        return _late_payload(snap, intensity)
    return _early_payload(snap, intensity)


# ── Country helpers ─────────────────────────────────────────────────────

def is_country_fixture(snap_or_row: Dict[str, Any], country_slug: str) -> bool:
    """Generic country detector used by Sweden / Norway feeds.  Falls
    back to a league-name-marker scan when the API's `country` field
    is missing or wrong.
    """
    league = (
        snap_or_row.get("league")
        or (snap_or_row.get("fixture") or {}).get("league")
        or {}
    )
    country = (league.get("country") or "").strip().lower()
    if country == country_slug:
        return True
    markers = COUNTRY_LEAGUE_MARKERS.get(country_slug) or ()
    if not markers:
        return False
    name = (league.get("name") or "").lower()
    return any(m in name for m in markers)


def is_finland_fixture(snap_or_row: Dict[str, Any]) -> bool:
    """True iff this fixture is from a Finland league.

    Accepts either a raw API-Sports fixture or a persisted
    ``live_next_goal_last`` row.
    """
    league = (
        snap_or_row.get("league")
        or (snap_or_row.get("fixture") or {}).get("league")
        or {}
    )
    country = (league.get("country") or "").strip().lower()
    if country == "finland":
        return True
    name = (league.get("name") or "").lower()
    return any(marker in name for marker in (
        # Men's senior pyramid
        "veikkausliiga",
        "ykkösliiga", "ykkonen", "ykkönen", "ykkosliiga",
        "kakkonen", "kolmonen", "nelonen", "vitonen",
        # Cup
        "suomen cup", "suomi cup", "finnish league cup",
        # Women's
        "kansallinen liiga", "naisten liiga", "naisten ykkönen", "naisten ykkonen",
        # Youth
        "sm-sarja", "u17 sm", "u19 sm", "u20 sm",
        "finland u17", "finland u19", "finland u20",
        # Defensive — providers sometimes prefix with "finnish"
        "finnish veikkausliiga", "finnish ykkonen", "finnish ykkönen",
        "finnish kakkonen", "finnish kolmonen",
    ))


def is_sweden_fixture(snap_or_row: Dict[str, Any]) -> bool:
    return is_country_fixture(snap_or_row, "sweden")


def is_norway_fixture(snap_or_row: Dict[str, Any]) -> bool:
    return is_country_fixture(snap_or_row, "norway")


def annotate_gold_country(row: Dict[str, Any], country_slug: str) -> Optional[Dict[str, Any]]:
    """Generic Gold-country annotator.  ``country_slug`` ∈ {"finland",
    "sweden", "norway"}.

    The output schema is identical to ``annotate_gold_finland`` — the
    React panel renders it the same regardless of country.
    """
    if country_slug == "finland":
        is_in_country = is_finland_fixture(row)
    else:
        is_in_country = is_country_fixture(row, country_slug)
    if not is_in_country:
        return None
    pred = predict_exact_score(row, force_finland=True, country_slug=country_slug)
    if pred is None:
        return None
    return {
        "fixture_id": row.get("fixture_id"),
        "minute": pred["minute"],
        # Iter 244 — pass through stoppage minute for the FE renderer.
        "minute_extra": row.get("minute_extra"),
        "status": row.get("status"),
        "league": row.get("league") or {},
        "home_team": row.get("home_team"),
        "away_team": row.get("away_team"),
        "home_logo": row.get("home_logo"),
        "away_logo": row.get("away_logo"),
        "current_score": pred["current_score"],
        "phase": pred["phase"],
        "phase_label": pred["phase_label"],
        "exact_scores": pred["exact_scores"],
        "score_range": pred["score_range"],
        "final_bucket": pred["final_bucket"],
        "next_goal_owner": pred["next_goal_owner"],
        "confidence_pct": pred["confidence_pct"],
        "is_gold": pred["is_gold"],
        "tier": pred["tier"],
        "intensity_multiplier": pred["intensity_multiplier"],
        "lambda_remaining_total": pred["lambda_remaining_total"],
        "lambda_remaining_home": pred["lambda_remaining_home"],
        "lambda_remaining_away": pred["lambda_remaining_away"],
        "additional_goal": pred["additional_goal"],
        "halftime_insight": pred["halftime_insight"],
        "pregate_insight": pred.get("pregate_insight"),
        "data_source": row.get("data_source"),
        "country": country_slug,
        "updated_at": (
            row.get("updated_at").isoformat()
            if hasattr(row.get("updated_at"), "isoformat")
            else row.get("updated_at")
        ),
    }


def annotate_gold_finland(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Back-compat shim — Finland-only entry point."""
    return annotate_gold_country(row, "finland")
