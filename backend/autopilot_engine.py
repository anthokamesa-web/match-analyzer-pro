"""Iter 89 — Daily Autopilot Engine
================================================================================

Purpose
-------
Scan TODAY's analysed Schedule, filter to Betway-eligible high-confidence picks,
compute fractional-Kelly stakes, and enqueue them through the existing Phase F
Auto-Bet state machine. Keep running throughout the day until the daily loss
stop is hit (or the master kill switch is flipped off).

Pure functions here (`kelly_stake`, `rank_candidates`, `select_next`) are easy
to pytest without Mongo / Playwright. I/O lives in `routes/autopilot_routes.py`.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from hidden_picks import is_hidden

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────
# Provider market_type → canonical autobet key + default side
# (used to filter and to derive canonical envelope)
# ─────────────────────────────────────────────────────────────
PROVIDER_MARKET_MAP: Dict[str, str] = {
    # Provider label (as shown in /api/schedule/day) → canonical taxonomy key
    "1X2": "FT_1X2",
    "1X2 Match Result": "FT_1X2",
    "Draw No Bet (DNB)": "FT_DNB",
    "Over/Under 2.5": "FT_OU_GOALS",
    "Over/Under 1.5": "FT_OU_GOALS",
    "Over/Under 3.5": "FT_OU_GOALS",
    "Both Teams to Score (BTTS)": "FT_BTTS",
    "BTTS": "FT_BTTS",
    "Double Chance": "FT_DOUBLE_CHANCE",
    # Half-time markets (off by default in DEFAULT_ALLOWED_MARKETS, must be
    # explicitly enabled by the user via POST /api/autopilot/config).
    "HT BTTS": "HT_BTTS",
    "HT O/U 0.5": "HT_OU_GOALS",
    "HT Over/Under 0.5": "HT_OU_GOALS",
}

# 2026-12-III — Side-aware UI label catalogue.
#
# BEFORE: the Autopilot market checklist stored one toggle per
# ``market_type`` (e.g. "HT BTTS" covered both Yes AND No).  That
# collapsed two directions with wildly different hit rates (HT BTTS
# Yes ~40% vs HT BTTS No ~64%) into a single toggle, so the user
# couldn't say "run HT BTTS No only".
#
# NOW: four markets split per-direction — the user can enable each
# side independently.  All other markets keep their single label.
#
# The split labels live in ``AUTOPILOT_MARKET_OPTIONS`` AND in the
# user's ``disabled_market_labels``.  ``rank_candidates`` resolves
# the (market_type, canonical_side) of each candidate back to its
# label via ``side_label_for`` before checking the disable set.
#
# Defaults (for a fresh user via ``DEFAULT_DISABLED_MARKET_LABELS``):
# HT BTTS Yes and HT Under 0.5 are OFF by default — historical hit
# rates for those two directions were below 50% on our data, so we
# don't want them on until the user opts in.
_SIDE_SPLIT_MARKETS: Dict[str, Dict[str, str]] = {
    # provider market_type → { canonical_side → split label }
    "Over/Under 2.5": {
        "over":  "Over 2.5 Goals",
        "under": "Under 2.5 Goals",
    },
    "Both Teams to Score (BTTS)": {
        "yes": "BTTS Yes",
        "no":  "BTTS No",
    },
    "BTTS": {
        "yes": "BTTS Yes",
        "no":  "BTTS No",
    },
    "HT BTTS": {
        "yes": "HT BTTS Yes",
        "no":  "HT BTTS No",
    },
    "HT O/U 0.5": {
        "over":  "HT Over 0.5",
        "under": "HT Under 0.5",
    },
    "HT Over/Under 0.5": {
        "over":  "HT Over 0.5",
        "under": "HT Under 0.5",
    },
}

# Fresh-user defaults: HT BTTS Yes and HT Under 0.5 start OFF.
DEFAULT_DISABLED_MARKET_LABELS: List[str] = ["HT BTTS Yes", "HT Under 0.5"]


def side_label_for(market_type: str, canonical_side: str) -> str:
    """Resolve the UI label that controls whether a candidate with
    (market_type, canonical_side) is allowed.

    For side-split markets returns the direction-specific label
    (e.g. "HT BTTS Yes").  For every other market returns the
    canonical display label (aliases collapsed).  Pure helper —
    safe to call from ``rank_candidates``.
    """
    split = _SIDE_SPLIT_MARKETS.get(market_type)
    if split:
        lbl = split.get((canonical_side or "").lower())
        if lbl:
            return lbl
    # Fall back to the canonical label (collapses "1X2" → "1X2
    # Match Result", "BTTS" → "Both Teams to Score (BTTS)",
    # "HT O/U 0.5" → "HT Over/Under 0.5" for non-split markets
    # that still carry those aliases).
    return _CANONICAL_LABEL_ALIASES.get(market_type, market_type)

# 2026-12 — Public market-options catalogue for the Autopilot UI.
# Built FROM ``PROVIDER_MARKET_MAP`` so the two never drift.
#
# Each entry is ``(canonical_label, canonical_key, group)``.  Aliases
# in PROVIDER_MARKET_MAP ("1X2" ↔ "1X2 Match Result", "BTTS" ↔ "Both
# Teams to Score (BTTS)", "HT O/U 0.5" ↔ "HT Over/Under 0.5") collapse
# onto a single row — the longer / canonical spelling wins.
#
# The frontend renders checkboxes against these labels; the labels
# are what the user sees on Schedule and what we store in
# ``disabled_market_labels``.  Checking a box REMOVES the label from
# that list; unchecking adds it.  Market filtering in
# ``rank_candidates`` matches on label (not canonical key) so OU 1.5
# and OU 2.5 can be toggled independently even though both canonicalise
# to FT_OU_GOALS.
_CANONICAL_LABEL_ALIASES: Dict[str, str] = {
    # alias label  →  canonical display label
    "1X2": "1X2 Match Result",
    "BTTS": "Both Teams to Score (BTTS)",
    "HT O/U 0.5": "HT Over/Under 0.5",
}


def _market_group(canonical_key: str, label: str) -> str:
    """Pure helper — groups the options strictly by canonical key +
    label pattern, not by provider wording.  Mirrors the UI's three
    sections (Full-time result markets / Goal lines / Half-time)."""
    if canonical_key.startswith("HT_"):
        return "half_time"
    if canonical_key in ("FT_OU_GOALS", "FT_BTTS"):
        return "goals"
    return "full_time"


def _build_market_options() -> List[Dict[str, str]]:
    seen: Dict[str, Dict[str, str]] = {}
    for provider_label, canon in PROVIDER_MARKET_MAP.items():
        # 2026-12-III — side-split markets contribute TWO labels each.
        # The original provider label never appears in the catalogue
        # for these; the user toggles the per-direction labels instead.
        if provider_label in _SIDE_SPLIT_MARKETS:
            for canonical_side, split_label in _SIDE_SPLIT_MARKETS[provider_label].items():
                if split_label in seen:
                    continue
                seen[split_label] = {
                    "label": split_label,
                    "canonical_key": canon,
                    "canonical_side": canonical_side,
                    "group": _market_group(canon, split_label),
                }
            continue
        display_label = _CANONICAL_LABEL_ALIASES.get(
            provider_label, provider_label,
        )
        if display_label in seen:
            continue
        seen[display_label] = {
            "label": display_label,
            "canonical_key": canon,
            "canonical_side": None,
            "group": _market_group(canon, display_label),
        }
    # Stable deterministic order: Full-time → Goals → HT; then alpha.
    _group_order = {"full_time": 0, "goals": 1, "half_time": 2}
    return sorted(
        seen.values(),
        key=lambda o: (_group_order.get(o["group"], 9), o["label"]),
    )


AUTOPILOT_MARKET_OPTIONS: List[Dict[str, str]] = _build_market_options()


# Exposed for route-side validation so an incoming
# ``disabled_market_labels`` entry has to be one of the known labels.
AUTOPILOT_MARKET_LABELS: Set[str] = {o["label"] for o in AUTOPILOT_MARKET_OPTIONS}

# Fallback odds estimates per (canonical_key, prediction keyword) when the
# schedule markets don't carry live odds. These are intentionally mid-range —
# the real Playwright worker still reads the actual Betway slip; this is only
# used for the engine's risk-gate pre-check and for Kelly sizing.
_DEFAULT_ODDS_TABLE: Dict[Tuple[str, str], float] = {
    ("FT_1X2", "home"): 2.10,
    ("FT_1X2", "away"): 3.40,
    ("FT_1X2", "draw"): 3.30,
    ("FT_DNB", "home"): 1.30,
    ("FT_DNB", "away"): 2.70,
    ("FT_OU_GOALS", "over"): 1.90,
    ("FT_OU_GOALS", "under"): 1.95,
    ("FT_BTTS", "yes"): 1.75,
    ("FT_BTTS", "no"): 2.00,
    ("FT_DOUBLE_CHANCE", "1x"): 1.28,
    ("FT_DOUBLE_CHANCE", "12"): 1.30,
    ("FT_DOUBLE_CHANCE", "x2"): 1.55,
    # Half-time markets (conservative mid-market estimates for Kelly sizing;
    # real odds are always re-read from the Betway slip before placement).
    ("HT_BTTS", "yes"): 2.60,
    ("HT_BTTS", "no"): 1.45,
    ("HT_OU_GOALS", "over"): 1.70,
    ("HT_OU_GOALS", "under"): 2.00,
}

# Provider "prediction" text → canonical side alias normaliser. Keep it
# forgiving — the auto-bet engine's canonical resolver also normalises,
# but we need to pick a short pick label to pass through.
def normalize_pick(canonical_key: str, prediction: str) -> Optional[Tuple[str, str]]:
    """Return (short_pick_label, canonical_side) or None if unrecognised."""
    if not prediction:
        return None
    p = prediction.strip().lower()
    if canonical_key == "FT_1X2":
        if "home" in p:   return ("Home", "home")
        if "away" in p:   return ("Away", "away")
        if "draw" in p:   return ("Draw", "draw")
    if canonical_key == "FT_DNB":
        if "home" in p:   return ("Home", "home")
        if "away" in p:   return ("Away", "away")
    if canonical_key == "FT_OU_GOALS":
        if "over"  in p:  return ("Over",  "over")
        if "under" in p:  return ("Under", "under")
    if canonical_key == "FT_BTTS":
        if "yes" in p:    return ("Yes", "yes")
        if "no"  in p:    return ("No",  "no")
    if canonical_key == "FT_DOUBLE_CHANCE":
        if "home or draw" in p or "home win or draw" in p or p == "1x":
            return ("1X", "1x")
        if "draw or away" in p or "draw or away win" in p or p == "x2":
            return ("X2", "x2")
        if "home or away" in p or p == "12":
            return ("12", "12")
    if canonical_key == "HT_BTTS":
        if "yes" in p:    return ("Yes", "yes")
        if "no"  in p:    return ("No",  "no")
    if canonical_key == "HT_OU_GOALS":
        if "over"  in p:  return ("Over",  "over")
        if "under" in p:  return ("Under", "under")
    return None


def estimate_odds(canonical_key: str, canonical_side: str) -> float:
    """Return a conservative mid-market odds estimate. Returns 1.9 as a
    safe default if the key isn't in the table."""
    return _DEFAULT_ODDS_TABLE.get((canonical_key, canonical_side), 1.90)


