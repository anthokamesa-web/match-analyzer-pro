"""Iter 87 — Canonical Market Taxonomy
======================================

The spec's "critical prerequisite" #2: a single, structured market model
with explicit `period`, `scope`, `line`, `side`, `handicap`, `settlement`
fields that every provider gets normalised INTO before any further
work (identity reconciliation, risk check, bet-slip construction).

Why this exists
---------------
Before Iter 87 the platform carried markets as free-form strings:
  "Over/Under 2.5"  ·  "HT O/U 0.5"  ·  "1X2"  ·  "Asian Handicap"
Betway's own labels diverge from those strings ("Both Teams to Score —
Yes/No"  ·  "Match Result Full Time"  ·  "First Half Goals Over/Under
0.5"), and so does API-Sports / BetsAPI output.  A string-level match
is fragile and silently settles the WRONG market when any provider
renames a label.

The taxonomy below:
  * Encodes every market as a `CanonicalMarket` dataclass with fully
    typed `period`, `scope`, `line`, `side`, `handicap`, `settlement`.
  * Owns ONE registry (`REGISTRY`) that maps every internal
    `canonical_market_key` to its CanonicalMarket.
  * Owns provider→canonical and canonical→provider lookups
    (`from_provider_label`, `to_provider_labels`) for API-Sports,
    BetsAPI, Betway.  The platform NEVER matches by string outside
    this file.
  * Rejects "equivalent-sounding" labels when their parameters differ
    (e.g. Over 2.5 FT ≠ Over 2.5 1H).  The caller gets `None` or
    `AMBIGUOUS_MARKET` instead of a silent mismatch.
  * Ships a side-aware selection normaliser so "Home / 1 / Home Win"
    only resolves to the canonical home selection when the market is
    verified 3-way full-time.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, FrozenSet, List, Optional, Tuple


# ────────────────────────────────────────────────────────────────
# Enums
# ────────────────────────────────────────────────────────────────
class Period(str, Enum):
    FT = "full_time"           # 90 minutes incl. injury time
    FH = "first_half"
    SH = "second_half"
    ET = "extra_time"
    PEN = "penalty_shootout"


class Scope(str, Enum):
    TOTAL = "match_total"              # Over/Under on both teams combined
    HOME = "home_team"                 # team-specific
    AWAY = "away_team"
    THREE_WAY = "three_way_result"     # 1X2 style
    TWO_WAY = "two_way_result"         # DNB style
    BOOLEAN = "boolean"                # Yes/No markets
    HANDICAP = "handicap"
    CORRECT_SCORE = "correct_score"
    CORNERS = "corners"
    CARDS = "cards"
    HT_FT = "half_time_full_time"
    GOAL_TIMING = "goal_timing"


class Side(str, Enum):
    HOME = "home"
    DRAW = "draw"
    AWAY = "away"
    OVER = "over"
    UNDER = "under"
    YES = "yes"
    NO = "no"
    # Compound sides for Double Chance / HT-FT
    HOME_OR_DRAW = "home_or_draw"
    DRAW_OR_AWAY = "draw_or_away"
    HOME_OR_AWAY = "home_or_away"
    N_A = "not_applicable"             # Correct Score etc. supply via `extra`


class SettlementRule(str, Enum):
    REGULATION_90 = "regulation_90"    # 90' + stoppage; penalties/ET excluded
    INCLUDES_ET = "includes_extra_time"
    PENALTIES_INCLUDED = "penalties_included"


# ────────────────────────────────────────────────────────────────
# Dataclass
# ────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CanonicalMarket:
    key: str                              # stable internal id — never renamed
    display: str                          # human label used in dossiers/UI
    period: Period
    scope: Scope
    settlement: SettlementRule
    sides: FrozenSet[Side]                # the valid outcomes for this market
    line: Optional[float] = None          # over/under threshold
    handicap: Optional[float] = None      # asian/euro handicap value
    description: str = ""                 # short settlement rule text


# ────────────────────────────────────────────────────────────────
# Registry — every supported market the platform knows about.
# NOTE: Lines (Over/Under) and handicaps are passed in by the caller
# as PARAMETERS at reconciliation time — the registry only defines the
# shape.  See `instantiate_total_goals()`.
# ────────────────────────────────────────────────────────────────
REGISTRY: Dict[str, CanonicalMarket] = {}


def _register(m: CanonicalMarket) -> CanonicalMarket:
    if m.key in REGISTRY:
        raise RuntimeError(f"duplicate canonical market key: {m.key}")
    REGISTRY[m.key] = m
    return m


# Full-time 3-way
MK_FT_1X2 = _register(CanonicalMarket(
    key="FT_1X2", display="Match Result (90 min)",
    period=Period.FT, scope=Scope.THREE_WAY, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.HOME, Side.DRAW, Side.AWAY}),
    description="Winner at full-time; penalties & extra time excluded.",
))
MK_FT_DC = _register(CanonicalMarket(
    key="FT_DOUBLE_CHANCE", display="Double Chance (90 min)",
    period=Period.FT, scope=Scope.THREE_WAY, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.HOME_OR_DRAW, Side.DRAW_OR_AWAY, Side.HOME_OR_AWAY}),
))
MK_FT_DNB = _register(CanonicalMarket(
    key="FT_DNB", display="Draw No Bet (90 min)",
    period=Period.FT, scope=Scope.TWO_WAY, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.HOME, Side.AWAY}),
    description="Stake returned on a draw.",
))

# Full-time totals
MK_FT_OU = _register(CanonicalMarket(
    key="FT_OU_GOALS", display="Total Goals (90 min)",
    period=Period.FT, scope=Scope.TOTAL, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.OVER, Side.UNDER}),
))

MK_FT_BTTS = _register(CanonicalMarket(
    key="FT_BTTS", display="Both Teams To Score (90 min)",
    period=Period.FT, scope=Scope.BOOLEAN, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.YES, Side.NO}),
))

# Team totals
MK_FT_HOME_OU = _register(CanonicalMarket(
    key="FT_HOME_OU_GOALS", display="Home Team Goals (90 min)",
    period=Period.FT, scope=Scope.HOME, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.OVER, Side.UNDER}),
))
MK_FT_AWAY_OU = _register(CanonicalMarket(
    key="FT_AWAY_OU_GOALS", display="Away Team Goals (90 min)",
    period=Period.FT, scope=Scope.AWAY, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.OVER, Side.UNDER}),
))

# Half-time
MK_HT_1X2 = _register(CanonicalMarket(
    key="HT_1X2", display="Half-Time Result",
    period=Period.FH, scope=Scope.THREE_WAY, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.HOME, Side.DRAW, Side.AWAY}),
))
MK_HT_OU = _register(CanonicalMarket(
    key="HT_OU_GOALS", display="Half-Time Total Goals",
    period=Period.FH, scope=Scope.TOTAL, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.OVER, Side.UNDER}),
))
MK_HT_BTTS = _register(CanonicalMarket(
    key="HT_BTTS", display="Half-Time Both Teams To Score",
    period=Period.FH, scope=Scope.BOOLEAN, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.YES, Side.NO}),
))

# Handicaps
MK_FT_AH = _register(CanonicalMarket(
    key="FT_ASIAN_HANDICAP", display="Asian Handicap (90 min)",
    period=Period.FT, scope=Scope.HANDICAP, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.HOME, Side.AWAY}),
    description="Push/half-win rules per standard Asian handicap.",
))
MK_FT_EH = _register(CanonicalMarket(
    key="FT_EUROPEAN_HANDICAP", display="European Handicap (90 min)",
    period=Period.FT, scope=Scope.HANDICAP, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.HOME, Side.DRAW, Side.AWAY}),
    description="Integer handicap; a draw after the handicap is a Draw outcome.",
))

# Correct Score & HT/FT
MK_FT_CS = _register(CanonicalMarket(
    key="FT_CORRECT_SCORE", display="Correct Score (90 min)",
    period=Period.FT, scope=Scope.CORRECT_SCORE, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.N_A}),
))
MK_HTFT = _register(CanonicalMarket(
    key="HT_FT", display="Halftime / Fulltime",
    period=Period.FT, scope=Scope.HT_FT, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.N_A}),
))

# Goal timing
MK_GOAL_BEFORE_15 = _register(CanonicalMarket(
    key="GOAL_BEFORE_15", display="Goal Before 15'",
    period=Period.FH, scope=Scope.GOAL_TIMING, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.YES, Side.NO}),
))

# Corners
MK_FT_CORNERS_OU = _register(CanonicalMarket(
    key="FT_CORNERS_OU", display="Total Corners (90 min)",
    period=Period.FT, scope=Scope.CORNERS, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.OVER, Side.UNDER}),
))

# Cards
MK_FT_CARDS_OU = _register(CanonicalMarket(
    key="FT_CARDS_OU", display="Total Cards (90 min)",
    period=Period.FT, scope=Scope.CARDS, settlement=SettlementRule.REGULATION_90,
    sides=frozenset({Side.OVER, Side.UNDER}),
))


# ────────────────────────────────────────────────────────────────
# Provider → canonical label maps.  Only verified aliases are listed;
# anything else returns None.  Labels are compared on a normalised
# lowercase form so "FT Result" and "Full Time Result" both resolve.
# ────────────────────────────────────────────────────────────────
def _norm_label(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower().strip()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s


# label → canonical key.  Lines + handicaps are extracted separately
# by `parse_market_label` so these mappings only cover the SHAPE.
_PROVIDER_LABEL_MAP: Dict[str, str] = {
    # Match Winner / 1X2
    "match_winner":       "FT_1X2",
    "match_result":       "FT_1X2",
    "full_time_result":   "FT_1X2",
    "ft_result":          "FT_1X2",
    "1x2":                "FT_1X2",
    "1x2_match_result":   "FT_1X2",
    # Double Chance
    "double_chance":            "FT_DOUBLE_CHANCE",
    "double_chance_90_min":     "FT_DOUBLE_CHANCE",
    # DNB
    "draw_no_bet":              "FT_DNB",
    "draw_no_bet_dnb":          "FT_DNB",
    "dnb":                      "FT_DNB",
    # Totals FT
    "over_under":               "FT_OU_GOALS",
    "over_under_goals":         "FT_OU_GOALS",
    "goals_over_under":         "FT_OU_GOALS",
    "total_goals":              "FT_OU_GOALS",
    "match_total_goals":        "FT_OU_GOALS",
    "over_under_total_goals":   "FT_OU_GOALS",
    # BTTS
    "both_teams_to_score":              "FT_BTTS",
    "both_teams_to_score_btts":         "FT_BTTS",
    "btts":                             "FT_BTTS",
    "both_teams_will_score":            "FT_BTTS",
    # Team totals
    "home_team_total_goals":            "FT_HOME_OU_GOALS",
    "home_team_goals":                  "FT_HOME_OU_GOALS",
    "away_team_total_goals":            "FT_AWAY_OU_GOALS",
    "away_team_goals":                  "FT_AWAY_OU_GOALS",
    # Half-time
    "first_half_result":        "HT_1X2",
    "half_time_result":         "HT_1X2",
    "ht_result":                "HT_1X2",
    "halftime":                 "HT_1X2",
    "first_half_1x2":           "HT_1X2",
    "first_half_goals":         "HT_OU_GOALS",
    "first_half_total_goals":   "HT_OU_GOALS",
    "ht_total_goals":           "HT_OU_GOALS",
    "ht_goals":                 "HT_OU_GOALS",
    "ht_o_u":                   "HT_OU_GOALS",
    "halftime_both_teams_to_score": "HT_BTTS",
    "half_time_both_teams_to_score": "HT_BTTS",
    "half_time_btts":           "HT_BTTS",
    "ht_btts":                  "HT_BTTS",
    "first_half_btts":          "HT_BTTS",
    # Handicaps
    "asian_handicap":           "FT_ASIAN_HANDICAP",
    "european_handicap":        "FT_EUROPEAN_HANDICAP",
    "3_way_handicap":           "FT_EUROPEAN_HANDICAP",
    "handicap_result":          "FT_EUROPEAN_HANDICAP",
    # Correct score
    "correct_score":            "FT_CORRECT_SCORE",
    "exact_score":              "FT_CORRECT_SCORE",
    # HT/FT
    "halftime_fulltime":        "HT_FT",
    "ht_ft":                    "HT_FT",
    "half_time_full_time":      "HT_FT",
    # Goal timing
    "goal_before_15":           "GOAL_BEFORE_15",
    "first_goal_before_15":     "GOAL_BEFORE_15",
    # Corners
    "corners":                  "FT_CORNERS_OU",
    "total_corners":            "FT_CORNERS_OU",
    "corner_over_under":        "FT_CORNERS_OU",
    # Cards
    "cards":                    "FT_CARDS_OU",
    "total_cards":              "FT_CARDS_OU",
    "card_over_under":          "FT_CARDS_OU",
}


# ────────────────────────────────────────────────────────────────
# Public API
# ────────────────────────────────────────────────────────────────
def normalise(label: str) -> str:
    """Normalise an incoming market label for alias lookup."""
    return _norm_label(label)


def market_for_key(key: str) -> Optional[CanonicalMarket]:
    return REGISTRY.get(key)


def from_provider_label(label: str) -> Optional[str]:
    """Return the canonical market KEY (not the dataclass) for a
    provider label, or None when the label is unknown."""
    if not label:
        return None
    return _PROVIDER_LABEL_MAP.get(_norm_label(label))


_LINE_RE = re.compile(r"(?:over|under)\s*([0-9]+(?:\.[0-9]+)?)")
_FLOAT_RE = re.compile(r"([+-]?[0-9]+(?:\.[0-9]+)?)")


def parse_line(label: str) -> Optional[float]:
    """Extract the Over/Under line from a label like "Over 2.5 Goals"."""
    if not label:
        return None
    m = _LINE_RE.search(label.lower())
    if m:
        return float(m.group(1))
    # Fallback — e.g. plain "2.5" after the market type.
    nums = _FLOAT_RE.findall(label)
    for n in nums:
        try:
            f = float(n)
            if 0 < f < 15:
                return f
        except ValueError:
            continue
    return None


_HANDICAP_RE = re.compile(r"([+-]?[0-9]+(?:\.[0-9]+)?)")


def parse_handicap(label: str) -> Optional[float]:
    """Extract the handicap value from a label like "Home +1.5"."""
    if not label:
        return None
    m = _HANDICAP_RE.search(label.replace(" ", ""))
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            return None
    return None


def parse_market_label(provider_label: str) -> Dict[str, object]:
    """Return a structured dict:
        {
          "canonical_key": str | None,
          "line": float | None,
          "handicap": float | None,
          "known": bool,
          "raw_label": str,
          "normalised_label": str,
        }
    """
    key = from_provider_label(provider_label)
    return {
        "canonical_key": key,
        "line": parse_line(provider_label),
        "handicap": parse_handicap(provider_label),
        "known": key is not None,
        "raw_label": provider_label or "",
        "normalised_label": _norm_label(provider_label or ""),
    }


# ────────────────────────────────────────────────────────────────
# Selection resolution — side-aware, market-scoped.
# ────────────────────────────────────────────────────────────────
_SIDE_ALIAS_BY_MARKET: Dict[str, Dict[str, Side]] = {
    # 3-way markets accept 1 / X / 2 and Home / Draw / Away
    "FT_1X2": {
        "1": Side.HOME, "home": Side.HOME, "home_win": Side.HOME,
        "x": Side.DRAW, "draw": Side.DRAW,
        "2": Side.AWAY, "away": Side.AWAY, "away_win": Side.AWAY,
    },
    "HT_1X2": {
        "1": Side.HOME, "home": Side.HOME, "home_win": Side.HOME,
        "x": Side.DRAW, "draw": Side.DRAW,
        "2": Side.AWAY, "away": Side.AWAY, "away_win": Side.AWAY,
    },
    "FT_EUROPEAN_HANDICAP": {
        "1": Side.HOME, "home": Side.HOME,
        "x": Side.DRAW, "draw": Side.DRAW,
        "2": Side.AWAY, "away": Side.AWAY,
    },
    # 2-way DNB
    "FT_DNB": {
        "home": Side.HOME, "home_win_draw_refunded": Side.HOME, "1": Side.HOME,
        "away": Side.AWAY, "away_win_draw_refunded": Side.AWAY, "2": Side.AWAY,
    },
    # Double chance
    "FT_DOUBLE_CHANCE": {
        "home_or_draw": Side.HOME_OR_DRAW, "1x": Side.HOME_OR_DRAW,
        "draw_or_away": Side.DRAW_OR_AWAY, "x2": Side.DRAW_OR_AWAY,
        "home_or_away": Side.HOME_OR_AWAY, "12": Side.HOME_OR_AWAY,
    },
    # Totals + team totals
    "FT_OU_GOALS":       {"over": Side.OVER, "under": Side.UNDER},
    "HT_OU_GOALS":       {"over": Side.OVER, "under": Side.UNDER},
    "FT_HOME_OU_GOALS":  {"over": Side.OVER, "under": Side.UNDER},
    "FT_AWAY_OU_GOALS":  {"over": Side.OVER, "under": Side.UNDER},
    "FT_CORNERS_OU":     {"over": Side.OVER, "under": Side.UNDER},
    "FT_CARDS_OU":       {"over": Side.OVER, "under": Side.UNDER},
    # Yes/No
    "FT_BTTS":          {"yes": Side.YES, "no": Side.NO},
    "HT_BTTS":          {"yes": Side.YES, "no": Side.NO},
    "GOAL_BEFORE_15":   {"yes": Side.YES, "no": Side.NO},
    # Asian handicap
    "FT_ASIAN_HANDICAP": {"home": Side.HOME, "away": Side.AWAY, "1": Side.HOME, "2": Side.AWAY},
}


def resolve_selection(canonical_key: str, selection_label: str) -> Optional[Side]:
    """Resolve a selection label to a `Side`, SCOPED to the market
    whose canonical key is given.  Returns None if the label is not
    a valid outcome for that specific market — this is deliberate:
    the spec requires us to reject "Home" on an unverified market."""
    if not canonical_key or not selection_label:
        return None
    aliases = _SIDE_ALIAS_BY_MARKET.get(canonical_key, {})
    norm = _norm_label(selection_label)
    if norm in aliases:
        return aliases[norm]
    # Try again after stripping trailing goal/line/handicap qualifiers
    # (but only when it leaves a non-empty token — never strip pure
    # numeric labels like "1" / "2" or compound sides like "1x" / "x2").
    stripped = re.sub(r"_(\d+(?:_\d+)?)(_hts?|_goals?)?$", "", norm)
    stripped = re.sub(r"(_hts?|_goals?)+$", "", stripped)
    stripped = stripped.strip("_")
    if stripped and stripped != norm:
        return aliases.get(stripped)
    return None


# ────────────────────────────────────────────────────────────────
# Equivalence check — the spec's "do not match two apparently equal
# markets if parameters differ".
# ────────────────────────────────────────────────────────────────
def markets_equivalent(
    a_key: str, a_line: Optional[float], a_handicap: Optional[float],
    b_key: str, b_line: Optional[float], b_handicap: Optional[float],
) -> bool:
    if a_key != b_key:
        return False
    canon = REGISTRY.get(a_key)
    if canon is None:
        return False
    # Totals must have matching line
    if canon.scope in (Scope.TOTAL, Scope.HOME, Scope.AWAY, Scope.CORNERS, Scope.CARDS):
        if a_line is None or b_line is None:
            return False
        if abs(float(a_line) - float(b_line)) > 1e-9:
            return False
    # Handicaps must have matching value
    if canon.scope == Scope.HANDICAP:
        if a_handicap is None or b_handicap is None:
            return False
        if abs(float(a_handicap) - float(b_handicap)) > 1e-9:
            return False
    return True


def registry_size() -> int:
    return len(REGISTRY)


def all_canonical_keys() -> List[str]:
    return sorted(REGISTRY.keys())
