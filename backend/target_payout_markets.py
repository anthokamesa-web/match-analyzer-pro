"""Target Payout Builder — Betway-supported market catalogue.

This module is the SINGLE SOURCE OF TRUTH for which markets the
Target Payout Builder can offer.  Every market here maps onto a
label that exists in ``betway_automation.py::BETWAY_MARKET_LABELS``
(our placement engine's slip-side vocabulary) AND that the
prediction engine is known to emit on ``db.compiled_predictions``
or ``db.predictions.markets[]``.

Any theoretical market that is NOT present in the Betway label
map is kept in the catalogue but flagged ``supported=False`` with
an ``unsupported_reason`` — the UI renders it disabled so the user
sees what Betway does and does not support without confusion, and
the engine (Phase 4) silently drops disabled markets from the
candidate pool without substitution.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional


# Ordered list of categories → markets.  Every ``market_type`` here
# must exactly match a key in ``BETWAY_MARKET_LABELS`` (or be
# explicitly flagged ``supported=False``).  New markets must be
# added to BOTH places or they will be rejected at placement time.
MARKET_CATEGORIES: List[Dict[str, Any]] = [
    {
        "id": "match_result",
        "label": "Match Result",
        "description": "Who wins the game (1 / X / 2 and safer variants).",
        "markets": [
            {"id": "mr_home",   "label": "Home Win",
             "market_type": "1X2 Match Result", "pick": "Home Win",
             "supported": True},
            {"id": "mr_draw",   "label": "Draw",
             "market_type": "1X2 Match Result", "pick": "Draw",
             "supported": True},
            {"id": "mr_away",   "label": "Away Win",
             "market_type": "1X2 Match Result", "pick": "Away Win",
             "supported": True},
            {"id": "double_chance", "label": "Double Chance",
             "market_type": "Double Chance",
             "supported": True},
            {"id": "dnb", "label": "Draw No Bet",
             "market_type": "Draw No Bet (DNB)",
             "supported": True},
        ],
    },
    {
        "id": "goals",
        "label": "Goals",
        "description": "Full-time total goals (Over / Under) at standard lines.",
        "markets": [
            {"id": "ou_15", "label": "Over/Under 1.5",
             "market_type": "Over/Under 1.5", "supported": True},
            {"id": "ou_25", "label": "Over/Under 2.5",
             "market_type": "Over/Under 2.5", "supported": True},
            {"id": "ou_35", "label": "Over/Under 3.5",
             "market_type": "Over/Under 3.5", "supported": True},
            {"id": "ou_alt", "label": "Alternative goal lines",
             "market_type": "Over/Under Goals",
             "supported": True,
             "note": (
                 "Non-standard lines (0.5, 4.5, …).  Picked only when "
                 "the prediction engine emits them."
             )},
        ],
    },
    {
        "id": "btts",
        "label": "Both Teams to Score",
        "description": "Will both teams find the net at least once.",
        "markets": [
            {"id": "btts_yes", "label": "BTTS - Yes",
             "market_type": "Both Teams to Score (BTTS)", "pick": "Yes",
             "supported": True},
            {"id": "btts_no",  "label": "BTTS - No",
             "market_type": "Both Teams to Score (BTTS)", "pick": "No",
             "supported": True},
        ],
    },
    {
        "id": "first_half",
        "label": "First Half",
        "description": "Betway renders these under the FT section's '1st Half' sub-tab.",
        "markets": [
            {"id": "ht_result", "label": "First Half Result",
             "market_type": "HT Result", "supported": True,
             "note": (
                 "Dropped automatically for leagues where the "
                 "'1st Half' sub-tab is missing on Betway (iter-315 "
                 "memo)."
             )},
            {"id": "ht_ou_05", "label": "First Half Over/Under 0.5",
             "market_type": "HT O/U 0.5", "supported": True},
            {"id": "ht_ou_15", "label": "First Half Over/Under 1.5",
             "market_type": "HT O/U 1.5", "supported": True},
            {"id": "ht_btts",  "label": "First Half BTTS",
             "market_type": "HT BTTS", "supported": True},
        ],
    },
    {
        "id": "second_half",
        "label": "Second Half",
        "description": "Betway does not expose 2H markets separately from FT.",
        "markets": [
            {"id": "sh_result", "label": "Second Half Result",
             "supported": False,
             "unsupported_reason":
                 "No 2nd Half section in the Betway integration's market map."},
            {"id": "sh_goals", "label": "Second Half Goals",
             "supported": False,
             "unsupported_reason":
                 "No 2nd Half section in the Betway integration's market map."},
            {"id": "sh_btts", "label": "Second Half BTTS",
             "supported": False,
             "unsupported_reason":
                 "No 2nd Half section in the Betway integration's market map."},
        ],
    },
    {
        "id": "handicap",
        "label": "Handicap",
        "description": "Spread markets.  Availability varies per fixture on Betway.",
        "markets": [
            {"id": "ah", "label": "Asian Handicap",
             "market_type": "Asian Handicap", "supported": True,
             "note": (
                 "Not offered on every Betway event page; legs on "
                 "fixtures without an AH section are auto-skipped."
             )},
            {"id": "eh", "label": "European Handicap",
             "supported": False,
             "unsupported_reason":
                 "Not present in the Betway market label map."},
        ],
    },
    {
        "id": "team_goals",
        "label": "Team Goals",
        "description": "Per-team scoring totals.",
        "markets": [
            {"id": "tg_home", "label": "Home Team Goals",
             "supported": False,
             "unsupported_reason":
                 "Not present in the Betway market label map."},
            {"id": "tg_away", "label": "Away Team Goals",
             "supported": False,
             "unsupported_reason":
                 "Not present in the Betway market label map."},
        ],
    },
    {
        "id": "correct_score",
        "label": "Correct Score",
        "description": "Exact final scoreline.",
        "markets": [
            {"id": "correct_score", "label": "Correct Score",
             "market_type": "Correct Score", "supported": True},
        ],
    },
    {
        "id": "corners",
        "label": "Corners",
        "description": "Total corners in the match.",
        "markets": [
            {"id": "total_corners", "label": "Total Corners",
             "market_type": "Corners", "supported": True,
             "note": (
                 "Betway section header is 'Total Corners'; only a "
                 "subset of fixtures carry corner markets."
             )},
        ],
    },
    {
        "id": "cards",
        "label": "Cards",
        "description": "Total bookings (yellow + red) in the match.",
        "markets": [
            {"id": "total_cards", "label": "Total Cards",
             "market_type": "Cards", "supported": True,
             "note": (
                 "Betway section header is 'Total Bookings'; "
                 "availability varies per fixture."
             )},
        ],
    },
]


def supported_market_ids() -> List[str]:
    """Flat list of market ids that are actually supported by the
    Betway integration.  Used as the default-enabled set for new
    users."""
    out: List[str] = []
    for cat in MARKET_CATEGORIES:
        for mk in cat["markets"]:
            if mk.get("supported"):
                out.append(mk["id"])
    return out


def all_market_ids() -> List[str]:
    out: List[str] = []
    for cat in MARKET_CATEGORIES:
        for mk in cat["markets"]:
            out.append(mk["id"])
    return out


def market_id_to_market_type() -> Dict[str, str]:
    """Reverse lookup: ``market_id -> market_type`` for every
    SUPPORTED market.  Returned entries are safe to pass to the
    ``market_whitelist`` query param on
    ``GET /target-payout/candidates``."""
    out: Dict[str, str] = {}
    for cat in MARKET_CATEGORIES:
        for mk in cat["markets"]:
            if mk.get("supported") and mk.get("market_type"):
                out[mk["id"]] = mk["market_type"]
    return out


def resolve_enabled_market_types(enabled_market_ids: List[str]) -> List[str]:
    """Map a list of user-enabled ``market_id`` tokens to the unique
    set of Betway ``market_type`` labels.  Unsupported ids are
    silently filtered out — Phase 4's candidate search then uses
    this list as the hard whitelist (critical engine rule)."""
    lookup = market_id_to_market_type()
    seen = set()
    out: List[str] = []
    for mid in enabled_market_ids or []:
        mt = lookup.get(mid)
        if mt and mt not in seen:
            seen.add(mt)
            out.append(mt)
    return out


def default_preferences() -> Dict[str, Any]:
    """Default per-user market preferences: every supported market
    enabled, every unsupported market disabled."""
    return {
        "enabled_market_ids": supported_market_ids(),
        "version": 1,
    }


def sanitise_preferences(prefs: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalise user-supplied preferences into the canonical shape.
    Unknown or unsupported ids are stripped so the whitelist is
    always valid."""
    enabled = []
    if prefs and isinstance(prefs.get("enabled_market_ids"), list):
        supported = set(supported_market_ids())
        for mid in prefs["enabled_market_ids"]:
            if isinstance(mid, str) and mid in supported and mid not in enabled:
                enabled.append(mid)
    return {
        "enabled_market_ids": enabled,
        "version": 1,
    }