# ─────────────────────────────────────────────────────────────
# Config dataclass
# ─────────────────────────────────────────────────────────────
# AVAILABLE = full menu the UI / API exposes as toggleable choices.
# Fresh-user defaults: ALL canonical keys start allowed, and the
# user-facing label checklist controls which specific labels run
# (DEFAULT_DISABLED_MARKET_LABELS turns off HT BTTS Yes + HT
# Under 0.5 only).  DEFAULT_ALLOWED_MARKETS is kept only as a
# last-ditch fallback when ``allowed_markets`` is explicitly
# cleared by a legacy caller — never on a fresh install.
DEFAULT_ALLOWED_MARKETS = [
    "FT_1X2", "FT_OU_GOALS", "FT_BTTS", "FT_DNB", "FT_DOUBLE_CHANCE",
    # 2026-12-III — HT markets now on by default; opt-out via
    # ``disabled_market_labels`` instead of the canonical allow-list
    # so the "Autopilot never shows HT picks" regression stays fixed.
    "HT_BTTS", "HT_OU_GOALS",
]
AVAILABLE_AUTOPILOT_MARKETS = [
    "FT_1X2",
    "FT_OU_GOALS",
    "FT_BTTS",
    "FT_DNB",
    "FT_DOUBLE_CHANCE",
    "HT_BTTS",
    "HT_OU_GOALS",
]


