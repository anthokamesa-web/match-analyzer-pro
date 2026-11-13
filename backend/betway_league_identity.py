"""2026-11 — Shared country/league identity primitives.

A single source of truth for:

  * Accent folding + whitespace / punctuation normalisation.
  * Country-alias policy (USA → United States, etc.).
  * Canonical ``LeagueIdentity`` = (country/region, competition) pair
    with display names, source IDs and URL slugs kept SEPARATE from
    match-keys.
  * Safe, versioned, serialisable cache keys — Mongo document keys
    cannot be Python tuples, so we expose a stable string form.
  * International bucket handling (world / UEFA / AFC / CAF / ...)
    with explicit ``country=None`` where the Betway side has no
    sovereign country.
  * One esports predicate used by the capture layer, whitelist
    loader, catalog sync and reconciliation CLI.

The module deliberately imports NOTHING from
``betway_automation``, ``betway_availability``, the server or the
routes to avoid the circular-import chain those modules currently
form.  Downstream code imports FROM here; this module imports
nothing beyond the stdlib.

See the matching unit tests in
``backend/tests/test_betway_league_identity.py`` — they pin the
behaviour the regression cases (regressions 1-4, 8 in the ticket)
depend on.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, Optional, Tuple

__all__ = [
    "IDENTITY_VERSION",
    "LeagueIdentity",
    "fold_accents",
    "normalise_text",
    "country_match_key",
    "league_match_key",
    "canonical_country_name",
    "is_international_country",
    "is_esports_identity",
    "build_identity",
    "identity_cache_key",
    "parse_cache_key",
]


# ────────────────────────────── version ──────────────────────────────

IDENTITY_VERSION = 1
"""Bump when the cache-key or LeagueIdentity schema changes in a way
that invalidates previously-persisted entries.  Downstream cache
loaders MUST include the version in their stored documents and
refuse / migrate older rows explicitly rather than guessing."""


# ────────────────────────────── text normalisation ─────────────

_WS_RE = re.compile(r"\s+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def fold_accents(value: Optional[str]) -> str:
    """Decompose + strip combining marks so 'Türkiye'↔'Turkiye' and
    'Revelação'↔'Revelacao' compare equal."""
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def normalise_text(value: Optional[str]) -> str:
    """Display-ready normalisation: accent-folded, lowercase, single
    spaces, stripped — preserves word boundaries so human-readable
    comparisons like ``"la liga 2" == "La Liga 2"`` work."""
    if not value:
        return ""
    s = fold_accents(value).strip().lower()
    return _WS_RE.sub(" ", s)


def _alnum_key(value: Optional[str]) -> str:
    return _NON_ALNUM_RE.sub("", normalise_text(value))


# ────────────────────────────── country policy ─────────────────

# Alnum-keyed input → canonical (match-key, display-ready-name).  Any
# producer or consumer that hand-types "USA" vs "United States" vs
# "United States of America" MUST route through ``country_match_key``
# / ``canonical_country_name`` so the whitelist, discovery, cache and
# reconciliation agree on a single spelling.
_COUNTRY_CANON: Dict[str, Tuple[str, str]] = {
    "usa":              ("unitedstates", "United States"),
    "unitedstates":     ("unitedstates", "United States"),
    "unitedstatesofamerica": ("unitedstates", "United States"),
    "us":               ("unitedstates", "United States"),
    "southkorea":       ("southkorea",   "South Korea"),
    "korearepublic":    ("southkorea",   "South Korea"),
    "republicofkorea":  ("southkorea",   "South Korea"),
    "turkey":           ("turkey",       "Turkey"),
    "turkiye":          ("turkey",       "Turkey"),
    "czechrepublic":    ("czechrepublic", "Czech Republic"),
    "czechia":          ("czechrepublic", "Czech Republic"),
    "ivorycoast":       ("ivorycoast",   "Ivory Coast"),
    "cotedivoire":      ("ivorycoast",   "Ivory Coast"),
    "northmacedonia":   ("northmacedonia", "North Macedonia"),
    "macedonia":        ("northmacedonia", "North Macedonia"),
    "fyrmacedonia":     ("northmacedonia", "North Macedonia"),
    "fyrom":            ("northmacedonia", "North Macedonia"),
    "bosnia":           ("bosniaherzegovina", "Bosnia-Herzegovina"),
    "bosniaherzegovina": ("bosniaherzegovina", "Bosnia-Herzegovina"),
    "bosniaandherzegovina": ("bosniaherzegovina", "Bosnia-Herzegovina"),
}


# International buckets — same shape as the automation module's
# ``_INTL_COUNTRY_KEYS`` so downstream code can share one answer
# about whether an identity carries a "real" sovereign country or
# belongs to a confederation / world-wide competition.
_INTL_COUNTRIES: Dict[str, str] = {
    "world":                  "World",
    "international":          "International",
    "europe":                 "Europe",
    "asia":                   "Asia",
    "africa":                 "Africa",
    "southamerica":           "South America",
    "northamerica":           "North America",
    "northcentralamerica":    "North & Central America",
    "oceania":                "Oceania",
    "uefa":                   "UEFA",
    "afc":                    "AFC",
    "caf":                    "CAF",
    "concacaf":               "CONCACAF",
    "conmebol":               "CONMEBOL",
    "ofc":                    "OFC",
    "fifa":                   "FIFA",
    "uefainternationalcompetitions": "UEFA",
    "cafinternationalcompetitions":  "CAF",
    "afcinternationalcompetitions":  "AFC",
    "concacafinternationalcompetitions": "CONCACAF",
    "conmebolinternationalcompetitions": "CONMEBOL",
}


def country_match_key(value: Optional[str]) -> str:
    """Return the match-key for a country.  Empty string for missing
    inputs — callers decide whether that means "unknown" (keep
    identity unresolved) or "international" (route through
    :func:`is_international_country`)."""
    k = _alnum_key(value)
    if k in _COUNTRY_CANON:
        return _COUNTRY_CANON[k][0]
    if k in _INTL_COUNTRIES:
        return k
    return k


def canonical_country_name(value: Optional[str]) -> Optional[str]:
    """Human-readable canonical name.  Returns ``None`` for empty
    input and for identities that are explicitly international with
    no sovereign country.  Downstream UIs should show "—" for
    ``None`` rather than inventing a country."""
    k = _alnum_key(value)
    if not k:
        return None
    if k in _COUNTRY_CANON:
        return _COUNTRY_CANON[k][1]
    if k in _INTL_COUNTRIES:
        return _INTL_COUNTRIES[k]
    # Fallback — title-case the normalised form.
    return " ".join(w.capitalize() for w in normalise_text(value).split())


def is_international_country(value: Optional[str]) -> bool:
    return _alnum_key(value) in _INTL_COUNTRIES


# ────────────────────────────── league match-key ───────────────


def league_match_key(value: Optional[str]) -> str:
    """Alnum match-key for a competition name — same convention as
    ``_country_key`` in ``betway_supported_leagues`` so the whitelist
    index and the identity module agree on membership."""
    return _alnum_key(value)


# ────────────────────────────── esports predicate ──────────────

# Keep in sync with
# ``betway_supported_leagues._WHITELIST_ESPORTS_RE`` — the two
# patterns were identical before this module existed; the new module
# re-exports a superset that also catches "Esports Battle" and bare
# ``e-soccer`` / ``esport`` tokens that drifted through capture.
_ESPORTS_RE = re.compile(
    r"(?:"
    r"\bes?occer\b"                 # esoccer / soccer-esports typo
    r"|\be-?sports?\b"              # esport, esports, e-sports
    r"|\bgt\s+leagues?\s*$"         # GT Leagues (virtual)
    r"|\bvalhalla\s+cup\b"
    r"|\bvalkyrie\s+cup\b"
    r"|\badriatic\s*league\b"
    r"|\besports?\s*battle\b"
    r"|\be?soccer\s+battle\b"
    r")",
    re.IGNORECASE,
)


def _esports_hits(value: Optional[str]) -> bool:
    if not value:
        return False
    return _ESPORTS_RE.search(fold_accents(str(value))) is not None


def is_esports_identity(
    *,
    country: Optional[str] = None,
    league: Optional[str] = None,
    aliases: Optional[Iterable[str]] = None,
) -> bool:
    """One check used by the capture layer, whitelist, catalog sync,
    and the reconciliation CLI.  Returns True when ANY of:

      * the country / region contains an esports marker
        (e.g. Betway's "Esoccer" bucket),
      * the league name contains an esports marker,
      * any alias the row has carries one.

    A confederation prefix (``UEFA Esoccer…`` → "UEFA") must NOT
    bypass this — we check the league name even when the country
    looks confederational.  Real youth / women / reserve football
    (``U-19``, ``Women``, ``Reserves``) is explicitly OUTSIDE this
    predicate and remains eligible.
    """
    if _esports_hits(country):
        return True
    if _esports_hits(league):
        return True
    for alias in aliases or []:
        if _esports_hits(alias):
            return True
    return False


# ────────────────────────────── LeagueIdentity ─────────────────


@dataclass(frozen=True)
class LeagueIdentity:
    """Canonical identity for a (country/region, competition) pair.

    * ``country_key`` / ``league_key`` are the alnum match-keys used
      for lookup.  Empty strings mean "unknown" — callers MUST NOT
      coerce these to blank Mongo rows; leave the identity
      unresolved and retry through another source.
    * ``country_display`` / ``league_display`` are Betway-faithful
      display names for the UI.
    * ``country_slug`` / ``league_slug`` are Betway URL slugs
      (kept separate so the same (country, league) can carry both
      old and new slugs during a re-crawl).
    * ``betway_event_id`` / other source IDs live here too when
      known — the cache key uses only (country_key, league_key) +
      version so slug renames don't cause duplicates.
    * ``international`` captures Betway's bucket semantics
      explicitly, so a whitelist writer never has to infer from
      slug text.
    """

    country_key: str = ""            # may be "" when unresolved
    league_key: str = ""             # may be "" when unresolved
    country_display: Optional[str] = None
    league_display: Optional[str] = None
    country_slug: Optional[str] = None
    league_slug: Optional[str] = None
    betway_event_id: Optional[str] = None
    international: bool = False
    aliases: Tuple[str, ...] = field(default_factory=tuple)
    source: Optional[str] = None     # "calendar" / "catalog" / "whitelist" / ...
    version: int = IDENTITY_VERSION

    # ─────────── helpers ───────────

    def is_resolved(self) -> bool:
        """True when BOTH country (or intl bucket) AND league are
        populated.  Unresolved identities must not land on the
        whitelist or the cache as domestic rows — leave them for a
        follow-up fetch."""
        if not self.league_key:
            return False
        if self.international:
            return True
        return bool(self.country_key)

    def is_esports(self) -> bool:
        return is_esports_identity(
            country=self.country_display or self.country_key,
            league=self.league_display or self.league_key,
            aliases=self.aliases,
        )

    def cache_key(self) -> str:
        return identity_cache_key(
            country_key=self.country_key,
            league_key=self.league_key,
            international=self.international,
            version=self.version,
        )

    def to_dict(self) -> Dict[str, Any]:
        """Mongo-safe dict.  Tuples (aliases) become lists; None
        values are preserved rather than dropped so round-tripping
        is lossless."""
        d = asdict(self)
        d["aliases"] = list(self.aliases)
        return d

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "LeagueIdentity":
        allowed = {
            "country_key", "league_key", "country_display", "league_display",
            "country_slug", "league_slug", "betway_event_id",
            "international", "aliases", "source", "version",
        }
        kwargs = {k: v for k, v in (raw or {}).items() if k in allowed}
        aliases = kwargs.get("aliases") or ()
        if not isinstance(aliases, tuple):
            kwargs["aliases"] = tuple(aliases)
        return cls(**kwargs)


# ────────────────────────────── builders / keys ────────────────


def build_identity(
    *,
    country: Optional[str] = None,
    league: Optional[str] = None,
    country_slug: Optional[str] = None,
    league_slug: Optional[str] = None,
    betway_event_id: Optional[str] = None,
    aliases: Optional[Iterable[str]] = None,
    source: Optional[str] = None,
) -> LeagueIdentity:
    """Build an identity from raw inputs.

    * Trims + folds inputs for the match keys.
    * Preserves the original Betway strings for display.
    * Sets ``international`` when the country matches an intl
      bucket; the resulting identity's ``country_key`` is kept (so
      reconciliation can tell "UEFA" apart from "world").
    * A confederation / world bucket with no competition name is
      still ``is_resolved() == False`` — we never persist naked
      "World" rows.
    * NEVER infers a country from the competition name — if the
      caller omits ``country``, the identity stays unresolved
      unless the league name itself ships an intl marker (``UEFA
      Nations League`` keeps country=None but international=True).
    """
    ck = country_match_key(country)
    lk = league_match_key(league)
    intl = is_international_country(country)
    if not intl and league:
        # Allow explicit confederation-prefixed competitions to
        # self-declare as intl when the caller didn't pass a
        # country.  We DO NOT guess the country from the name.
        league_norm = normalise_text(league)
        for conf in ("uefa", "afc", "caf", "concacaf", "conmebol", "ofc", "fifa"):
            if league_norm.startswith(conf + " ") or league_norm == conf:
                intl = True
                break
    # Preserve display names for the UI; fall back to a title-cased
    # version of the normalised form when the caller only passed
    # the raw match-key string.
    country_display = country if country else canonical_country_name(country)
    league_display = league or None

    return LeagueIdentity(
        country_key=ck,
        league_key=lk,
        country_display=country_display,
        league_display=league_display,
        country_slug=country_slug or None,
        league_slug=league_slug or None,
        betway_event_id=betway_event_id or None,
        international=intl,
        aliases=tuple(aliases or ()),
        source=source or None,
        version=IDENTITY_VERSION,
    )


def identity_cache_key(
    *,
    country_key: str,
    league_key: str,
    international: bool,
    version: int = IDENTITY_VERSION,
) -> str:
    """Stable string representation of an identity suitable as a
    Mongo document key or dict key.  Mongo rejects tuple / nested
    dict keys at the top level; we join with ``::`` and prefix with
    the version so a future format bump is unambiguous.

    The intl flag is encoded as a single char so the key stays
    parseable without loading the version table.
    """
    flag = "i" if international else "d"
    return f"v{version}::{flag}::{country_key}::{league_key}"


_CACHE_KEY_RE = re.compile(r"^v(\d+)::([id])::([^:]*)::(.*)$")


def parse_cache_key(key: str) -> Optional[Dict[str, Any]]:
    """Return the components of a cache key, or ``None`` when the
    input is malformed.  Does NOT auto-migrate legacy keys —
    callers must decide whether to refresh or quarantine."""
    if not key:
        return None
    m = _CACHE_KEY_RE.match(str(key))
    if not m:
        return None
    return {
        "version": int(m.group(1)),
        "international": m.group(2) == "i",
        "country_key": m.group(3),
        "league_key": m.group(4),
    }
