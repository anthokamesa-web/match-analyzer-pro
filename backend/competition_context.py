"""Iter 275n — Competition-context classifier + relevance weighting.

Central module used by every prediction engine (classic form calc,
quantum sub-models, GOLD ensemble, live-next-goal engine) to keep
international friendlies and other non-competitive fixtures from
contaminating competitive league-form calculations.

Design principles
-----------------
* One source of truth.  Every engine that walks "last N matches" for
  a team routes through `classify_context` + `relevance_weight` here.
  No engine re-invents the friendly heuristic.

* Context-aware, not friendly-blind.  When the upcoming match is
  itself an international friendly, historical friendlies flip from
  LOW to HIGH relevance — see `relevance_weight(historical, upcoming)`.

* Fail-open on unknown leagues.  Unclassified competitions default to
  LEAGUE (weight 1.0) rather than being dropped, so lower-league
  fixtures with sparse metadata don't silently vanish.

Contexts exported
-----------------
    LEAGUE                 — Domestic league regular season
    DOMESTIC_CUP           — FA Cup / DFB Pokal / Coppa Italia etc.
    CONTINENTAL_CLUB       — UCL / UEL / Copa Libertadores etc.
    PLAYOFF                — Play-off round of any comp
    INTERNATIONAL_COMP     — World Cup Qualifier / Nations League / EURO
    INTERNATIONAL_FRIENDLY — Friendlies between national teams
    CLUB_FRIENDLY          — Pre-season club friendlies, testimonials
    OTHER                  — Youth/reserve/exhibition/unknown-non-competitive

Weights
-------
Historical → Upcoming weight matrix.  Values reflect the design brief:
friendlies stay LOW when predicting a competitive fixture but flip to
HIGH when predicting another friendly.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

LEAGUE = "LEAGUE"
DOMESTIC_CUP = "DOMESTIC_CUP"
CONTINENTAL_CLUB = "CONTINENTAL_CLUB"
PLAYOFF = "PLAYOFF"
INTERNATIONAL_COMP = "INTERNATIONAL_COMP"
INTERNATIONAL_FRIENDLY = "INTERNATIONAL_FRIENDLY"
CLUB_FRIENDLY = "CLUB_FRIENDLY"
OTHER = "OTHER"

_ALL = {LEAGUE, DOMESTIC_CUP, CONTINENTAL_CLUB, PLAYOFF,
        INTERNATIONAL_COMP, INTERNATIONAL_FRIENDLY, CLUB_FRIENDLY, OTHER}


def _norm(s: Optional[str]) -> str:
    return (s or "").strip().lower()


def classify_context(match_or_league: Dict[str, Any]) -> str:
    """Classify a match / league descriptor into one of the contexts above.

    Accepts:
      * A `match` dict with a `league` field.
      * A league descriptor `{name, country, type, id}` directly.

    Uses API-Sports's `type` field (`League` | `Cup`) when present, then
    falls back to name / country string signals.  Explicit list of
    hand-curated country-scoped Friendlies competitions gives us
    deterministic behaviour on the common cases.
    """
    if not isinstance(match_or_league, dict):
        return LEAGUE
    lg = match_or_league.get("league") if "league" in match_or_league else match_or_league
    if not isinstance(lg, dict):
        return LEAGUE

    name = _norm(lg.get("name"))
    country = _norm(lg.get("country"))
    ltype = _norm(lg.get("type"))

    # ── Friendlies (highest priority — must catch before generic Cup/League) ──
    if "friendlies clubs" in name or name == "club friendlies" or "club friendly" in name:
        return CLUB_FRIENDLY
    if "friendlies women" in name or "friendlies (women)" in name:
        # Women's international friendlies
        return INTERNATIONAL_FRIENDLY
    if name.startswith("friendlies") or name == "friendly" or "international friendlies" in name:
        # API-Sports lists national-team friendlies under `Friendlies` with
        # country == "World".  Distinguish from club friendlies (which
        # usually carry `Friendlies Clubs` or a country name).
        if country in ("world", ""):
            return INTERNATIONAL_FRIENDLY
        return CLUB_FRIENDLY
    if "pre-season" in name or "preseason" in name or "pre season" in name:
        return CLUB_FRIENDLY
    if "testimonial" in name or "exhibition" in name:
        return CLUB_FRIENDLY

    # ── Continental / international club competitions (name-based, iter 56).
    # These live at country=World in API-Sports data, but we also match by
    # name when the country field is missing so callers passing bare
    # {"name": "UEFA Champions League"} classify correctly.
    if any(k in name for k in (
        "uefa champions league", "champions league",
        "uefa europa league", "europa league",
        "uefa conference league", "conference league",
        "uefa super cup",
        "libertadores", "copa sudamericana", "recopa sudamericana",
        "club world cup", "afc champions", "concacaf champions",
        "caf champions", "ofc champions",
    )):
        return CONTINENTAL_CLUB

    # ── International competitive competitions ────────────────────────────
    if country == "world":
        # World Cup, Nations League, Copa America, EURO, AFCON etc.
        if any(k in name for k in (
            "world cup", "nations league", "euro ", "euro qualif",
            "copa america", "africa cup", "asian cup", "gold cup",
            "concacaf", "conmebol", "confederations",
        )):
            return INTERNATIONAL_COMP
        # Unknown World comp — treat as international comp (safer than friendly)
        return INTERNATIONAL_COMP

    # ── Playoffs ──────────────────────────────────────────────────────────
    if "play-off" in name or "playoff" in name or "play off" in name or "promotion" in name or "relegation" in name:
        return PLAYOFF

    # ── Domestic cups ─────────────────────────────────────────────────────
    if ltype == "cup" or "cup" in name or "coppa" in name or "pokal" in name or "copa " in name or "trophy" in name:
        # Some Copa entries are cross-continental; keep them domestic-cup by default
        # (they'll be re-weighted through the matrix anyway).
        return DOMESTIC_CUP

    # ── Default: League ───────────────────────────────────────────────────
    return LEAGUE


# Historical (rows) → Upcoming (cols) weight matrix.
_WEIGHTS = {
    #                LEAGUE  DOM_CUP  CONT   PLAY   INT_C  INT_FR  CLUB_FR  OTHER
    LEAGUE:         (1.00,  0.90,    0.90,  0.95,  0.60,  0.40,   0.20,    0.60),
    DOMESTIC_CUP:   (0.80,  1.00,    0.80,  0.90,  0.50,  0.35,   0.20,    0.50),
    CONTINENTAL_CLUB:(0.85, 0.85,    1.00,  0.90,  0.70,  0.40,   0.20,    0.60),
    PLAYOFF:        (0.90,  0.90,    0.90,  1.00,  0.60,  0.40,   0.20,    0.60),
    INTERNATIONAL_COMP:(0.55, 0.55,  0.65,  0.55,  1.00,  0.90,   0.10,    0.50),
    INTERNATIONAL_FRIENDLY:(0.15, 0.15, 0.15, 0.15, 0.75, 1.00,   0.10,    0.30),
    CLUB_FRIENDLY:  (0.05,  0.05,    0.05,  0.05,  0.05,  0.10,   1.00,    0.20),
    OTHER:          (0.30,  0.30,    0.30,  0.30,  0.30,  0.30,   0.30,    0.50),
}

_COL_ORDER = (LEAGUE, DOMESTIC_CUP, CONTINENTAL_CLUB, PLAYOFF,
              INTERNATIONAL_COMP, INTERNATIONAL_FRIENDLY, CLUB_FRIENDLY, OTHER)


def relevance_weight(historical_ctx: str, upcoming_ctx: str) -> float:
    """Weight to apply to a historical match when computing form for the
    upcoming match.  1.0 = fully counted, 0.0 = ignored.
    """
    row = _WEIGHTS.get(historical_ctx)
    if not row:
        return 0.5
    try:
        col = _COL_ORDER.index(upcoming_ctx)
    except ValueError:
        col = 0  # unknown upcoming → treat as league
    return float(row[col])


def is_competitive(ctx: str) -> bool:
    """True for competitive contexts (excludes both friendly types + OTHER)."""
    return ctx in (LEAGUE, DOMESTIC_CUP, CONTINENTAL_CLUB, PLAYOFF, INTERNATIONAL_COMP)


def is_friendly(ctx: str) -> bool:
    return ctx in (INTERNATIONAL_FRIENDLY, CLUB_FRIENDLY)


# ── Iter 56 — Competition scope classifier ─────────────────────────
# Broad scope buckets used by the multi-dimensional team-shape engine.
# Callers use `competition_scope()` to branch on "is this a continental
# match? then study the team's DOMESTIC league form deeply" without
# needing to know the fine-grained context taxonomy.
SCOPE_DOMESTIC = "DOMESTIC"
SCOPE_CONTINENTAL = "CONTINENTAL"           # UCL / UEL / UECL / Libertadores / Super Cup / CWC
SCOPE_INTERNATIONAL_NT = "INTERNATIONAL_NT"  # national-team competitive (WC / Nations League)
SCOPE_FRIENDLY = "FRIENDLY"
SCOPE_OTHER = "OTHER"

_SCOPE_MAP = {
    LEAGUE: SCOPE_DOMESTIC,
    DOMESTIC_CUP: SCOPE_DOMESTIC,
    PLAYOFF: SCOPE_DOMESTIC,
    CONTINENTAL_CLUB: SCOPE_CONTINENTAL,
    INTERNATIONAL_COMP: SCOPE_INTERNATIONAL_NT,
    INTERNATIONAL_FRIENDLY: SCOPE_FRIENDLY,
    CLUB_FRIENDLY: SCOPE_FRIENDLY,
    OTHER: SCOPE_OTHER,
}


def competition_scope(ctx_or_match) -> str:
    """Return the broad scope bucket for a match/league descriptor or a
    fine-grained context string. Used by `team_scope_form` to build
    per-scope team-shape summaries (Iter 56).
    """
    if isinstance(ctx_or_match, str):
        return _SCOPE_MAP.get(ctx_or_match, SCOPE_OTHER)
    return _SCOPE_MAP.get(classify_context(ctx_or_match), SCOPE_OTHER)


def filter_relevant_matches(
    matches,
    upcoming_ctx: str,
    *,
    min_weight: float = 0.25,
) -> list:
    """Return a new list of matches whose historical context carries at
    least `min_weight` toward `upcoming_ctx`.  Each match is stamped
    with `_ctx` and `_form_weight` fields.
    """
    out = []
    for m in matches or []:
        ctx = classify_context(m)
        w = relevance_weight(ctx, upcoming_ctx)
        m = dict(m)
        m["_ctx"] = ctx
        m["_form_weight"] = w
        if w >= min_weight:
            out.append(m)
    return out