def recompute_allowed_markets(disabled_labels: Optional[List[str]]) -> List[str]:
    """Derive the canonical ``allowed_markets`` list from
    ``disabled_market_labels``.

    Rule: a canonical key is INCLUDED unless EVERY label mapping to
    it is in ``disabled_labels``.  Two labels sharing a canonical
    key (e.g. "Over/Under 1.5" + "Over 2.5 Goals" both → FT_OU_GOALS)
    cannot be removed by disabling only one of them — the canonical
    key stays live, label-filtering in ``rank_candidates`` handles
    the per-label skip.

    Pure.  Used by the ``/autopilot/config`` save path AND by the
    startup migration that patches existing records.
    """
    disabled = set(disabled_labels or [])
    # Build canonical_key → set of labels that point at it.
    canon_to_labels: Dict[str, Set[str]] = {}
    for opt in AUTOPILOT_MARKET_OPTIONS:
        canon_to_labels.setdefault(opt["canonical_key"], set()).add(opt["label"])
    out: List[str] = []
    for canon in AVAILABLE_AUTOPILOT_MARKETS:
        lbls = canon_to_labels.get(canon, set())
        if not lbls:
            # Canonical key with no label representation (shouldn't
            # happen with the current catalogue, but be forgiving).
            out.append(canon)
            continue
        if lbls - disabled:
            # At least one label for this canonical key is enabled.
            out.append(canon)
    return out

@dataclass
class AutopilotConfig:
    """User-tunable settings for the daily autopilot."""
    enabled: bool = False
    min_confidence: float = 70.0            # 0-100 — user chose 70
    kelly_fraction: float = 0.10            # fractional Kelly (0.1 = 10% Kelly)
    bankroll: float = 100.0                 # notional bankroll for Kelly sizing
    min_stake: float = 1.0
    max_stake: float = 10.0                 # ceiling per bet (mirrors auto-bet)
    daily_profit_target: float = 0.0        # 0 = disabled (run until loss-stop)
    daily_loss_stop: float = 200.0          # mirrors auto-bet
    max_bets_per_day: int = 50              # hard ceiling
    scan_interval_minutes: int = 15         # spacing between placements
    allowed_markets: List[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_MARKETS))
    # 2026-12 — user-facing per-LABEL market toggles (e.g. turn off
    # "Over/Under 1.5" without affecting "Over/Under 2.5").  Filtered
    # in ``rank_candidates`` AFTER the canonical allowed_markets check,
    # so disabling a label never widens eligibility, only narrows it.
    # 2026-12-III — HT BTTS Yes and HT Under 0.5 default to OFF (see
    # ``DEFAULT_DISABLED_MARKET_LABELS``); users opt in explicitly.
    disabled_market_labels: List[str] = field(
        default_factory=lambda: list(DEFAULT_DISABLED_MARKET_LABELS)
    )
    kickoff_min_minutes_ahead: int = 15     # don't bet matches that already kicked off
    kickoff_max_hours_ahead: int = 20       # same-day only
    only_betway_eligible_leagues: bool = True
    exclude_high_risk: bool = True          # drop markets with risk_level=High
    include_live_fixtures: bool = False     # Iter 90 — also scan in-play matches
    live_min_minute: int = 1                # earliest minute of live match we'll bet on
    live_max_minute: int = 75               # latest (don't bet too late in-play)
    # Iter 242 — Optional parlay mode. OFF by default. When ON each tick
    # picks `parlay_legs` top candidates from DIFFERENT matches, submits
    # them as ONE slip via run_betway_parlay (require_all_legs=True), and
    # counts the slip as a single bet toward daily caps.
    parlay_mode_enabled: bool = False
    parlay_legs: int = 3                    # 2..4 — MINIMUM legs on the slip
    parlay_stake: float = 1.0               # one stake for the whole slip
    # 2026-11 (grow-till-target parlay) — grow the slip leg-by-leg
    # until the running combined odds (product of each accepted leg's
    # price) is AT LEAST ``parlay_target_odds``.  Once the target is
    # reached the slip stops growing (even if more candidates are
    # available).  ``parlay_max_odds`` is an upper safety cap: if the
    # running combined ever strictly exceeds it, we reject the tick
    # rather than place a dangerously-long-shot slip.  The hard cap
    # on leg count is fixed at 8 to limit risk regardless of target.
    parlay_target_odds: Optional[float] = 2.0   # None = no minimum
    parlay_max_odds: float = 100.0
    # Fixed leg count: build exactly ``parlay_legs`` legs and ignore the target odds.
    parlay_fixed_legs: bool = False

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "AutopilotConfig":
        if not d:
            return cls()
        return cls(
            enabled=bool(d.get("enabled", False)),
            min_confidence=float(d.get("min_confidence", 70.0)),
            kelly_fraction=float(d.get("kelly_fraction", 0.10)),
            bankroll=float(d.get("bankroll", 100.0)),
            min_stake=float(d.get("min_stake", 1.0)),
            max_stake=float(d.get("max_stake", 10.0)),
            daily_profit_target=float(d.get("daily_profit_target", 0.0)),
            daily_loss_stop=float(d.get("daily_loss_stop", 200.0)),
            max_bets_per_day=int(d.get("max_bets_per_day", 50)),
            scan_interval_minutes=int(d.get("scan_interval_minutes", 15)),
            allowed_markets=list(d.get("allowed_markets") or DEFAULT_ALLOWED_MARKETS),
            disabled_market_labels=list(
                d.get("disabled_market_labels")
                if d.get("disabled_market_labels") is not None
                else DEFAULT_DISABLED_MARKET_LABELS
            ),
            kickoff_min_minutes_ahead=int(d.get("kickoff_min_minutes_ahead", 15)),
            kickoff_max_hours_ahead=int(d.get("kickoff_max_hours_ahead", 20)),
            only_betway_eligible_leagues=bool(d.get("only_betway_eligible_leagues", True)),
            exclude_high_risk=bool(d.get("exclude_high_risk", True)),
            include_live_fixtures=bool(d.get("include_live_fixtures", False)),
            live_min_minute=int(d.get("live_min_minute", 1)),
            live_max_minute=int(d.get("live_max_minute", 75)),
            parlay_mode_enabled=bool(d.get("parlay_mode_enabled", False)),
            parlay_legs=max(2, min(4, int(d.get("parlay_legs", 3)))),
            parlay_stake=float(d.get("parlay_stake", 1.0)),
            # 2026-11 (grow-till-target parlay) — clamped to sane ranges.
            parlay_target_odds=(
                None if d.get("parlay_target_odds", 2.0) in (None, "")
                else max(1.01, min(10000.0, float(d.get("parlay_target_odds", 2.0))))
            ),
            parlay_max_odds=max(1.01, min(10000.0, float(d.get("parlay_max_odds", 100.0)))),
            parlay_fixed_legs=bool(d.get("parlay_fixed_legs", False)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "min_confidence": self.min_confidence,
            "kelly_fraction": self.kelly_fraction,
            "bankroll": self.bankroll,
            "min_stake": self.min_stake,
            "max_stake": self.max_stake,
            "daily_profit_target": self.daily_profit_target,
            "daily_loss_stop": self.daily_loss_stop,
            "max_bets_per_day": self.max_bets_per_day,
            "scan_interval_minutes": self.scan_interval_minutes,
            "allowed_markets": list(self.allowed_markets),
            "disabled_market_labels": list(self.disabled_market_labels),
            "kickoff_min_minutes_ahead": self.kickoff_min_minutes_ahead,
            "kickoff_max_hours_ahead": self.kickoff_max_hours_ahead,
            "only_betway_eligible_leagues": self.only_betway_eligible_leagues,
            "exclude_high_risk": self.exclude_high_risk,
            "include_live_fixtures": self.include_live_fixtures,
            "live_min_minute": self.live_min_minute,
            "live_max_minute": self.live_max_minute,
            "parlay_mode_enabled": self.parlay_mode_enabled,
            "parlay_legs": self.parlay_legs,
            "parlay_stake": self.parlay_stake,
            "parlay_target_odds": self.parlay_target_odds,
            "parlay_max_odds": self.parlay_max_odds,
            "parlay_fixed_legs": self.parlay_fixed_legs,
        }


# ─────────────────────────────────────────────────────────────
# Kelly stake — PURE
# ─────────────────────────────────────────────────────────────
def kelly_stake(
    confidence_pct: float,
    odds: float,
    bankroll: float,
    kelly_fraction: float = 0.10,
    min_stake: float = 1.0,
    max_stake: float = 10.0,
) -> float:
    """Fractional Kelly stake.
        p = confidence/100 (probability of winning)
        b = odds - 1 (profit multiplier)
        f* = (b*p - q) / b  with q = 1-p
        stake = bankroll * f* * kelly_fraction

    Phase B2 — tightened input validation.  Returns ``0.0`` when any
    of the following holds, so the caller always treats 0 as SKIP:
        * confidence or odds is None / NaN / non-finite / out of range
        * bankroll, kelly_fraction, min_stake, max_stake is invalid
        * edge is non-positive
        * calculated stake is below the bookmaker minimum (Phase A7 —
          min_stake is an eligibility gate, never an upward bump)
    Clamps the upper side to ``max_stake`` only.
    """
    # Phase B2 — reject any non-finite input up front.
    for v in (confidence_pct, odds, bankroll, kelly_fraction, min_stake, max_stake):
        if v is None:
            # confidence/odds may legitimately be None at call sites;
            # bankroll/stake config SHOULD never be None.  Treating
            # them all as SKIP is the safe posture.
            return 0.0
        try:
            if not math.isfinite(float(v)):
                return 0.0
        except (TypeError, ValueError):
            return 0.0
    if float(confidence_pct) < 0.0 or float(confidence_pct) > 100.0:
        return 0.0
    if float(odds) <= 1.0:
        return 0.0
    if float(bankroll) <= 0.0 or float(kelly_fraction) <= 0.0:
        return 0.0
    if float(min_stake) < 0.0 or float(max_stake) <= 0.0:
        return 0.0
    if float(min_stake) > float(max_stake):
        return 0.0
    p = float(confidence_pct) / 100.0
    b = float(odds) - 1.0
    q = 1.0 - p
    f_star = (b * p - q) / b
    if f_star <= 0:
        return 0.0  # negative edge → skip
    raw = float(bankroll) * f_star * float(kelly_fraction)
    if raw < float(min_stake):
        # Phase A7 — bookmaker minimum is an eligibility gate, never an
        # upward adjustment to the Kelly recommendation.  Below the
        # floor we SKIP the bet.
        return 0.0
    return min(float(max_stake), round(raw, 2))


# ─────────────────────────────────────────────────────────────
# Candidate selection — PURE
# ─────────────────────────────────────────────────────────────
@dataclass
class Candidate:
    match_id: str
    home_team: str
    away_team: str
    league: str
    kickoff_iso: str
    market_type: str            # provider label e.g. "Both Teams to Score (BTTS)"
    prediction: str             # provider label e.g. "Yes - Both Teams Will Score"
    canonical_market_key: str   # e.g. "FT_BTTS"
    canonical_side: str         # e.g. "yes"
    pick_label: str             # short label passed to the auto-bet single API
    confidence: float
    risk_level: str
    estimated_odds: float
    stake: float                # Kelly-sized
    dedup_key: str
    score: float                # ranking score (higher is better)
    is_live: bool = False       # Iter 90 — true if fixture is currently in-play
    # Iter 244 — Country from the schedule's league metadata so the
    # Betway runner can disambiguate same-named leagues across
    # countries (e.g. "Serie A" in Brazil vs. Italy) and pick the
    # correct hardcoded path from `_COUNTRY_LEAGUE_URL_MAP`.
    country: str = ""
    # Phase C1 — expected value per $1 staked, computed against the
    # final (calibrated) probability and the available odds.  Positive
    # EV is the primary quality signal; the ranker score blends it
    # with confidence but no longer awards arbitrary live bonuses.
    expected_value_per_unit: float = 0.0
    # Phase D3 — structured decision log so every eligibility/ranking
    # outcome is reproducible from the Candidate alone.  Keys follow
    # the audit's schema example: raw_model_probability_pct,
    # calibrated_probability_pct, final_probability_pct,
    # bookmaker_odds, expected_value, historical_sample_size,
    # historical_hit_rate, eligibility_status, rejection_reasons,
    # selection_score.  Populated by ``rank_candidates``.
    evaluation_record: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "home_team": self.home_team,
            "away_team": self.away_team,
            "league": self.league,
            "kickoff_iso": self.kickoff_iso,
            "market_type": self.market_type,
            "prediction": self.prediction,
            "canonical_market_key": self.canonical_market_key,
            "canonical_side": self.canonical_side,
            "pick_label": self.pick_label,
            "confidence": self.confidence,
            "risk_level": self.risk_level,
            "estimated_odds": self.estimated_odds,
            "stake": self.stake,
            "dedup_key": self.dedup_key,
            "score": self.score,
            "is_live": self.is_live,
            "country": self.country,
            "expected_value_per_unit": self.expected_value_per_unit,
            "evaluation_record": self.evaluation_record,
        }


def _hours_ahead(kickoff_iso: str, now: Optional[datetime] = None) -> Optional[float]:
    if not kickoff_iso:
        return None
    try:
        d = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00"))
    except Exception:
        return None
    now = now or datetime.now(timezone.utc)
    return (d - now).total_seconds() / 3600.0


def rank_candidates(
    schedule_payload: Dict[str, Any],
    config: AutopilotConfig,
    now: Optional[datetime] = None,
    live_fixture_ids: Optional[set] = None,
    learning_state: Optional[Any] = None,
    history_stats: Optional[Dict[Tuple[str, str], Dict[str, Any]]] = None,
) -> List[Candidate]:
    """Walk a /api/schedule/day response and emit a RANKED list of
    Candidates that pass the autopilot filters. Highest score first.

    When `live_fixture_ids` is provided and `config.include_live_fixtures`
    is True, matches already in-play are still eligible — their
    kickoff-ahead gate is bypassed and the candidate is marked is_live.

    ``learning_state`` (2026-11): optional ``LearningState`` from
    ``autopilot_learning.get_learning_state`` — when enabled, adjusts
    each candidate's score by the user's own historical hit rate on
    the (league, country, market) pair, skips pairs that cross the
    auto-exclusion threshold, and enforces bucket-floor min_confidence.
    Pass ``None`` (default) to opt out — pure base-score behaviour.

    ``history_stats`` (2026-12-III): optional per-(market_type,
    canonical_side) historical performance preloaded from
    ``db.prediction_results.results[]``.  Shape::

        {("Over/Under 2.5", "over"): {"hit_rate_pct": 58.2,
                                        "sample_size": 412}, ...}

    When present, each candidate's ``evaluation_record`` is filled
    with ``historical_hit_rate_pct`` + ``historical_sample_size``
    and the ranker score is blended 70%/30% between confidence and
    historical hit rate.  Missing keys fall back to raw score.

    Pure — no I/O.
    """
    now = now or datetime.now(timezone.utc)
    live_fixture_ids = live_fixture_ids or set()
    disabled_labels = set(config.disabled_market_labels or [])
    history_stats = history_stats or {}
    out: List[Candidate] = []
    leagues = (schedule_payload or {}).get("leagues") or []
    for lg in leagues:
        if config.only_betway_eligible_leagues and not lg.get("betway_eligible"):
            continue
        league_name = lg.get("league_name") or lg.get("name") or ""
        league_country = lg.get("league_country") or lg.get("country") or ""
        for fx in lg.get("fixtures") or []:
            fid = fx.get("fixture_id")
            is_live = bool(fid and (fid in live_fixture_ids) and config.include_live_fixtures)
            # Pre-match: status must be NS/TBD; Live: whatever status fine
            if not is_live and fx.get("status") not in (None, "", "NS", "TBD"):
                continue
            ko = fx.get("kickoff_iso") or ""
            if not is_live:
                h = _hours_ahead(ko, now)
                if h is None:
                    continue
                if h < (config.kickoff_min_minutes_ahead / 60.0):
                    continue
                if h > config.kickoff_max_hours_ahead:
                    continue
            home = (fx.get("home_team") or {}).get("name") or ""
            away = (fx.get("away_team") or {}).get("name") or ""
            match_id = fx.get("match_id") or ""
            if not (home and away and match_id):
                continue
            for m in fx.get("markets") or []:
                mt = m.get("market_type") or ""
                canonical_key = PROVIDER_MARKET_MAP.get(mt)
                if not canonical_key or canonical_key not in config.allowed_markets:
                    continue
                prediction = m.get("prediction") or ""
                if is_hidden(mt, prediction):
                    continue
                tup = normalize_pick(canonical_key, prediction)
                if not tup:
                    continue
                pick_label, canonical_side = tup
                # 2026-12-III — side-aware label filter.  For OU 2.5,
                # BTTS and HT markets the toggle is per-direction
                # ("HT BTTS Yes" ≠ "HT BTTS No"); for all other
                # markets the label is the canonical display label.
                effective_label = side_label_for(mt, canonical_side)
                if effective_label in disabled_labels:
                    logger.debug(
                        "[autopilot-rank] market_disabled_by_user "
                        "match=%s label=%s side=%s",
                        match_id, effective_label, canonical_side,
                    )
                    continue
                conf = float(m.get("confidence") or 0.0)
                if conf < config.min_confidence:
                    continue
                risk = (m.get("risk_level") or "").strip()
                if config.exclude_high_risk and risk.lower() == "high":
                    continue
                raw_odds = m.get("odds")
                odds_from_provider = raw_odds is not None and float(raw_odds or 0.0) > 1.0
                odds = (
                    float(raw_odds)
                    if odds_from_provider
                    else estimate_odds(canonical_key, canonical_side)
                )
                stake = kelly_stake(
                    conf, odds, config.bankroll, config.kelly_fraction,
                    config.min_stake, config.max_stake,
                )
                if stake <= 0:
                    continue
                risk_bonus = 0.05 if risk.lower() == "low" else 0.0
                p = conf / 100.0
                b = max(0.001, odds - 1.0)
                # Phase C1 — expected value per $1 staked.
                # EV = b·p − (1 − p) = b·p + p − 1
                # Positive EV is the primary quality signal; we expose
                # it on the Candidate so downstream consumers (parlay
                # builders, UI, reports) can filter/rank by true EV
                # rather than by raw confidence alone.
                expected_value_per_unit = (b * p) - (1.0 - p)
                # 2026-12-III — only apply the EV-based edge bonus when
                # the odds came from the provider.  If we only have an
                # estimate, we have no basis for a bonus — a bonus
                # driven by an estimate is model-circular and
                # artificially inflates imaginary edges.
                edge_bonus = (
                    max(0.0, expected_value_per_unit) * 10.0
                    if odds_from_provider else 0.0
                )
                # 2026-12-III — historical-hit-rate blend.  Look up
                # the user's settled-prediction stats for this
                # (market_type, canonical_side) and blend the base
                # score with it (70% confidence / 30% hit rate),
                # weighted by sample size up to 50 legs.  With no
                # history for the pair this is a no-op.
                hist = history_stats.get((mt, canonical_side)) or {}
                hist_hit = hist.get("hit_rate_pct")
                hist_n = int(hist.get("sample_size") or 0)
                # Phase B6 — live-match status does NOT get an arbitrary
                # ranking boost.  Liveness is an eligibility signal,
                # never a quality signal.  If backtesting later proves
                # a live-specific adjustment improves out-of-sample
                # performance, this is the hook to re-enable it; until
                # then, no unsupported constant goes on the scoreline.
                base_score = conf * (1.0 + risk_bonus) + edge_bonus
                if hist_hit is not None and hist_n > 0:
                    # Weight: ramps from 0 to 0.30 as sample grows to 50.
                    weight = min(1.0, hist_n / 50.0) * 0.30
                    score = base_score * (1.0 - weight) + float(hist_hit) * weight
                else:
                    score = base_score
                dedup = f"{match_id}|{canonical_key}|{canonical_side}"
                cand = Candidate(
                    match_id=match_id,
                    home_team=home,
                    away_team=away,
                    league=league_name,
                    kickoff_iso=ko,
                    market_type=mt,
                    prediction=prediction,
                    canonical_market_key=canonical_key,
                    canonical_side=canonical_side,
                    pick_label=pick_label,
                    confidence=conf,
                    risk_level=risk,
                    estimated_odds=odds,
                    stake=stake,
                    dedup_key=dedup,
                    score=round(score, 4),
                    is_live=is_live,
                    country=league_country,
                    expected_value_per_unit=round(expected_value_per_unit, 4),
                    # Phase D3 — fully structured decision log so this
                    # candidate's acceptance can be reproduced from
                    # the record alone.  Rejected candidates don't
                    # reach this point so ``eligibility_status`` is
                    # always ``ACCEPTED`` here; the equivalent
                    # REJECTED record lives in audit logs attached
                    # upstream (e.g. shrink reasons, filter reasons).
                    evaluation_record={
                        "fixture_id": match_id,
                        "market_id": canonical_key,
                        "selection_side": canonical_side,
                        "raw_model_probability_pct": float(m.get("raw_model_probability_pct") or conf),
                        "calibrated_probability_pct": float(m.get("calibrated_probability_pct") or conf),
                        "final_probability_pct": conf,
                        "probability_source": m.get("probability_source") or "raw_model",
                        "bookmaker_odds": odds,
                        "bookmaker_odds_source": (
                            "provider" if odds_from_provider else "estimated"
                        ),
                        "expected_value": round(expected_value_per_unit, 4),
                        "historical_sample_size": (
                            hist_n if hist_n > 0
                            else int(m.get("historical_sample_size") or 0)
                        ),
                        "historical_hit_rate_pct": (
                            round(float(hist_hit), 2)
                            if hist_hit is not None
                            else m.get("historical_hit_rate_pct")
                        ),
                        "eligibility_status": "ACCEPTED",
                        "rejection_reasons": [],
                        "selection_score": round(score, 4),
                        "risk_level": risk,
                        "is_live": is_live,
                    },
                )
                # 2026-11 — self-learning rank adjustment.  No-op
                # when ``learning_state`` is None or disabled; when
                # applied, may drop the candidate entirely (hard
                # exclusion or bucket-floor veto).
                if learning_state is not None:
                    try:
                        from autopilot_learning import adjust_candidate_score
                        new_score, meta = adjust_candidate_score(
                            cand.score,
                            league=league_name, country=league_country,
                            market_label=mt, confidence=conf,
                            state=learning_state,
                        )
                        if new_score is None:
                            # Learning vetoed this candidate.  Record
                            # the reason on the audit trail for the
                            # drop and skip to the next market.
                            cand.evaluation_record["learning"] = meta
                            cand.evaluation_record["eligibility_status"] = "REJECTED"
                            cand.evaluation_record["rejection_reasons"] = [
                                meta.get("reason") or "learning_veto"
                            ]
                            # Don't append — candidate is removed.
                            continue
                        if meta.get("applied"):
                            cand.score = new_score
                            cand.evaluation_record["learning"] = meta
                            cand.evaluation_record["selection_score"] = new_score
                    except Exception:
                        # Learning is a soft-boost; never let it crash
                        # the picker.  The base score always stands.
                        pass
                out.append(cand)
    out.sort(key=lambda c: -c.score)
    return out


_TEAM_NORM_RE = re.compile(r"[^a-z0-9]+")


def _normalize_team(name: str) -> str:
    """Phase C7 — strip whitespace, punctuation, and FC/CF suffixes to
    normalise team names across providers.  "Manchester United FC" and
    "Manchester Utd" both collapse to a canonical slug so a duplicate
    fixture emitted by two providers can't slip through.
    """
    n = (name or "").strip().lower()
    n = _TEAM_NORM_RE.sub(" ", n)
    # Drop common suffixes / corporate noise.
    for suffix in (" fc", " cf", " sc", " ac", " u18", " u19", " u21", " u23", " ii", " b"):
        if n.endswith(suffix):
            n = n[: -len(suffix)]
    return " ".join(n.split())


def _kickoff_bucket(kickoff_iso: str) -> str:
    """Round the kickoff to the nearest 15-minute window so a provider
    emitting 15:00 and another emitting 15:05 for the same match still
    land in the same bucket.
    """
    from datetime import datetime, timezone
    if not kickoff_iso:
        return ""
    try:
        dt = datetime.fromisoformat(kickoff_iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        minutes_past_hour = dt.minute - (dt.minute % 15)
        return dt.strftime(f"%Y-%m-%dT%H:{minutes_past_hour:02d}Z")
    except Exception:
        return kickoff_iso.strip()


def _match_fingerprint(c: "Candidate") -> Tuple[str, str, str]:
    """Phase C7 — normalised (home, away, kickoff-bucket) tuple used
    to dedupe candidates across providers / id mismatches.  Two picks
    with the same normalised team names AND a kickoff that rounds to
    the same 15-minute window are the same fixture even if their
    ``match_id`` strings differ.
    """
    h = _normalize_team(c.home_team)
    a = _normalize_team(c.away_team)
    k = _kickoff_bucket(c.kickoff_iso or "")
    return (h, a, k)


def select_next(
    ranked: List[Candidate],
    already_used_dedup_keys: set,
    one_market_per_fixture: bool = True,
    already_used_fingerprints: Optional[set] = None,
) -> Optional[Candidate]:
    """Return the highest-ranked candidate not yet used.

    When `one_market_per_fixture` is True (default) we also skip candidates
    whose fixture already has a non-rejected bet queued for TODAY — reduces
    correlated exposure.

    ``already_used_fingerprints`` optionally receives a set of
    ``(home, away, kickoff)`` tuples (lower-cased) that must also be
    skipped, so one physical game can't be picked twice even when two
    providers emit different ``match_id`` strings for it.
    """
    used_matches = {k.split("|", 1)[0] for k in already_used_dedup_keys}
    fps = set(already_used_fingerprints or ())
    for c in ranked:
        if c.dedup_key in already_used_dedup_keys:
            continue
        if one_market_per_fixture and c.match_id in used_matches:
            continue
        if _match_fingerprint(c) in fps:
            continue
        return c
    return None


def select_top_n(
    ranked: List[Candidate],
    already_used_dedup_keys: set,
    n: int,
    already_used_fingerprints: Optional[set] = None,
) -> List[Candidate]:
    """Iter 242 — Pick the top ``n`` ranked candidates, each from a
    DIFFERENT match, that haven't already been queued today.  Returns an
    empty list when fewer than ``n`` eligible candidates exist (the
    autopilot parlay path must then skip the whole slip rather than
    submit a shorter one than requested).

    Two candidates are considered the same fixture when either their
    ``match_id`` matches OR their ``(home, away, kickoff)`` fingerprint
    matches — guards against the same physical game being picked twice
    because a second provider gave it a different id.
    """
    if n <= 0:
        return []
    used_matches = {k.split("|", 1)[0] for k in already_used_dedup_keys}
    picked: List[Candidate] = []
    seen_match_ids: set = set(used_matches)
    seen_fps: set = set(already_used_fingerprints or ())
    for c in ranked:
        if c.dedup_key in already_used_dedup_keys:
            continue
        if c.match_id in seen_match_ids:
            continue
        fp = _match_fingerprint(c)
        if fp in seen_fps:
            continue
        picked.append(c)
        seen_match_ids.add(c.match_id)
        seen_fps.add(fp)
        if len(picked) >= n:
            break
    return picked if len(picked) >= n else []


# ─────────────────────────────────────────────────────────────
# Day summary — PURE
# ─────────────────────────────────────────────────────────────
@dataclass
class DaySummary:
    bets_queued: int = 0
    bets_placed: int = 0
    bets_rejected: int = 0
    bets_failed: int = 0
    bets_settled_won: int = 0
    bets_settled_lost: int = 0
    bets_settled_void: int = 0
    total_staked: float = 0.0
    total_returned: float = 0.0
    realised_pnl: float = 0.0         # settled only
    daily_realised_loss: float = 0.0  # abs value of lost stakes


def summarise_day(bets_today: List[Dict[str, Any]]) -> DaySummary:
    s = DaySummary()
    for b in bets_today or []:
        state = (b.get("state") or "").lower()
        stake = float(b.get("stake") or 0)
        odds = float(b.get("odds") or 0)
        if state in ("queued", "validated", "placing", "placed", "settled"):
            s.bets_queued += 1
        if state == "placed":
            s.bets_placed += 1
        if state == "rejected":
            s.bets_rejected += 1
        if state == "failed":
            s.bets_failed += 1
        if state == "settled":
            verdict = ((b.get("settlement") or {}).get("verdict") or "").lower()
            payout = float((b.get("settlement") or {}).get("payout") or 0)
            s.total_staked += stake
            s.total_returned += payout
            if verdict == "won":
                s.bets_settled_won += 1
                s.realised_pnl += (payout - stake)
            elif verdict == "lost":
                s.bets_settled_lost += 1
                s.realised_pnl -= stake
                s.daily_realised_loss += stake
            elif verdict == "void":
                s.bets_settled_void += 1
    return s


# ─────────────────────────────────────────────────────────────
# Stop-condition evaluator — PURE
# ─────────────────────────────────────────────────────────────
def should_stop(
    config: AutopilotConfig, summary: DaySummary
) -> Tuple[bool, str]:
    """Return (stop?, reason)."""
    if not config.enabled:
        return True, "autopilot_disabled"
    if summary.daily_realised_loss >= config.daily_loss_stop:
        return True, f"daily_loss_stop reached ({summary.daily_realised_loss:.2f} ≥ {config.daily_loss_stop:.2f})"
    if config.daily_profit_target > 0 and summary.realised_pnl >= config.daily_profit_target:
        return True, f"daily_profit_target reached ({summary.realised_pnl:.2f} ≥ {config.daily_profit_target:.2f})"
    if summary.bets_queued >= config.max_bets_per_day:
        return True, f"max_bets_per_day reached ({summary.bets_queued}/{config.max_bets_per_day})"
    return False, ""
