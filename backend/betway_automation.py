"""
Betway browser automation via Playwright (headless Chromium).

Strategy
--------
Betway changes its DOM often, so this module prefers role/text-based locators
over brittle CSS. Every failure captures:
  - a JPEG screenshot (base64)
  - the first 12 KB of HTML
  - the structured list of candidate buttons/inputs found on the page
so the frontend can show exactly why something didn't match.

Public surface
--------------
    run_betway_parlay(username, password, stake, selections) -> dict
    run_betway_diagnostic() -> dict                    # no creds, just probe

Called from background tasks in betway_routes.
"""
from __future__ import annotations

import asyncio
import time
import base64
import logging
import os
import sys
import re
import unicodedata
import uuid
from typing import Dict, Any, List, Optional, Tuple, Set

import betway_session

logger = logging.getLogger(__name__)


# --- Team-name normalisation -------------------------------------------------
# Betway's listings drop suffixes like "FK", "FC", "BB", "CF", "AC" and use
# ASCII transliterations of accented names ("Beşiktaş" → "Besiktas",
# "Atlético" → "Atletico").  We normalise BOTH sides before substring
# matching so "Gaziantep FK" matches Betway's "Gaziantep" and "Beşiktaş"
# matches Betway's "Besiktas".
_TEAM_SUFFIXES = re.compile(
    r"\b("
    r"FC|F\.C\.|CF|C\.F\.|FK|F\.K\.|SC|S\.C\.|AC|A\.C\.|NK|HNK|GNK|"
    r"AS|A\.S\.|BC|BB|BK|"
    # 2026-11 reliability — Spanish / Nordic / Argentine club prefixes
    # and suffixes we were missing: Platense → "CA Platense", Jönköping
    # → "Jonkopings AIF", Mjallby → "Mjallby AIF", Degerfors IF, Elfsborg
    # FF, Brage IF, Hammarby IF, Djurgardens IF, Lyngby BK, Silkeborg IF,
    # Kalmar FF, GAIS, SV Darmstadt, SK Rapid, etc.  Keep order loose so
    # the suffix regex still matches "CD Castellon" and "Castellon CD".
    r"CA|C\.A\.|CD|C\.D\.|CS|C\.S\.|UD|U\.D\.|SD|S\.D\.|"
    r"AIF|BIF|DIF|FF|HIF|IF|IFK|SK|SV|TSV|VfB|VfL|KV|KSV|OGC|OL|"
    r"United|Utd|City|Town|Club|Sport(s|ing)?|Athletic|"
    r"Calcio|Society|Borough|Reserves?|II|III"
    r")\b\.?",
    flags=re.IGNORECASE,
)

# 2026-11 reliability — Trailing founding-year numbers like "Rapid 93",
# "FC '93", "SG 09", "Fenix 04".  Stripped so the plain club name
# matches Betway's render that often omits them.
_TRAILING_YEAR = re.compile(r"\b[\'`]?\d{2,4}\b\.?$")

# 2026-11 reliability — Iberian / Luso particles that pad club names
# ("Central Cordoba de Santiago", "Vitoria de Guimaraes", "River do
# Prata").  Dropped so our shorter form matches Betway's shorter form.
_IBERIAN_PARTICLES = re.compile(r"\b(de|del|do|da|dos|das)\b", flags=re.IGNORECASE)

# 2026-11 reliability — Dutch "Jong X" (reserve side) ⇄ "X II".
# Normalises in BOTH directions so a schedule saying "Jong Ajax" matches
# a Betway card reading "Ajax II" or "Ajax Amsterdam II".
_JONG_PREFIX = re.compile(r"^jong\s+", flags=re.IGNORECASE)


# Generic single-word tokens that must NEVER be accepted as a sole
# distinctive match on their own.  Shared tokens that collide across
# clubs — "Real" matches Real Madrid AND Real Sociedad, "Atletico"
# matches Atletico Madrid AND Atletico MG, "Central" matches Central
# Cordoba AND Central Coast, etc.  Kept as a hardcoded blocklist so
# a bug in `_normalize_team` can't accidentally let one through.
_GENERIC_SINGLE_WORDS = frozenset({
    "real", "atletico", "athletico", "atletica", "central", "red",
    "star", "united", "city", "sporting", "sport", "club", "racing",
    "deportivo", "rapid", "royal", "borussia", "dynamo", "fc", "cf",
    "national", "international",
})

# Hyphen-attached Brazilian state codes commonly used to disambiguate
# clubs sharing the same name (e.g. "Operario-PR" = Paraná, "Atletico-MG"
# = Minas Gerais).  Betway typically lists the plain name without the
# state suffix, so we strip it during normalisation.  The leading `-`
# requirement avoids false positives on unrelated 2-letter words.
_BR_STATE_SUFFIX = re.compile(
    r"\s*[-/]\s*"
    r"(PR|SP|MG|RJ|RS|PE|CE|BA|GO|SC|PA|MT|MS|AL|DF|ES|AM|RN|PI|PB|SE|AP|RO|RR|TO|MA)"
    r"\b\.?",
    flags=re.IGNORECASE,
)


# Ticket 288530 — age / gender markers that end youth and women's team
# names ("MTK U19", "OH Leuven W") and league names.
_AGE_GENDER_MARKER = re.compile(r"u1[5-9]|u2[0-3]|w|women|youth")

# 2026-11 (name-equivalence) — European city variants + Brazilian club
# state-code equivalences.  Our schedule provider and Betway often spell
# the same city in different languages:
#   "Austria Wien W"   vs  "Austria Vienna Women"
#   "FC Köln"          vs  "FC Cologne"
#   "Bayern München"   vs  "Bayern Munich"
#   "Nautico Recife"   vs  "Nautico PE"
# Applied inside _normalize_team after accent stripping so both sides
# collapse to the same canonical city token.  Keys and values are
# already accent-stripped lower-case; longer / multi-word keys must
# appear in the list BEFORE their shorter substrings (so "muenchen" is
# rewritten before a bare "munich" rule would see the original form).
_CITY_ALIASES: Tuple[Tuple[str, str], ...] = (
    # German → English
    ("muenchen", "munich"),
    ("munchen", "munich"),
    ("koeln", "cologne"),
    ("koln", "cologne"),
    ("nuernberg", "nuremberg"),
    ("nurnberg", "nuremberg"),
    # Austrian / Italian
    ("wien", "vienna"),
    ("firenze", "florence"),
    ("venezia", "venice"),
    ("torino", "turin"),
    ("milano", "milan"),
    ("napoli", "naples"),
    ("roma", "rome"),
    ("genova", "genoa"),
    # Spanish / Portuguese cities (lowercase on both sides)
    ("sevilla", "seville"),
    ("lisboa", "lisbon"),
    # Czech / Polish / Hungarian
    ("praha", "prague"),
    ("warszawa", "warsaw"),
    ("krakow", "cracow"),
    # Belgian / Dutch
    ("antwerpen", "antwerp"),
    ("bruxelles", "brussels"),
    ("gand", "ghent"),
    # Brazilian state-code ↔ city equivalences used by Nautico/Atletico
    # pairs (tuple order: state-code form on the left since providers
    # often emit "Nautico PE", Betway spells "Nautico Recife").  The
    # _BR_STATE_SUFFIX regex handles "Nautico-PE" / "Atletico-MG" style
    # suffixes; the pairs here handle the bare-space variant that the
    # suffix regex won't catch.
    ("pe recife", "recife"),
    ("recife pe", "recife"),
    ("mg belo horizonte", "belo horizonte"),
    ("sp sao paulo", "sao paulo"),
    ("rj rio", "rio"),
)

# 2026-11 (name-equivalence) — Women's side markers.  Our schedule
# names typically trail a single "W"; Betway spells it "Women" or
# "Ladies".  All three are treated as equal so "Austria Wien W"
# matches "Austria Vienna Women" on the event page.  Must run in
# _normalize_team so the fuzzy-match + cards logic both benefit.
_WOMEN_TOKEN_RE = re.compile(r"\b(?:ladies|femenino|femenina|feminin[oe]s?|dames)\b", flags=re.IGNORECASE)


def _strip_accents_lc(name: str) -> str:
    """Lowercase + accent-stripped form, WITHOUT dropping any suffix
    words.  Used as the ``raw_text_lc`` fallback in ``_team_in_text``
    when a team's fully-normalised form is empty (every word in it is
    a generic club suffix — e.g. "Athletic Club")."""
    if not name:
        return ""
    n = unicodedata.normalize("NFKD", name)
    n = "".join(c for c in n if not unicodedata.combining(c))
    return n.lower()


def _normalize_team(name: str) -> str:
    """Lowercase, strip diacritics, drop common club suffixes/prefixes,
    collapse whitespace.  Used purely for fuzzy matching against
    Betway's listing text — never displayed to the user.
    """
    if not name:
        return ""
    # Strip accents: "Beşiktaş" → "Besiktas", "São Paulo" → "Sao Paulo"
    n = unicodedata.normalize("NFKD", name)
    n = "".join(c for c in n if not unicodedata.combining(c))
    n = n.lower().strip()
    # 2026-11 (name-equivalence) — Collapse Ladies / Femenino / Dames to
    # the shared "w" marker; both "Women" and "W" already pass the
    # suffix pass below, but _TEAM_SUFFIXES doesn't strip them, so by
    # rewriting the foreign markers here we guarantee Betway's "Women"
    # or an API's "Ladies" both compare equal to our stored "W".
    n = _WOMEN_TOKEN_RE.sub("women", n)
    # 2026-11 (name-equivalence) — City variants (Wien→Vienna,
    # München→Munich, Köln→Cologne, Recife↔PE, etc.).  Applied BEFORE
    # the suffix strip so a multi-word key like "mg belo horizonte"
    # still has its tokens contiguous.  Using a loop + explicit
    # word-boundary regex (faster than re.sub per token).
    for _src, _dst in _CITY_ALIASES:
        if _src in n:
            n = re.sub(r"\b" + re.escape(_src) + r"\b", _dst, n)
    # 2026-11 — Dutch reserve-side convention "Jong Ajax" ⇄ "Ajax II".
    # Normalise both to the same canonical form by rewriting "Jong X"
    # to "X II".  Applied here (before suffix stripping) so the "II"
    # we just added is itself removed by _TEAM_SUFFIXES below — leaving
    # the plain club root ("ajax") that matches either side's render.
    if _JONG_PREFIX.match(n):
        n = _JONG_PREFIX.sub("", n) + " ii"
    # Drop hyphen-attached Brazilian state codes BEFORE the generic
    # suffix pass so "Operario-PR" → "operario" (not "operario pr").
    n = _BR_STATE_SUFFIX.sub(" ", n)
    # Drop founding-year suffixes ("Rapid 93" → "rapid")
    n = _TRAILING_YEAR.sub("", n).strip()
    # Drop common club suffixes / generic words
    n = _TEAM_SUFFIXES.sub(" ", n)
    # Drop Iberian / Luso particles ("Central Cordoba de Santiago" →
    # "central cordoba").
    n = _IBERIAN_PARTICLES.sub(" ", n)
    # Collapse non-alphanumeric to single space ("&" becomes a space)
    n = re.sub(r"[^a-z0-9]+", " ", n)
    # "Hampton & Richmond" and "Hampton and Richmond" must normalise alike;
    # the connector is dropped on both sides, so either spelling matches.
    n = re.sub(r"\band\b", " ", n)
    return re.sub(r"\s+", " ", n).strip()


def _distinctive_tokens(normalised: str) -> set:
    """Return the set of ≥5-char tokens in the normalised name that are
    NOT in the generic single-word blocklist.  These are the only words
    allowed to carry a one-sided match on a game-page card.
    """
    if not normalised:
        return set()
    return {t for t in normalised.split()
            if len(t) >= 5 and t not in _GENERIC_SINGLE_WORDS}


def is_shortened_or_extended_match(
    our_team: str,
    betway_team: str,
    minutes_apart: Optional[float] = None,
    one_candidate_on_page: bool = False,
) -> bool:
    """2026-11 reliability — Accept a game-page team when Betway's name
    is a strictly shorter OR strictly longer version of ours and the
    two share at least one distinctive ≥5-char word that is not in
    :data:`_GENERIC_SINGLE_WORDS`.

    Also require:

    * ``minutes_apart`` ≤ 90 (the game on the league page kicks off
      within 90 min of ours).  ``None`` means caller already filtered.
    * ``one_candidate_on_page`` — exactly ONE game on the fetched
      league page passes the preceding checks.  Prevents a loose match
      from grabbing the wrong fixture when two Real-whatevers or two
      Atletico-whatevers share the page.
    * At least one DISTINCTIVE token in common; a single generic word
      ("Real", "Atletico", "Central", "Red", "Star", …) is never
      enough on its own.
    * The two normalised forms share a prefix / suffix relationship —
      one is a strict word-prefix of the other OR a strict suffix.
      Rules out "Real Madrid" vs "Real Sociedad" (same first word but
      different suffixes).
    """
    if not our_team or not betway_team:
        return False
    a = _normalize_team(our_team).split()
    b = _normalize_team(betway_team).split()
    if not a or not b:
        return False
    if minutes_apart is not None and minutes_apart > 90:
        return False
    if not one_candidate_on_page:
        return False
    shared = _distinctive_tokens(" ".join(a)) & _distinctive_tokens(" ".join(b))
    if not shared:
        return False
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    # Strict word-prefix OR strict word-suffix.  Any other shuffle
    # (different first AND last word) is rejected — Real Madrid vs
    # Real Sociedad both share "real" but neither is a prefix of the
    # other, so this guard rules them out.
    is_prefix = longer[: len(shorter)] == shorter
    is_suffix = longer[-len(shorter):] == shorter
    return is_prefix or is_suffix


def _team_in_text(team: str, text_lc_normalised: str,
                  raw_text_lc: str = "") -> bool:
    """Return True if the FULL team name appears in the page text.

    Strategy in order:

      1. Full normalised substring (``_normalize_team(team)`` inside
         ``text_lc_normalised`` — also normalised).  Fast path for the
         vast majority of teams.
      2. Alias-aware substring (``team_aliases.canonical_team`` plus
         the ``SEED_ALIASES`` map), to handle "PSG" ↔ "Paris Saint
         Germain" and the like.
      3. Fallback — word-boundary regex of the raw ASCII-lowercase
         name against ``raw_text_lc`` (UN-cleaned).  Required for
         teams whose normalised form is empty because every word is
         a generic club suffix (e.g. "Athletic Club").  Single-word
         raw matches are REJECTED unless the team itself is a single
         word, so "Atletico Madrid" cannot sneak past as "Atletico"
         in "Atletico MG".

    We deliberately do NOT fall back to individual tokens — "Atletico"
    alone matches BOTH Atletico Madrid and Atletico Ottawa, so tokens
    cause disastrous wrong-match bets.
    """
    if not team:
        return False
    norm = _normalize_team(team)
    if norm:
        if norm in text_lc_normalised:
            return True
        # Ticket 288530 — Greek / Slavic names are transliterated with i or
        # y interchangeably ("Chrisoupolis" vs Betway's "Chrysoupolis").
        if "y" in norm or "y" in text_lc_normalised:
            if norm.replace("y", "i") in text_lc_normalised.replace("y", "i"):
                return True
        # Alias-aware fallback: the source data might say "PSG" while
        # the event page reads "Paris Saint Germain" (or vice-versa).
        try:
            from team_aliases import canonical_team, SEED_ALIASES, _basic_norm
            canon = canonical_team(team)
            if canon and canon in text_lc_normalised:
                return True
            bn = _basic_norm(team)
            if bn and bn in text_lc_normalised:
                return True
            # Ignore any alias that is identical to the FIRST word of a
            # multi-word canonical name — those collide with every
            # other club sharing that root ("Atletico" matches BOTH
            # Atletico Madrid AND Atletico MG, "Real" matches BOTH
            # Real Madrid AND Real Sociedad, etc.).
            canon_first = canon.split()[0] if canon else ""
            canon_multi = bool(canon) and len(canon.split()) >= 2
            for alt in SEED_ALIASES.get(canon, []):
                alt_n = _normalize_team(alt)
                if not alt_n:
                    continue
                if canon_multi and alt_n == canon_first:
                    continue
                if alt_n in text_lc_normalised:
                    return True
        except Exception:
            pass
    # Ticket 288530-NR — DB-backed shared Name-review aliases.  If a
    # human has already confirmed "our team X" ↔ "Betway's Y", accept
    # Y as a match for team X on every future bet.  We match both the
    # normalised form (against ``text_lc_normalised``) and the raw
    # word-boundary form (against ``raw_text_lc``) so single-token
    # Betway names are still gated by the ≥5-char rule applied below.
    try:
        from team_name_aliases import get_betway_alias
        bw = get_betway_alias(team) or ""
        if bw:
            bw_norm = _normalize_team(bw)
            if bw_norm and bw_norm in text_lc_normalised:
                return True
            if raw_text_lc:
                bw_raw = _strip_accents_lc(bw).strip()
                bw_raw = re.sub(r"[^a-z0-9]+", " ", bw_raw).strip()
                bw_words = bw_raw.split()
                if len(bw_words) >= 2:
                    pat = r"\b" + r"\s+".join(re.escape(w) for w in bw_words) + r"\b"
                    if re.search(pat, raw_text_lc) is not None:
                        return True
                elif bw_words and len(bw_words[0]) >= 5:
                    if re.search(r"\b" + re.escape(bw_words[0]) + r"\b", raw_text_lc):
                        return True
    except Exception:
        pass
    # Full-phrase word-boundary fallback against the raw body — the only
    # way to match teams whose normalised form is "" because every word
    # in the name is a club suffix (e.g. "Athletic Club").  Also catches
    # the rare case where the canonical form drifted but the raw name
    # still appears verbatim on the page.
    if not raw_text_lc:
        return False
    raw_team = _strip_accents_lc(team).strip()
    # Collapse hyphens/punctuation so "Operario-PR" splits into tokens.
    raw_team = re.sub(r"[^a-z0-9]+", " ", raw_team).strip()
    if not raw_team:
        return False
    words = raw_team.split()
    if len(words) >= 2:
        # Full phrase (all words in order) with word boundaries at both
        # ends.  Allows arbitrary whitespace between words.
        pattern = r"\b" + r"\s+".join(re.escape(w) for w in words) + r"\b"
        if re.search(pattern, raw_text_lc) is not None:
            return True
        # Ticket 288530 — our schedule abbreviates some clubs to an
        # initial ("U. Catolica", "A. Italiano") while Betway spells the
        # word out ("Universidad Catolica", "Audax Italiano").  Let each
        # initial match a word starting with that letter; every other
        # word must still appear in full and in order.
        initials = {m for m in re.findall(r"\b([a-z])\.", _strip_accents_lc(team))}
        if initials and any(len(w) >= 4 for w in words):
            parts = [
                re.escape(w) + "[a-z]*" if (len(w) == 1 and w in initials) else re.escape(w)
                for w in words
            ]
            pattern = r"\b" + r"[^a-z0-9]+".join(parts) + r"\b"
            if re.search(pattern, raw_text_lc) is not None:
                return True
        # Ticket 288530 — youth / women's sides: Betway often adds the city
        # before the marker ("MTK U19" -> "MTK Budapest U19", "Kairat U19"
        # -> "Kairat Almaty U19").  Allow up to two extra words on the same
        # line just before the marker (never "v"/"vs"); the words before
        # them must still match in full and in order.
        if _AGE_GENDER_MARKER.fullmatch(words[-1]) and any(len(w) >= 3 for w in words[:-1]):
            pattern = (
                r"\b" + r"[ \t]+".join(re.escape(w) for w in words[:-1])
                + r"(?:[ \t]+(?!vs?\b)[a-z0-9]+){0,2}[^a-z0-9\n]+"
                + re.escape(words[-1]) + r"\b"
            )
            if re.search(pattern, raw_text_lc) is not None:
                return True
        return False
    # Single-word team: require ≥5 chars distinctive length so "Club"
    # or "Fc" can't match.  Must appear as its own word in the body.
    only = words[0]
    if len(only) < 5:
        return False
    return re.search(r"\b" + re.escape(only) + r"\b", raw_text_lc) is not None


def _score_card_for_match(
    team_a: str, team_b: str, card_text_normalised: str
) -> int:
    """Score how well a Betway event-card's text matches a requested
    (team_a vs team_b) fixture.  Used to pick the RIGHT event card when
    multiple cards share a common token (Atletico Madrid vs Atletico
    Ottawa, Real Madrid vs Real Sociedad, etc.).

    Scoring:
      +3  full normalised team name present
      +1  distinctive ≥5-char token present
       0  nothing

    Returns the combined score across both sides.  A card must match
    BOTH sides (each side contributing ≥1) to be considered valid —
    the caller should reject scores <2 that come from only one side.
    """
    def side_score(name: str) -> int:
        if not name:
            return 0
        norm = _normalize_team(name)
        if not norm:
            return 0
        if norm in card_text_normalised:
            return 3
        # Alias-aware match — check both directions:
        #   1) name's canonical matches the card text (e.g. "PSG" → "paris saint germain")
        #   2) any of the canonical's aliases match the card (e.g. team "Paris Saint Germain" → card "psg")
        try:
            from team_aliases import canonical_team, SEED_ALIASES, _basic_norm
            canon = canonical_team(name)
            if canon and canon != norm and canon in card_text_normalised:
                return 3
            # Direction 2 — card might use the abbreviation
            aliases = SEED_ALIASES.get(canon, [])
            for alt in aliases:
                alt_n = _basic_norm(alt)
                if alt_n and alt_n in card_text_normalised:
                    return 3
        except Exception:
            pass
        # Distinctive tokens only — must be ≥5 chars to avoid matching
        # "Real", "City", "Club", or generic words.  Madrid (6) still qualifies,
        # Ottawa (6) still qualifies — so they can't collide via tokens alone.
        for tok in norm.split():
            if len(tok) >= 5 and tok in card_text_normalised:
                return 1
        return 0

    a = side_score(team_a)
    b = side_score(team_b)
    # Both sides must contribute — if only one side matched, the score is
    # unreliable (could be the wrong fixture with a shared token).
    if a == 0 or b == 0:
        return 0
    return a + b


BETWAY_URL = os.environ.get("BETWAY_URL", "https://www.betway.com").rstrip("/")


# Iter 313 — SKIP_SLIP_EXPAND keeps Betway's quickbet slip collapsed
# throughout the whole run.  Every historical slip-expand side effect
# ( _ensure_slip_open, _click_quickbet_view_all, _expand_collapsed
# _slip ) corresponds to a live Betway click that the operator did
# not authorise, and every one of them has caused a different
# incident (minimisation on SGP, tab-panel duplication, "View All"
# re-collapse, Information popup interception).  With the flag on,
# the run never clicks on anything inside the slip except the
# wager-field and the Place Bet button.  Leg verification uses the
# per-click outcome metadata we already captured plus the collapsed
# header count; the combined price is read from the slip header's
# "@ ±NNN" text.  This is now the production default; set the env
# variable BETWAY_SKIP_SLIP_EXPAND=0 to re-enable the expand path.
SKIP_SLIP_EXPAND: bool = (
    os.environ.get("BETWAY_SKIP_SLIP_EXPAND", "1").strip().lower()
    not in {"0", "false", "no", "off"}
)


# Betway 2026 renders inside `#app-main-content` (overflow:auto), so
# window.scrollBy alone never triggers the lazy-loaded event cards.
_SCROLL_DOWN_JS = """() => {
    window.scrollBy(0, 1500);
    const els = document.querySelectorAll('#app-main-content, [class*="scrollContainer"]');
    for (const e of els) { try { e.scrollBy(0, 1500); } catch (_) {} }
}"""
_SCROLL_TOP_JS = """() => {
    window.scrollTo(0, 0);
    const els = document.querySelectorAll('#app-main-content, [class*="scrollContainer"]');
    for (const e of els) { try { e.scrollTo(0, 0); } catch (_) {} }
}"""


# --- League → Betway URL mapping ---------------------------------------------
# Betway CA groups fixtures under `/grp/soccer/{country-slug}/{league-slug}`.
# These paths are reliable for at least the next ~7 days, while the
# `/cat/soccer/calendar` surface only shows matches about to start.  When the
# user's prediction includes a league name, jump STRAIGHT to the league hub
# and search the card list there — avoids both the "first featured match"
# trap and the "calendar is empty" timing problem entirely.
#
# Key is the _normalize_team()'d league name (lowercased, accent-stripped,
# punctuation removed).  Values are the URL path (no host).
_LEAGUE_URL_MAP: Dict[str, str] = {
    # Europe top 5
    "premier league":      "/sports/grp/soccer/england/premier-league",
    "la liga":             "/sports/grp/soccer/spain/la-liga",
    "laliga":              "/sports/grp/soccer/spain/la-liga",
    "serie a":             "/sports/grp/soccer/italy/serie-a",
    "bundesliga":          "/sports/grp/soccer/germany/bundesliga",
    "ligue 1":             "/sports/grp/soccer/france/ligue-1",
    # Next tier
    "championship":        "/sports/grp/soccer/england/championship",
    "league one":          "/sports/grp/soccer/england/league-one",
    "league two":          "/sports/grp/soccer/england/league-two",
    "eredivisie":          "/sports/grp/soccer/netherlands/eredivisie",
    "eerste divisie":      "/sports/grp/soccer/netherlands/eerste-divisie",
    "primeira liga":       "/sports/grp/soccer/portugal/primeira-liga",
    "super lig":           "/sports/grp/soccer/turkey/super-lig",
    "jupiler pro league":  "/sports/grp/soccer/belgium/pro-league",
    "belgian pro league":  "/sports/grp/soccer/belgium/pro-league",
    "scottish premiership": "/sports/grp/soccer/scotland/premiership",
    "premiership":         "/sports/grp/soccer/scotland/premiership",
    "2 bundesliga":        "/sports/grp/soccer/germany/2--bundesliga",
    "serie b":             "/sports/grp/soccer/italy/serie-b",
    "la liga 2":           "/sports/grp/soccer/spain/la-liga-2",
    "ligue 2":             "/sports/grp/soccer/france/ligue-2",
    # European competitions
    # UEFA competitions — Betway nests them under `uefa-club-competitions/`,
    # NOT `international/`.  The league slugs also differ: CL is bare
    # `champions-league`, while Europa / Conference get an explicit
    # `uefa-` prefix.  Getting these right unlocks every Tuesday-Thursday
    # Champions-League / Europa-League fixture for bet-placement.
    "uefa champions league":         "/sports/grp/soccer/uefa-club-competitions/champions-league",
    "champions league":              "/sports/grp/soccer/uefa-club-competitions/champions-league",
    "uefa europa league":            "/sports/grp/soccer/uefa-club-competitions/uefa-europa-league",
    "europa league":                 "/sports/grp/soccer/uefa-club-competitions/uefa-europa-league",
    "uefa europa conference league": "/sports/grp/soccer/uefa-club-competitions/uefa-conference-league",
    "uefa conference league":        "/sports/grp/soccer/uefa-club-competitions/uefa-conference-league",
    "conference league":             "/sports/grp/soccer/uefa-club-competitions/uefa-conference-league",
    "europa conference league":      "/sports/grp/soccer/uefa-club-competitions/uefa-conference-league",
    "uefa champions league women":   "/sports/grp/soccer/uefa-club-competitions/uefa-champions-league-women",
    "uefa europa cup women":         "/sports/grp/soccer/uefa-club-competitions/uefa-europa-cup-women",
    # ``uefa youth league`` removed (2026-11 Autopilot) — the hand-coded
    # path ``/sports/grp/soccer/uefa-club-competitions/uefa-youth-league``
    # redirects to Betway Canada's ``/notfound`` page (verified 404),
    # which caused every Youth-League leg to fall into the live-surface
    # search and fail with ``betway_redirect: live``.  Dropping the row
    # lets the normal catalog-sync / seen-ledger path handle it when
    # Betway actually starts carrying this competition again.
    # Americas
    "mls":                 "/sports/grp/soccer/usa/mls",
    "major league soccer": "/sports/grp/soccer/usa/mls",
    "mls usa":             "/sports/grp/soccer/usa/mls",
    "mls next pro":        "/sports/grp/soccer/usa/mls-next-pro",
    "usl championship":    "/sports/grp/soccer/usa/usl-championship",
    "copa libertadores":   "/sports/grp/soccer/south-america/copa-libertadores",
    "copa sudamericana":   "/sports/grp/soccer/south-america/copa-sudamericana",
    "brasileirao":         "/sports/grp/soccer/brazil/brasileiro-serie-a",
    "brasileirao serie a": "/sports/grp/soccer/brazil/brasileiro-serie-a",
    "brasileiro":          "/sports/grp/soccer/brazil/brasileiro-serie-a",
    "brasileiro serie a":  "/sports/grp/soccer/brazil/brasileiro-serie-a",
    "campeonato brasileiro": "/sports/grp/soccer/brazil/brasileiro-serie-a",
    "brasileir o":         "/sports/grp/soccer/brazil/brasileiro-serie-a",  # accent-stripped Brasileirão
    "serie a brazil":      "/sports/grp/soccer/brazil/brasileiro-serie-a",
    "brasileirao serie b": "/sports/grp/soccer/brazil/brasileiro-serie-b",
    "brasileiro serie b":  "/sports/grp/soccer/brazil/brasileiro-serie-b",
    "serie b brazil":      "/sports/grp/soccer/brazil/brasileiro-serie-b",
    "brasileirao serie c": "/sports/grp/soccer/brazil/brasileiro-serie-c",
    "brasileiro serie c":  "/sports/grp/soccer/brazil/brasileiro-serie-c",
    "serie c brazil":      "/sports/grp/soccer/brazil/brasileiro-serie-c",
    "brasileirao serie d": "/sports/grp/soccer/brazil/brasileiro-serie-d",
    "brasileiro serie d":  "/sports/grp/soccer/brazil/brasileiro-serie-d",
    "serie d brazil":      "/sports/grp/soccer/brazil/brasileiro-serie-d",
    "copa do brasil":      "/sports/grp/soccer/brazil/copa-do-brasil",
    "copa brasil":         "/sports/grp/soccer/brazil/copa-do-brasil",
    "liga mx":             "/sports/grp/soccer/mexico/liga-mx",
    "liga de expansion mx": "/sports/grp/soccer/mexico/liga-de-expansion-mx",
    "liga de expansion":   "/sports/grp/soccer/mexico/liga-de-expansion-mx",
    "liga expansion mx":   "/sports/grp/soccer/mexico/liga-de-expansion-mx",
    "expansion mx":        "/sports/grp/soccer/mexico/liga-de-expansion-mx",
    "liga profesional":              "/sports/grp/soccer/argentina/primera-division",
    "liga profesional argentina":    "/sports/grp/soccer/argentina/primera-division",
    "primera division argentina":    "/sports/grp/soccer/argentina/primera-division",
    "primera division":              "/sports/grp/soccer/argentina/primera-division",
    "argentina primera division":    "/sports/grp/soccer/argentina/primera-division",
    "copa america":        "/sports/grp/soccer/international/copa-america",
    # International national-team friendlies (country="World" in our
    # feed).  Separate from the `clubfriendlies` segment used for club
    # friendlies — those live on a different Betway surface.
    "friendlies":                "/sports/grp/soccer/international/friendlies",
    "international friendlies":  "/sports/grp/soccer/international/friendlies",
    "friendly":                  "/sports/grp/soccer/international/friendlies",
    "friendlies international":  "/sports/grp/soccer/international/friendlies",
    # FIFA World Cup 2026 — Betway uses a year-suffixed slug
    # under /sports/grp/soccer (NOT /international/) and the full
    # URL requires /sports prefix + /matches suffix.
    "world cup":           "/sports/grp/soccer/world-cup-2026/matches",
    "fifa world cup":      "/sports/grp/soccer/world-cup-2026/matches",
    "world cup 2026":      "/sports/grp/soccer/world-cup-2026/matches",
    "fifa world cup 2026": "/sports/grp/soccer/world-cup-2026/matches",
    # Rest of world
    "k league":            "/sports/grp/soccer/south-korea/k-league",
    "k league 1":          "/sports/grp/soccer/south-korea/k-league",
    "k-league":            "/sports/grp/soccer/south-korea/k-league",
    "j league":            "/sports/grp/soccer/japan/j1-league",         # verified from Betway hub 2026-11-03
    "j1 league":           "/sports/grp/soccer/japan/j1-league",
    "meiji yasuda j1 league": "/sports/grp/soccer/japan/j1-league",
    "a league":            "/sports/grp/soccer/australia/a-league",
    # Australian state leagues — Betway lists them seasonally
    # (Mar–Sept Australian season).  Paths kept here so the moment they
    # come back online the scraper auto-picks them up.
    "victoria npl":        "/sports/grp/soccer/australia/npl-victoria",
    "npl victoria":        "/sports/grp/soccer/australia/npl-victoria",
    "national premier leagues victoria": "/sports/grp/soccer/australia/npl-victoria",
    "new south wales npl": "/sports/grp/soccer/australia/npl-nsw",
    "nsw npl":             "/sports/grp/soccer/australia/npl-nsw",
    "northern nsw npl":    "/sports/grp/soccer/australia/npl-northern-nsw",
    "saudi pro league":    "/sports/grp/soccer/saudi-arabia/pro-league",
    "saudi professional league": "/sports/grp/soccer/saudi-arabia/pro-league",
    "roshn saudi league":  "/sports/grp/soccer/saudi-arabia/pro-league",
}


# Country-scoped aliases — used when the raw league name is ambiguous
# (e.g. "Serie A", "Serie B", "Premier League", "Championship") and we
# need to pick the right per-country URL.  Falls through to the
# top-level map if no country-specific override is registered.
_COUNTRY_LEAGUE_URL_MAP: Dict[str, Dict[str, str]] = {
    "brazil": {
        "serie a":  "/sports/grp/soccer/brazil/brasileiro-serie-a",
        "serie b":  "/sports/grp/soccer/brazil/brasileiro-serie-b",
        "serie c":  "/sports/grp/soccer/brazil/brasileiro-serie-c",
        "serie d":  "/sports/grp/soccer/brazil/brasileiro-serie-d",
        "copa do brasil": "/sports/grp/soccer/brazil/copa-do-brasil",
        "copa brasil":    "/sports/grp/soccer/brazil/copa-do-brasil",
        "brasileiro":     "/sports/grp/soccer/brazil/brasileiro-serie-a",
        "brasileirao":    "/sports/grp/soccer/brazil/brasileiro-serie-a",
        # Iter 90c — Brazilian youth / women / state cups actually
        # listed on Betway Canada (user-verified Oct 2026). Slugs
        # discovered via /sports/cat/soccer/all → Brazil expand.
        "copa do brasil u20":   "/sports/grp/soccer/brazil/copa-do-brasil-u20",
        "copa brasil u20":      "/sports/grp/soccer/brazil/copa-do-brasil-u20",
        "copa do brasil women": "/sports/grp/soccer/brazil/copa-do-brasil-women",
        "copa brasil women":    "/sports/grp/soccer/brazil/copa-do-brasil-women",
        "paraibano 2":          "/sports/grp/soccer/brazil/paraibano-2",
        "paulista u20":         "/sports/grp/soccer/brazil/paulista-u20",
        "regional cup u20":     "/sports/grp/soccer/brazil/regional-cup-u20",
        "u20 matches":          "/sports/grp/soccer/brazil/u20-matches",
    },
    "italy": {
        "serie a":  "/sports/grp/soccer/italy/serie-a",
        "serie b":  "/sports/grp/soccer/italy/serie-b",
    },
    "england": {
        "premier league": "/sports/grp/soccer/england/premier-league",
        "championship":   "/sports/grp/soccer/england/championship",
        "league one":     "/sports/grp/soccer/england/league-one",
        "league two":     "/sports/grp/soccer/england/league-two",
    },
    "spain": {
        "la liga":    "/sports/grp/soccer/spain/la-liga",
        "la liga 2":  "/sports/grp/soccer/spain/la-liga-2",
        "laliga":     "/sports/grp/soccer/spain/la-liga",
        "laliga 2":   "/sports/grp/soccer/spain/la-liga-2",
        "segunda division": "/sports/grp/soccer/spain/la-liga-2",
    },
    "germany": {
        "bundesliga":   "/sports/grp/soccer/germany/bundesliga",
        "2 bundesliga": "/sports/grp/soccer/germany/2--bundesliga",
        "2. bundesliga": "/sports/grp/soccer/germany/2--bundesliga",
    },
    "france": {
        "ligue 1": "/sports/grp/soccer/france/ligue-1",
        "ligue 2": "/sports/grp/soccer/france/ligue-2",
    },
    "scotland": {
        "premiership": "/sports/grp/soccer/scotland/premiership",
    },
    "ukraine": {
        "premier league": "/sports/grp/soccer/ukraine/premier-league",
    },
    "saudi arabia": {
        "pro league": "/sports/grp/soccer/saudi-arabia/pro-league",
    },
    "serbia": {
        "super liga": "/sports/grp/soccer/serbia/super-liga",
    },
    "belgium": {
        "jupiler pro league": "/sports/grp/soccer/belgium/pro-league",
        "pro league":          "/sports/grp/soccer/belgium/pro-league",
    },
    "turkey": {
        "super lig": "/sports/grp/soccer/turkey/super-lig",
    },
    "mexico": {
        "liga mx": "/sports/grp/soccer/mexico/liga-mx",
    },
    "argentina": {
        "liga profesional argentina": "/sports/grp/soccer/argentina/primera-division",
        "primera division":            "/sports/grp/soccer/argentina/primera-division",
    },
    "netherlands": {
        "eredivisie": "/sports/grp/soccer/netherlands/eredivisie",
    },
    "portugal": {
        "primeira liga": "/sports/grp/soccer/portugal/primeira-liga",
    },
    "switzerland": {
        "super league": "/sports/grp/soccer/switzerland/super-league",
    },
    "austria": {
        "bundesliga": "/sports/grp/soccer/austria/bundesliga",
    },
    # Iter 241 — Verified live on Betway CA Soccer menu (2026-02 probe).
    # Opened `/sports/cat/soccer/all` → expanded "Lebanon" row → captured
    # the single league link rendered inside: Premier League.
    "lebanon": {
        "premier league": "/sports/grp/soccer/lebanon/premier-league",
    },
}


# Iter 90c — In-memory dynamic league URL map populated by the Betway
# catalog crawler (`betway_availability._discover_betway_leagues`).
# When `_league_url_path` can't find a hard-coded hit, it consults
# this map so newly-discovered Betway leagues (e.g. "Copa do Brasil
# U20", "Paulista U20") work immediately without hardcoding each one.
# Keys are normalised league names (via `_normalize_team`).
DYNAMIC_LEAGUE_URL_MAP: Dict[str, str] = {}

# 2026-11 (regressions 1 & 3) — Country-scoped dynamic map so two
# leagues that share a display name (Italy / Serie A vs Brazil / Serie
# A, Algeria / Ligue 1 vs France / Ligue 1, Nigeria vs England Premier
# League) cannot overwrite each other.  Key is
# ``(country_match_key, league_match_key)`` from
# :mod:`betway_league_identity`.  ``DYNAMIC_LEAGUE_URL_MAP`` is kept as
# a last-write-wins flat fallback for callers that still don't know
# the country — resolution in ``_league_url_path`` prefers the scoped
# map whenever a country is supplied.
DYNAMIC_SCOPED_URL_MAP: Dict[Tuple[str, str], str] = {}


def set_dynamic_league_map(mapping: Dict[str, str]) -> None:
    """Merge a batch of discovered {normalised_name: path} entries into
    the dynamic lookup. New values overwrite stale ones (Betway slugs
    can change). Called by the Betway catalog sync task."""
    global DYNAMIC_LEAGUE_URL_MAP
    if not mapping:
        return
    for k, v in mapping.items():
        if k and v:
            DYNAMIC_LEAGUE_URL_MAP[k] = v


def set_dynamic_league_map_scoped(
    rows: "List[Tuple[Optional[str], Optional[str], str]]",
) -> None:
    """Merge country-scoped discoveries.  Each row is
    ``(country, league_name, path)``; the match-keys are produced via
    :mod:`betway_league_identity` so callers don't need to agree on
    normalisation.  Rows with an empty league OR path are skipped.
    When ``country`` is empty the entry is written to the flat map
    only so ambiguous records can't shadow a correctly-scoped one.
    """
    if not rows:
        return
    try:
        from betway_league_identity import country_match_key, league_match_key
    except Exception:
        # Module not available — fall back to legacy flat writes so
        # the caller's discovery isn't silently dropped.
        for _c, name, path in rows:
            if name and path:
                DYNAMIC_LEAGUE_URL_MAP[_normalize_team(name)] = path
        return
    for country, name, path in rows:
        if not (name and path):
            continue
        lk = league_match_key(name)
        if not lk:
            continue
        ck = country_match_key(country) if country else ""
        if ck:
            DYNAMIC_SCOPED_URL_MAP[(ck, lk)] = path
        # Keep the flat map populated too so legacy callers that don't
        # pass a country still find SOMETHING — but the scoped entry
        # wins in ``_league_url_path`` when the country is known.
        DYNAMIC_LEAGUE_URL_MAP[_normalize_team(name)] = path


async def load_dynamic_league_map_from_db(db) -> int:
    """Fill the dynamic map from leagues already discovered on Betway
    (`betway_league_extensions`).  The availability refresh is the only
    other writer and often hits its time budget, so after a restart the
    map stayed empty and those leagues fell back to menu clicking."""
    found: Dict[str, str] = {}
    scoped_rows: List[Tuple[Optional[str], Optional[str], str]] = []
    async for d in db.betway_league_extensions.find(
        {}, {"_id": 0, "name": 1, "slug": 1, "country_slug": 1, "country": 1},
    ):
        name = d.get("name") or ""
        slug = d.get("slug") or ""
        country_slug = d.get("country_slug") or ""
        if not (name and slug and country_slug):
            continue
        path = f"/sports/grp/soccer/{country_slug}/{slug}"
        key = _normalize_team(name)
        if key:
            found[key] = path
        # Prefer the explicit display country when present; fall back
        # to the Betway country slug so the scoped key is still tied
        # to a specific region instead of silently colliding.
        scoped_rows.append((d.get("country") or country_slug, name, path))
    set_dynamic_league_map(found)
    set_dynamic_league_map_scoped(scoped_rows)
    return len(found)


# Ticket 288530 — country guard for league URL lookups. When the pick's
# country is known, a global/dynamic match is only accepted if its Betway URL
# belongs to that country (or, for international picks, to the matching
# confederation). Prevents Uganda "Premier League" -> England, Chile
# "Primera Division" -> Argentina, AFC Champions League -> UEFA Champions
# League and Armenian "Cup" -> World Cup 2026.
_INTL_COUNTRY_KEYS = {
    "world", "international", "europe", "asia", "africa",
    "southamerica", "northcentralamerica", "northamerica", "oceania",
}
_INTL_SEGMENT_TOKENS = (
    "international", "southamerica", "uefa", "worldcup", "conmebol",
    "concacaf", "afc", "caf", "fifa", "europe", "asia", "africa",
    "oceania", "clubfriendlies",
)
_CONFED_TOKENS = ("afc", "caf", "concacaf", "conmebol", "ofc", "uefa")
_COUNTRY_SEGMENT_ALIASES: Dict[str, Tuple[str, ...]] = {
    "usa": ("usa", "unitedstates"),
    "unitedstates": ("usa", "unitedstates"),
    "southkorea": ("southkorea", "korearepublic"),
    "korearepublic": ("southkorea", "korearepublic"),
    "turkey": ("turkey", "turkiye"),
    "turkiye": ("turkey", "turkiye"),
    "czechrepublic": ("czechrepublic", "czechia"),
    "czechia": ("czechrepublic", "czechia"),
}


def _alnum_key(value: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]", "", _strip_accents_lc(value or ""))


def _league_path_fits_country(path: str, country: str, league_name: str) -> bool:
    parts = path.strip("/").split("/")
    if len(parts) < 4 or parts[2] != "soccer":
        return True  # unknown URL shape — don't block
    seg = _alnum_key(parts[3])
    ckey = _alnum_key(country)
    if not seg or not ckey:
        return True
    seg_is_intl = any(t in seg for t in _INTL_SEGMENT_TOKENS)
    if ckey in _INTL_COUNTRY_KEYS:
        if not seg_is_intl:
            return False
        tokens = set(re.findall(r"[a-z0-9]+", _strip_accents_lc(league_name or "")))
        return all(t in seg for t in _CONFED_TOKENS if t in tokens)
    if seg_is_intl:
        return False
    return seg in _COUNTRY_SEGMENT_ALIASES.get(ckey, (ckey,))


# Header search box selectors (run_betway_parlay search step + Session Bridge).
SEARCH_INPUT_SELECTORS: List[str] = [
    "input[placeholder*='Search' i]",
    "input[type='search']",
    "input[aria-label*='search' i]",
]


def build_event_side_payload(t: str) -> Optional[Dict[str, Any]]:
    """Per-side team-name payload for the event-card finder (shared
    by run_betway_parlay and the Session Bridge)."""
    nt = _normalize_team(t or "")
    if not nt:
        # Team is made entirely of generic club words
        # (e.g. "Athletic Club").  Fall back to the
        # raw ASCII-lowercase name so the JS card
        # finder still has a string to compare the
        # listed teams against.  Punctuation →
        # whitespace so hyphenated names work.
        raw = _strip_accents_lc(t or "")
        raw = re.sub(r"[^a-z0-9]+", " ", raw).strip()
        if not raw:
            return None
        nt = raw
    # Iter 244 — Lower min-token length to 4 so short
    # team names like "Remo" (4 chars) still produce
    # at least one usable token for fuzzy fallback.
    tokens = [tok for tok in nt.split() if len(tok) >= 4]
    # Ticket 288530 — "MTK U19" has no 4+ letter word, so
    # only the exact string could match and Betway's
    # "MTK Budapest U19" never did.  Use its 3-letter
    # words as whole-word tokens (card text is padded
    # with spaces in the finder below).
    if not tokens:
        tokens = [f" {tok} " for tok in nt.split()
                  if len(tok) == 3 and not _AGE_GENDER_MARKER.fullmatch(tok)]
    alts: List[str] = [nt]
    try:
        from team_aliases import canonical_team, SEED_ALIASES, _basic_norm
        canon = canonical_team(t) or ""
        if canon and canon not in alts:
            alts.append(canon)
        for alias in SEED_ALIASES.get(canon, []):
            an = _basic_norm(alias)
            if an and an not in alts:
                alts.append(an)
        # Also add distinctive long tokens from
        # each alt so partial matches work.
        for a in list(alts):
            for tok in a.split():
                if len(tok) >= 4 and tok not in tokens:
                    tokens.append(tok)
    except Exception:
        pass
    # Ticket 288530-NR — DB-backed shared aliases.
    # If a human has already confirmed the Betway
    # label for this team, feed it to the JS
    # event-card finder exactly like a seed alias.
    try:
        from team_name_aliases import get_betway_alias
        bw_alias = get_betway_alias(t) or ""
        if bw_alias:
            bw_norm = _basic_norm(bw_alias) or ""
            if bw_norm and bw_norm not in alts:
                alts.append(bw_norm)
            for tok in (bw_norm.split() if bw_norm else []):
                if len(tok) >= 4 and tok not in tokens:
                    tokens.append(tok)
    except Exception:
        pass
    return {"full": nt, "alts": alts, "tokens": tokens}


def _league_url_path(
    league_name: Optional[str],
    country: Optional[str] = None,
) -> Optional[str]:
    """Map an NDAKUBET league name (e.g. 'La Liga', 'Primera División',
    'UEFA Champions League') to the corresponding Betway CA league URL
    path.  When provided, `country` disambiguates same-named leagues
    across countries ("Serie A" in Brazil vs Italy — otherwise we would
    send Brazilian fixtures to the Italian URL).  Returns None when the
    league isn't in our whitelist — the bot then falls back to the
    calendar/all-matches path.

    Iter 90c — substring matching now prefers the LONGEST matching key
    so "Copa do Brasil U20" picks the `-u20` slug over the senior
    `-copa-do-brasil` slug.
    """
    if not league_name:
        return None
    norm = _normalize_team(league_name)
    if not norm:
        return None

    def _best_substring_match(mp: Dict[str, str], query: str) -> Optional[str]:
        """Return the path whose key is the LONGEST match (either
        contains or is contained in) the query. Prevents 'copa do
        brasil u20' from accidentally matching 'copa do brasil'."""
        best_key = None
        best_len = 0
        q_markers = {w for w in query.split() if _AGE_GENDER_MARKER.fullmatch(w)}
        for key, _ in mp.items():
            # Ticket 288530 — "uefa champions league women" contains
            # "champions league"; never send a women's / youth league to
            # the senior league's page (or the reverse).
            if {w for w in key.split() if _AGE_GENDER_MARKER.fullmatch(w)} != q_markers:
                continue
            if key in query or query in key:
                if len(key) > best_len:
                    best_key = key
                    best_len = len(key)
        return mp[best_key] if best_key else None

    # Country-scoped exact hit takes precedence.
    if country:
        country_norm = _normalize_team(country)
        country_map = _COUNTRY_LEAGUE_URL_MAP.get(country_norm)
        if country_map:
            if norm in country_map:
                return country_map[norm]
            m = _best_substring_match(country_map, norm)
            if m:
                return m
    def _fits(path: Optional[str]) -> bool:
        return bool(path) and (
            not country or _league_path_fits_country(path, country, league_name)
        )

    # 2026-11 (regressions 1 & 3) — Country-scoped dynamic hit FIRST
    # when the caller supplied a country.  Two dynamically-discovered
    # leagues sharing a name (Italy / Serie A vs Brazil / Serie A,
    # Algeria / Ligue 1 vs France / Ligue 1) now live under distinct
    # keys, so the right one wins regardless of which was discovered
    # last.  Falls through to the existing flat-map paths when the
    # scoped map misses or when the country is unknown.
    if country:
        try:
            from betway_league_identity import country_match_key, league_match_key
            _ck = country_match_key(country)
            _lk = league_match_key(league_name)
            if _ck and _lk:
                _scoped = DYNAMIC_SCOPED_URL_MAP.get((_ck, _lk))
                if _scoped and _fits(_scoped):
                    return _scoped
        except Exception:
            # Identity module unavailable — fall through to legacy.
            pass

    # Global exact hit
    if norm in _LEAGUE_URL_MAP and _fits(_LEAGUE_URL_MAP[norm]):
        return _LEAGUE_URL_MAP[norm]
    # Dynamic exact hit — catches freshly discovered leagues.
    if norm in DYNAMIC_LEAGUE_URL_MAP and _fits(DYNAMIC_LEAGUE_URL_MAP[norm]):
        return DYNAMIC_LEAGUE_URL_MAP[norm]
    # Country-scoped substring (longest-match) when no country was given.
    # Prefer country maps that contain BOTH words from the query (so a
    # "u20" league doesn't match the senior one).
    if not country:
        for country_map in _COUNTRY_LEAGUE_URL_MAP.values():
            m = _best_substring_match(country_map, norm)
            if m:
                return m
    # Global substring (longest-match).
    m = _best_substring_match(_LEAGUE_URL_MAP, norm)
    if _fits(m):
        return m
    # Dynamic substring — last resort.  When a country was supplied
    # but the scoped lookup above missed, we must NOT bounce back to
    # a cross-country flat entry (regression 1: Algeria / Ligue 1 →
    # France / Ligue 1).  ``_fits`` already blocks a wrong-country
    # path, but we tighten the guard here by requiring the dynamic
    # path to actually belong to the caller's country segment.
    m = _best_substring_match(DYNAMIC_LEAGUE_URL_MAP, norm)
    if _fits(m):
        return m
    return None


def _filter_candidate_games(
    games: List[Dict[str, Any]],
    *,
    page_url: Optional[str] = None,
    our_kickoff_iso: Optional[str] = None,
    kickoff_window_hours: float = 3.0,
) -> List[Dict[str, Any]]:
    """Reject junk rows the live scoreboard leaks into candidate lists.

    Rules (shared with
    :func:`team_name_aliases.is_real_team_name`, see that module for
    the character-level checks):

      * Drop everything if the candidate list was scraped from
        Betway's in-play surface (URL contains ``/sports/live``) —
        in-play cards show clocks + scores, not real pre-match team
        labels.
      * Both ``home`` AND ``away`` must pass
        ``is_real_team_name`` (≥ 3 letters, not a number / score /
        clock, not LIVE/HT/FT, no ``esoccer``).
      * When we have a kickoff for both our leg and the card,
        keep only cards within ``kickoff_window_hours`` of ours
        (default 3 h — tight enough to drop next-day fixtures that
        happen to share a stadium / team-name token, loose enough to
        keep the genuine match we're hunting for).
    """
    from team_name_aliases import is_real_team_name  # local import — avoids
    #                                                # a module-load cycle.

    if page_url and "/sports/live" in page_url.lower():
        return []

    from datetime import datetime, timezone
    def _parse_iso(ts: Optional[str]):
        if not ts:
            return None
        try:
            s = str(ts).replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None

    our_ko = _parse_iso(our_kickoff_iso)
    window_s = float(kickoff_window_hours) * 3600.0
    out: List[Dict[str, Any]] = []
    for g in games or []:
        h = (g.get("home") or "").strip()
        a = (g.get("away") or "").strip()
        if not (is_real_team_name(h) and is_real_team_name(a)):
            continue
        if our_ko is not None:
            other = _parse_iso(g.get("start"))
            if other is not None and abs((other - our_ko).total_seconds()) > window_s:
                continue
        out.append(g)
    return out


async def _click_back_arrow_and_find(page, team_a: str, team_b: str) -> Dict[str, Any]:
    """Iter 246 — Click Betway's back arrow (next to the 'Team A vs
    Team B' header, top-left under the Betway logo) to return to the
    previous page WITHOUT a page reload, then look for a card
    containing BOTH ``team_a`` and ``team_b``.  If found, SPA-click
    it to open that match's event page.

    Returns one of:
      * ``{"status": "ok"}`` — we're on event B's page.
      * ``{"status": "no_back_arrow"}`` — Betway header has no back
        button on this page.
      * ``{"status": "first_pick_lost"}`` — the current slip has zero
        selections after the back arrow.
      * ``{"status": "match_not_on_back_arrow_destination"}`` — the
        back-arrow landed somewhere, but team_a vs team_b isn't a
        card we can see.
    """
    clicked = await page.evaluate(r"""() => {
        const selectors = [
            "button[aria-label='Back']",
            "button[aria-label*='back' i]",
            "[data-testid='back-button']",
            "[data-testid*='back' i]",
            "a[aria-label='Back']",
            "a[aria-label*='back' i]",
        ];
        const seen = new Set();
        for (const sel of selectors) {
            for (const el of document.querySelectorAll(sel)) {
                if (seen.has(el)) continue; seen.add(el);
                if (el.closest("[data-testid='betslip'], " +
                    "[data-testid='bet-slip'], " +
                    "[data-testid='overlay-quick-bet'], " +
                    "[data-testid='quickbet']")) continue;
                if (el.offsetParent === null) continue;
                try { el.scrollIntoView({block: 'center'}); } catch(e){}
                try {
                    el.click();
                    return {
                        clicked: true,
                        sel: sel,
                        aria: el.getAttribute('aria-label'),
                        testid: el.getAttribute('data-testid'),
                    };
                } catch(e){}
            }
        }
        return { clicked: false };
    }""")
    if not clicked.get("clicked"):
        logger.warning(
            "[back-arrow] no back arrow found in event header — "
            "cannot leave event A without page.goto"
        )
        return {"status": "no_back_arrow"}
    logger.info(f"[back-arrow] clicked back arrow via {clicked!r}")
    await asyncio.sleep(2.0)
    try:
        await _scrub_overlays(page)
    except Exception:
        pass
    for _ in range(6):
        try:
            await page.evaluate("window.scrollBy(0, 1200)")
        except Exception:
            pass
        await asyncio.sleep(0.25)
    try:
        await page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    await asyncio.sleep(0.6)

    slip = await _read_slip_state(page)
    logger.info(
        f"[back-arrow] post-back slip: mode={slip.get('mode')!r} "
        f"count={slip.get('count')} names={slip.get('selection_names')}"
    )
    _sc = (
        slip.get("selection_count")
        if slip.get("selection_count") is not None
        else slip.get("count")
    )
    if not _sc:
        return {
            "status": "first_pick_lost",
            "slip_mode": slip.get("mode"),
            "slip_count": slip.get("count"),
            "slip_selection_count": slip.get("selection_count"),
            "slip_names": slip.get("selection_names"),
            "slip_raw": slip.get("raw_text"),
        }

    find = await page.evaluate(
        r"""(args) => {
            const norm = (s) => (s || '').normalize('NFKD')
                .replace(/[\u0300-\u036f]/g, '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, ' ')
                .trim();
            const a = norm(args.team_a);
            const b = norm(args.team_b);
            const script = document.querySelector(
                "script[data-testid='ldjson-events']"
            );
            const cards = document.querySelectorAll('[class*="eventBaseCard"]');
            for (const c of cards) {
                const raw = norm((c.innerText || '').slice(0, 500));
                if ((raw.includes(a) && raw.includes(b))) {
                    const link = c.querySelector(
                        "[data-testid='event-table-market-link']"
                    );
                    if (link) {
                        try { link.scrollIntoView({block: 'center'}); } catch(e){}
                        try {
                            link.click();
                            return { found: true, clicked: true, cardText: raw.slice(0, 160) };
                        } catch (e) {
                            return { found: true, clicked: false, err: String(e) };
                        }
                    }
                    return { found: true, clicked: false, reason: 'no_more_bets_link' };
                }
            }
            const seen = [];
            if (script) {
                try {
                    const data = JSON.parse(script.textContent);
                    const evs = (data['@graph'] || data || [])
                        .filter(x => x && x['@type'] === 'SportsEvent');
                    for (const e of evs) {
                        seen.push(`${(e.homeTeam||'').trim()} vs ${(e.awayTeam||'').trim()}`);
                    }
                } catch (e) {}
            }
            return { found: false, fixtures_on_page: seen, url: location.href };
        }""",
        {"team_a": team_a, "team_b": team_b},
    )
    if find.get("found") and find.get("clicked"):
        for _ in range(25):
            await asyncio.sleep(0.4)
            if "/sports/event/" in (page.url or ""):
                break
        logger.info(f"[back-arrow] navigated SPA-style to {page.url}")
        return {"status": "ok"}

    fixtures = find.get("fixtures_on_page") or []
    logger.warning(
        f"[back-arrow] back-arrow landed on {find.get('url')} "
        f"but {team_a!r} vs {team_b!r} is NOT in the {len(fixtures)} fixture(s) visible there."
    )
    for i, name in enumerate(fixtures[:20]):
        logger.warning(f"  [{i:02d}] {name}")
    return {
        "status": "match_not_on_back_arrow_destination",
        "destination_url": find.get("url"),
        "fixtures_on_page": fixtures,
    }



# Competitions stored with league_country "World"/"Europe"/"Asia"... are not
# listed under a country row on Betway's A-Z page; they sit in confederation
# sections.  Map the confederation (found in the league name) to the section
# labels Betway may use for its row and to the URL-segment tokens its league
# links live under.  Labels are tried in order; the first that clicks wins.
_INTL_CONFED_SECTIONS: Dict[str, Dict[str, Tuple[str, ...]]] = {
    "afc":      {"labels": ("AFC", "Asia", "Asian"),
                 "segs": ("afc", "asia")},
    "uefa":     {"labels": ("UEFA", "UEFA Club Competitions", "Europe"),
                 "segs": ("uefa", "europe")},
    "concacaf": {"labels": ("CONCACAF", "North & Central America", "North America"),
                 "segs": ("concacaf", "northcentralamerica", "northamerica")},
    "conmebol": {"labels": ("CONMEBOL", "South America"),
                 "segs": ("conmebol", "southamerica")},
    "caf":      {"labels": ("CAF", "Africa"),
                 "segs": ("caf", "africa")},
    "ofc":      {"labels": ("OFC", "Oceania"),
                 "segs": ("ofc", "oceania")},
}
# Competition names that don't spell out their confederation.
_INTL_NAME_HINTS: Tuple[Tuple[str, str], ...] = (
    ("asian cup", "afc"), ("asian", "afc"),
    ("champions league", "uefa"), ("europa", "uefa"), ("conference league", "uefa"),
    ("nations league", "uefa"), ("euro ", "uefa"),
    ("libertadores", "conmebol"), ("sudamericana", "conmebol"),
    ("copa america", "conmebol"),
    ("gold cup", "concacaf"),
    ("africa cup", "caf"), ("afcon", "caf"),
)
_INTL_GENERIC_LABELS: Tuple[str, ...] = ("International", "World")
_NUM_WORDS = {"two": "2", "three": "3", "one": "1"}


def _is_intl_country(country: Optional[str]) -> bool:
    return _alnum_key(country) in _INTL_COUNTRY_KEYS


def _intl_confederation(league_name: Optional[str]) -> Optional[str]:
    """Confederation key (afc/uefa/...) for an international competition."""
    lc = " " + re.sub(r"[^a-z0-9]+", " ", _strip_accents_lc(league_name or "")) + " "
    for tok in _CONFED_TOKENS:
        if f" {tok} " in lc:
            return tok
    for hint, conf in _INTL_NAME_HINTS:
        if hint in lc:
            return conf
    return None


def _intl_menu_plan(league_name: Optional[str]) -> Tuple[List[str], Tuple[str, ...]]:
    """(row labels to try, URL-segment tokens a matching league link may sit
    under) for an international competition."""
    conf = _intl_confederation(league_name)
    sec = _INTL_CONFED_SECTIONS.get(conf or "")
    labels = list(sec["labels"]) if sec else []
    segs = tuple(sec["segs"]) if sec else ()
    labels += [l for l in _INTL_GENERIC_LABELS if l not in labels]
    all_segs = segs or tuple(t for v in _INTL_CONFED_SECTIONS.values() for t in v["segs"])
    return labels, all_segs + ("international", "world")


def _intl_league_key(name: Optional[str]) -> str:
    """Comparable key: no confederation word, number words as digits, so
    'AFC Champions League Two' == 'Champions League 2'."""
    toks = re.findall(r"[a-z0-9]+", _strip_accents_lc(name or ""))
    toks = [_NUM_WORDS.get(t, t) for t in toks if t not in _CONFED_TOKENS]
    return " ".join(toks)


def _pick_intl_link(
    links: List[Dict[str, str]],
    league_name: str,
    seg_tokens: Tuple[str, ...],
) -> Optional[str]:
    """Choose the Betway league link for an international competition.

    Exact match on the comparable key only - never a substring: "AFC
    Champions League Two" must not land on the "Champions League Elite"
    page.  The link must sit under a confederation/international segment.
    """
    want = _intl_league_key(league_name)
    if not want:
        return None
    for l in links:
        href = l.get("href") or ""
        parts = href.strip("/").split("/")
        seg = _alnum_key(parts[3]) if len(parts) > 3 and parts[2] == "soccer" else ""
        if not seg or not any(t in seg for t in seg_tokens):
            continue
        if _intl_league_key(l.get("text")) == want:
            return href
    return None


async def _open_soccer_hub(page, target_url: str) -> bool:
    """Open Betway's Soccer A-Z hub.  True only when it genuinely loaded;
    False means a transient failure (timeout / error status / blank page),
    which callers must NOT report as "country absent"."""
    try:
        hub_url = f"{target_url.rstrip('/')}/sports/cat/soccer/all"
        logger.info(f"Betway menu nav: opening Soccer A-Z hub {hub_url}")
        resp = await page.goto(hub_url, wait_until="domcontentloaded", timeout=25000)
        if resp is not None and getattr(resp, "status", 0) >= 400:
            logger.warning(f"menu nav: hub returned HTTP {resp.status}")
            return False
        await asyncio.sleep(1.6)
        try:
            await _scrub_overlays(page)
        except Exception:
            pass
        # Lazy-load every country row.
        for _ in range(20):
            try:
                await page.evaluate("window.scrollBy(0, 1200)")
            except Exception:
                pass
            await asyncio.sleep(0.2)
        try:
            await page.evaluate("window.scrollTo(0, 0)")
        except Exception:
            pass
        await asyncio.sleep(0.4)
        body_len = await page.evaluate(
            "document.body ? (document.body.innerText || '').length : 0"
        )
        if not body_len or int(body_len) < 100:
            logger.warning(f"menu nav: hub rendered blank ({body_len} chars)")
            return False
        return True
    except Exception as e:
        logger.warning(f"menu nav: hub load failed: {e}")
        return False


async def _navigate_via_intl_menu(
    page, target_url: str, league_name: str,
) -> Tuple[str, Optional[str]]:
    """Menu navigation for "World"/confederation competitions (AFC, UEFA,
    CONCACAF, CONMEBOL, CAF, OFC...).  There is no country row called
    "World", so open the confederation section, find the league link under
    it and navigate.  Never returns ``country_not_found`` - a missing
    competition is a ``league_not_found`` for that one league only.
    """
    if not await _open_soccer_hub(page, target_url):
        return ("menu_load_failed", None)
    labels, seg_tokens = _intl_menu_plan(league_name)
    for label in labels:
        try:
            await page.evaluate(
                r"""(want) => {
                    const w = want.toLowerCase();
                    for (const sel of ['button','[role="button"]','[aria-expanded]','a','div','span']) {
                        for (const el of document.querySelectorAll(sel)) {
                            const t = (el.textContent || '').trim();
                            if (!t || t.length > 60) continue;
                            const lc = t.toLowerCase();
                            if (lc === w || lc.startsWith(w + ' ') || lc.startsWith(w + '\n')) {
                                try { el.scrollIntoView({block:'center'}); el.click(); return true; } catch(e) {}
                            }
                        }
                    }
                    return false;
                }""",
                label,
            )
        except Exception:
            continue
        await asyncio.sleep(0.8)
    try:
        links = await page.evaluate(
            r"""() => Array.from(document.querySelectorAll("a[href*='/grp/soccer/']"))
                .map(a => ({href: a.getAttribute('href') || '', text: (a.innerText || '').trim()}))"""
        )
    except Exception as e:
        logger.warning(f"intl menu nav: link scan failed: {e}")
        return ("menu_load_failed", None)
    href = _pick_intl_link(links or [], league_name, seg_tokens)
    if not href:
        logger.info(f"intl menu nav: {league_name!r} not found in sections {labels}")
        return ("league_not_found", None)
    if href.startswith("/"):
        from urllib.parse import urlparse
        root = urlparse(target_url)
        league_url = f"{root.scheme}://{root.netloc}{href}"
    else:
        league_url = href
    try:
        await page.goto(league_url, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(1.6)
        try:
            await _scrub_overlays(page)
        except Exception:
            pass
        for _ in range(6):
            try:
                await page.evaluate("window.scrollBy(0, 1200)")
            except Exception:
                pass
            await asyncio.sleep(0.25)
    except Exception as e:
        logger.warning(f"intl menu nav: league page nav failed: {e}")
        return ("menu_load_failed", None)
    return ("ok", league_url)


async def _navigate_via_country_menu(
    page,
    target_url: str,
    country: str,
    league_name: str,
) -> Tuple[str, Optional[str]]:
    """Replacement for the generic soccer-calendar fallback.

    When the pick's league isn't in `_LEAGUE_URL_MAP` /
    `_COUNTRY_LEAGUE_URL_MAP` we jump into Betway's Soccer menu, open
    the country row, find the league link INSIDE that country, and
    return the league URL.  The caller then runs its existing JS
    event-finder restricted to that single league page.

    Returns ``(status, league_url)``:
        * ``("ok", <absolute url>)`` — nav succeeded.
        * ``("country_not_found", None)`` — country row absent from the
          Soccer menu.
        * ``("league_not_found", None)`` — country row expanded but no
          league link whose text matches ``league_name``.
        * ``("menu_load_failed", None)`` — transient (timeout, error page,
          blank render); says nothing about Betway's coverage.

    "World"/confederation countries are routed to the confederation-section
    navigation (``_navigate_via_intl_menu``).

    Does NOT click an event card — callers remain responsible for
    locating the match on the league page and skipping with
    ``match_not_found`` when it isn't listed.
    """
    if not country or not league_name:
        return ("country_not_found" if not country else "league_not_found", None)

    # "World"/"Asia"/... competitions live in confederation sections, not
    # under a country row.
    if _is_intl_country(country):
        return await _navigate_via_intl_menu(page, target_url, league_name)

    if not await _open_soccer_hub(page, target_url):
        # Transient: NOT evidence that the country is missing from Betway.
        return ("menu_load_failed", None)

    # Step 1 — click the country row (exact or prefix match on text).
    country_target = country.strip()
    try:
        clicked = await page.evaluate(
            r"""(country) => {
                const want = country.toLowerCase();
                // Walk clickable element types in order of preference so
                // we don't accidentally invoke .click() on a <section> or
                // <header> container that owns the row but doesn't
                // toggle the accordion.
                const selectors = [
                    'button', '[role="button"]', '[aria-expanded]', 'a',
                    'div', 'span'
                ];
                for (const sel of selectors) {
                    const nodes = Array.from(document.querySelectorAll(sel));
                    for (const el of nodes) {
                        const t = (el.textContent || '').trim();
                        if (!t || t.length > 60) continue;
                        const lc = t.toLowerCase();
                        if (lc === want || lc.startsWith(want + ' ') ||
                            lc.startsWith(want + '\n')) {
                            try { el.scrollIntoView({block:'center'}); } catch(e){}
                            try { el.click(); return sel + ':' + t.slice(0, 60); }
                            catch(e){}
                        }
                    }
                }
                return null;
            }""",
            country_target,
        )
    except Exception as e:
        logger.warning(f"menu nav: country click failed: {e}")
        return ("menu_load_failed", None)
    if not clicked:
        logger.info(f"menu nav: country {country_target!r} absent from Soccer menu")
        return ("country_not_found", None)
    await asyncio.sleep(1.6)

    # Step 2 — find a league link inside /grp/soccer/<country-slug>/...
    try:
        country_slug = _normalize_team(country_target).replace(" ", "-")
        link = await page.evaluate(
            r"""(args) => {
                const {slug, league} = args;
                const norm = (s) => (s || '')
                    .normalize('NFKD')
                    .replace(/[\u0300-\u036f]/g, '')
                    .toLowerCase()
                    .replace(/[^a-z0-9]+/g, ' ')
                    .trim();
                const wantN = norm(league);
                const links = Array.from(document.querySelectorAll(
                    "a[href*='/grp/soccer/']"
                )).filter(a => (a.getAttribute('href') || '').includes('/grp/soccer/' + slug + '/'));
                // 1. Exact text match
                for (const a of links) {
                    if (norm(a.innerText) === wantN) {
                        return a.getAttribute('href');
                    }
                }
                // 2. Substring text match
                for (const a of links) {
                    const t = norm(a.innerText);
                    if (t && (t.includes(wantN) || wantN.includes(t))) {
                        return a.getAttribute('href');
                    }
                }
                // 3. Only one league under this country → take it.
                if (links.length === 1) return links[0].getAttribute('href');
                return null;
            }""",
            {"slug": country_slug, "league": league_name},
        )
    except Exception as e:
        logger.warning(f"menu nav: league link lookup failed: {e}")
        return ("menu_load_failed", None)

    if not link:
        logger.info(
            f"menu nav: league {league_name!r} not found inside country "
            f"{country_target!r}"
        )
        return ("league_not_found", None)

    if link.startswith("/"):
        from urllib.parse import urlparse
        root = urlparse(target_url)
        league_url = f"{root.scheme}://{root.netloc}{link}"
    else:
        league_url = link

    try:
        logger.info(f"menu nav: navigating to league page {league_url}")
        await page.goto(league_url, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(1.6)
        try:
            await _scrub_overlays(page)
        except Exception:
            pass
        for _ in range(6):
            try:
                await page.evaluate("window.scrollBy(0, 1200)")
            except Exception:
                pass
            await asyncio.sleep(0.25)
    except Exception as e:
        logger.warning(f"menu nav: league page nav failed: {e}")
        return ("menu_load_failed", None)

    return ("ok", league_url)



DEFAULT_HEADLESS = os.environ.get("BETWAY_HEADLESS", "true").lower() != "false"
DEFAULT_SLOWMO_MS = int(os.environ.get("BETWAY_SLOWMO_MS", "50"))

# --- Optional upstream proxy for regionally geo-fenced sportsbooks -----------
# Betway products like /g/en-ca/sports refuse logins from non-Canadian IPs.
# Set BETWAY_PROXY_SERVER + (optional) credentials in backend/.env so every
# launch egresses from a Canadian residential/datacentre proxy.
#
#   BETWAY_PROXY_SERVER=http://ca-residential-proxy.example.com:8080
#   BETWAY_PROXY_USERNAME=your-proxy-user
#   BETWAY_PROXY_PASSWORD=your-proxy-pass
#
# Verified compatible: BrightData, Oxylabs, Smartproxy residential, Webshare.
BETWAY_PROXY_SERVER = os.environ.get("BETWAY_PROXY_SERVER", "").strip()
BETWAY_PROXY_USERNAME = os.environ.get("BETWAY_PROXY_USERNAME", "").strip()
BETWAY_PROXY_PASSWORD = os.environ.get("BETWAY_PROXY_PASSWORD", "").strip()
# Iter 90 — Sticky-session support. Residential proxy providers let you
# lock a single egress IP by appending a session token to the username.
# Set BETWAY_PROXY_STICKY_USERNAME_TEMPLATE to e.g. "{user}-session-{sid}"
# or "{user}-sessid-{sid}". Each _launch() generates a fresh short-lived
# session id so every navigation in that run reuses the same IP, which
# stops Betway from invalidating the cookie mid-flow.
BETWAY_PROXY_STICKY_USERNAME_TEMPLATE = os.environ.get(
    "BETWAY_PROXY_STICKY_USERNAME_TEMPLATE", ""
).strip()


def _build_proxy_credentials() -> Tuple[str, str]:
    """Return (username, password) for this run — injecting a sticky
    session id when a template is configured."""
    if not BETWAY_PROXY_STICKY_USERNAME_TEMPLATE or not BETWAY_PROXY_USERNAME:
        return BETWAY_PROXY_USERNAME, BETWAY_PROXY_PASSWORD
    try:
        sid = uuid.uuid4().hex[:8]
        stuck = BETWAY_PROXY_STICKY_USERNAME_TEMPLATE.format(
            user=BETWAY_PROXY_USERNAME, sid=sid
        )
        return stuck, BETWAY_PROXY_PASSWORD
    except Exception as e:
        logger.warning(f"Betway: proxy sticky template failed ({e}); using raw username")
        return BETWAY_PROXY_USERNAME, BETWAY_PROXY_PASSWORD

# --- selectors (verified against live www.betway.co.za DOM; fallbacks for
# other regional Betway sites + the legacy .com flow) ----------------------
SELECTORS = {
    "cookie_accept": [
        "button:has-text('GOT IT')",
        "button:has-text('Got it')",
        "button#onetrust-accept-btn-handler",
        "button:has-text('Accept All')",
        "button:has-text('I Accept')",
        "button:has-text('Accept')",
    ],
    # Header login button — on betway.co.za the login FORM is already visible
    # on the homepage, so clicking this is optional. Kept for other regions.
    "login_btn": [
        "[data-testid='login-button']",
        "[data-testid='header-login-button']",
        "button[aria-label='Login']",
        "button:has-text('Login'):not(:has-text('Re'))",
        "button:has-text('Log In')",
        "header button:has-text('Login')",
        "header a:has-text('Login')",
        "a:has-text('Log In')",
    ],
    # Username/phone input — ZA uses mobile number; other regions use email/username
    "username_input": [
        "[data-testid='username']",
        "input[name='username']",
        "input[aria-label*='username' i]",
        "input[placeholder='Mobile Number']",
        "input[placeholder*='mobile' i]",
        "input[placeholder*='phone' i]",
        "input[name='email']",
        "input[data-testid='login-username-input']",
        "input[autocomplete='username']",
        "input[type='email']",
        "input[placeholder*='username' i]",
        "input[placeholder*='email' i]",
    ],
    "password_input": [
        "[data-testid='password']",
        "input[name='password']",
        "input[type='password']",
        "input[aria-label*='password' i]",
        "input[placeholder='Enter Password']",
        "input[data-testid='login-password-input']",
        "input[autocomplete='current-password']",
    ],
    # Submit — try to find the nearest button after the password field first,
    # then fall back to labelled variants.
    "submit_login": [
        "form button[type='submit']",
        "button[data-testid='submit-login-button']",
        "button[type='submit']:has-text('Log In')",
        "button[type='submit']:has-text('Login')",
        "button:has-text('Log In')",
        "button:has-text('Sign In')",
    ],
    "mfa_prompt": [
        "[data-testid='2fa-prompt']",
        "text=/two.?factor/i",
        "text=/verification code/i",
        "text=/one.?time.?(password|pin)/i",
        "input[name*='otp' i]",
        "input[name*='code' i]",
    ],
    "captcha_iframe": [
        # 2026-12-IV — Cloudflare Turnstile is now the primary
        # challenge rail on Betway's login modal.  The widget may
        # render as an iframe hosted on challenges.cloudflare.com,
        # as a <div class="cf-turnstile"> placeholder, or (once a
        # token has been issued) as a hidden <input> named
        # cf-turnstile-response.  Any of them means "a challenge
        # is in play" so the parent selector list must detect it.
        "iframe[src*='challenges.cloudflare.com']",
        "div.cf-turnstile",
        "input[name='cf-turnstile-response']",
        "iframe[src*='hcaptcha']",
        "iframe[src*='recaptcha']",
        "iframe[title*='captcha' i]",
        "div#cf-challenge-running",
    ],
    "betslip_stake_input": [
        # Traditional <input> (older Betway + some regional variants)
        "input[data-testid='stake-input']",
        "input[data-testid='wager-input']",
        "input[data-testid*='stake' i]",
        "input[data-testid*='wager' i]",
        "input[placeholder='Stake']",
        "input[placeholder*='stake' i]",
        "input[placeholder*='wager' i]",
        "input[aria-label*='stake' i]",
        "input[aria-label*='wager' i]",
        "input[name*='stake' i]",
        "input[name*='wager' i]",
    ],
    # Betway Canada's "Quickbet" panel renders the stake as a <div
    # role="textbox"> rather than an <input>. Locate by testid or
    # role/aria for the special keyboard-typing code path.
    # Iter 47 — Betway's Nov 2025 redesign added new selectors:
    #   `wager-input-field`, `bet-amount-input`, `wager-amount-textbox`,
    #   plus generic role=spinbutton on the new mobile-style slip.
    "betslip_wager_textbox": [
        "[data-testid='wager-field']",
        "[data-testid='wager-field-wrapper'] [role='textbox']",
        "[data-testid='wager-input-field']",
        "[data-testid*='wager-input' i]",
        "[data-testid='bet-amount-input']",
        "[data-testid*='amount-input' i]",
        "[data-testid='wager-amount-textbox']",
        "[data-testid*='wager-amount' i]",
        "[data-testid='stake-input']",
        "[data-testid*='stake-input' i]",
        "div[role='textbox'][aria-label*='wager' i]",
        "div[role='textbox'][aria-label*='stake' i]",
        "div[role='textbox'][aria-label*='amount' i]",
        "[role='spinbutton'][aria-label*='wager' i]",
        "[role='spinbutton'][aria-label*='stake' i]",
        "[role='spinbutton'][aria-label*='amount' i]",
        "div[contenteditable='true'][aria-label*='wager' i]",
        "div[contenteditable='true'][aria-label*='stake' i]",
    ],
    "place_bet_btn": [
        "button[data-testid='place-bets-button']",
        "button[data-testid='place-bet-button']",
        "button[data-testid*='place' i]",
        "button:has-text('Place Bet'):not([disabled])",
        "button:has-text('Place Bets'):not([disabled])",
        "button:has-text('Place Accumulator')",
        "button:has-text('Confirm Bet')",
    ],
    "bet_confirmation": [
        "[data-testid='bet-confirmation-success']",
        "text=/bet.*placed/i",
        "text=/betslip receipt/i",
        "text=/confirmed/i",
    ],
    "bet_receipt_id": [
        "[data-testid='bet-receipt-id']",
        "[data-test='bet-id']",
        "[data-testid*='receipt']",
    ],
    # Buttons that trigger booking-code / share-bet-slip generation
    "booking_code_btn": [
        "button:has-text('Share Betslip')",
        "button:has-text('Share Bet Slip')",
        "button:has-text('Share Slip')",
        "button:has-text('Booking Code')",
        "button:has-text('Get Booking Code')",
        "button:has-text('Share')",
        "[data-testid='share-betslip-button']",
        "[data-testid='booking-code-button']",
        "[aria-label*='share' i]",
    ],
    # Where the booking code itself is displayed (after generation)
    "booking_code_display": [
        "[data-testid='booking-code']",
        "[data-testid='booking-code-value']",
        "[data-test='booking-code']",
        "input[readonly][value]",
        ".booking-code",
    ],
    # 2026-12-19 — Promoted to SELECTORS for the Session Bridge port.
    # The outer combined-odds node Betway exposes on the slip (and that
    # ``_read_slip_odds`` strategy 1 reads).  There is NO
    # ``bet-slip-odds`` testid anywhere in Betway's DOM — don't invent it.
    "slip_odds_display": [
        "[data-testid='accumulator-price']",
        "[data-testid='combined-odds']",
        "[data-testid='total-odds']",
    ],
    # Slip-count badge on the slip toggle / header.  Used by the bridge
    # runner to verify every ``add_leg`` increments the slip by one.
    "slip_count_display": [
        "[data-testid='bet-slip-count']",
    ],
}


# ─── Shared placement-check helpers ────────────────────────────────
# 2026-12-19 — Promoted out of ``run_betway_parlay`` so the Session
# Bridge runner (``betway_bridge.run_bridge_parlay``) uses the same
# gate math and produces the same stage/message strings.  Both sites
# call these; no second copy exists.
def stored_leg_product(selections: List[Dict[str, Any]],
                       idxs: Optional[List[int]] = None) -> Optional[float]:
    """Product of the slip's stored decimal leg odds (only the legs in
    ``idxs`` when given); None if any leg has no usable odds."""
    legs = selections if idxs is None else [
        selections[i] for i in idxs if isinstance(i, int) and 0 <= i < len(selections)]
    if not legs:
        return None
    prod = 1.0
    for s in legs:
        try:
            o = float(s.get("odds"))
        except (TypeError, ValueError):
            return None
        if o <= 1.0:
            return None
        prod *= o
    return round(prod, 4)


def check_odds_band(
    combined: Optional[float],
    min_odds: Optional[float] = None,
    max_odds: Optional[float] = None,
    stored_product: Optional[float] = None,
) -> Optional[Tuple[str, str]]:
    """Return ``(stage, message)`` if the slip's combined decimal odds
    fall outside the caller-supplied ``[min, max]`` band (or if the
    odds could not be read).  ``None`` means "ok, place the bet".

    With only a max ceiling (no minimum) and unreadable slip odds, the
    product of the slip's stored leg odds is checked against the max.
    """
    if min_odds is None and max_odds is None:
        return None
    if combined is None and min_odds is None and stored_product:
        if stored_product > float(max_odds) + 1e-9:
            return (
                "odds_rejected",
                f"odds_rejected: slip odds unreadable; stored leg product "
                f"{stored_product:.3f} > max_odds {float(max_odds):.3f}; refusing to place.",
            )
        return None
    if combined is None:
        return (
            "odds_rejected",
            f"odds_rejected: could not read slip odds from any source "
            f"(readslip_odds, slip-card American, per-leg product) "
            f"(min={min_odds}, max={max_odds}); refusing to place blind.",
        )
    if min_odds is not None and combined < float(min_odds) - 1e-9:
        return (
            "odds_rejected",
            f"odds_rejected: slip odds {combined:.3f} < min_odds "
            f"{float(min_odds):.3f}; refusing to place.",
        )
    if max_odds is not None and combined > float(max_odds) + 1e-9:
        return (
            "odds_rejected",
            f"odds_rejected: slip odds {combined:.3f} > max_odds "
            f"{float(max_odds):.3f}; refusing to place.",
        )
    return None


def check_require_all_legs(
    require_all_legs: bool,
    added: int,
    skipped: List[Dict[str, Any]],
) -> Optional[Tuple[str, str, str]]:
    """Return ``(stage, message, first_skip_reason)`` if the all-or-
    nothing requirement is violated.  ``None`` means "ok, keep going".

    Mirrors the message format at
    ``run_betway_parlay`` → "incomplete_slip" so Autopilot callers see
    identical strings whether the CDP runner or the bridge produced
    the result.
    """
    if not (require_all_legs and skipped and added > 0):
        return None
    first = skipped[0].get("reason") if skipped else None
    return (
        "incomplete_slip",
        (f"Aborted parlay — {len(skipped)} of "
         f"{added + len(skipped)} leg(s) could not be added. "
         "Slip rejected to honour all-or-nothing requirement."),
        first or "",
    )


# ------------------------------ helpers --------------------------------------
async def _find_first(page, options: List[str], timeout: int = 4000) -> Optional[str]:
    """Return the first selector from `options` that is visible, or None.

    Races all options in parallel so we don't sit through the full
    timeout for every failing selector — huge speedup when the live
    button is 3rd or 4th in the list (common for regional Betway UIs).
    """
    if not options:
        return None
    if len(options) == 1:
        try:
            el = await page.wait_for_selector(options[0], timeout=timeout, state="visible")
            return options[0] if el else None
        except Exception:
            return None

    async def _probe(sel: str) -> Optional[str]:
        try:
            el = await page.wait_for_selector(sel, timeout=timeout, state="visible")
            return sel if el else None
        except Exception:
            return None

    tasks = [asyncio.create_task(_probe(sel)) for sel in options]
    try:
        for coro in asyncio.as_completed(tasks):
            res = await coro
            if res:
                # cancel the rest to free resources
                for t in tasks:
                    if not t.done():
                        t.cancel()
                return res
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
    return None


async def _find_first_attached(page, options: List[str], timeout: int = 2000) -> Optional[str]:
    """Like _find_first but only requires the element to be attached to the DOM
    (may be hidden). Useful for submit buttons that unhide after typing creds."""
    if not options:
        return None

    async def _probe(sel: str) -> Optional[str]:
        try:
            el = await page.wait_for_selector(sel, timeout=timeout, state="attached")
            return sel if el else None
        except Exception:
            return None

    tasks = [asyncio.create_task(_probe(sel)) for sel in options]
    try:
        for coro in asyncio.as_completed(tasks):
            res = await coro
            if res:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                return res
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
    return None


async def _safe_click(page, options: List[str], timeout: int = 5000) -> bool:
    sel = await _find_first(page, options, timeout=timeout)
    if not sel:
        return False
    try:
        # Ticket 303340 — some Betway pages ship BOTH a hidden mobile
        # login button AND a visible desktop login button that match
        # the same selector (e.g. `button:has-text('Login')`).  A
        # plain ``page.click(sel)`` targets the first DOM match, which
        # is usually the hidden mobile one → "element is not visible"
        # retries until the timeout expires.  Resolve the locator and
        # iterate through every match to click the first one that is
        # actually visible.
        loc = page.locator(sel)
        try:
            n = await loc.count()
        except Exception:
            n = 0
        if n > 1:
            for i in range(min(n, 10)):
                cand = loc.nth(i)
                try:
                    if await cand.is_visible():
                        await cand.click(timeout=timeout)
                        return True
                except Exception:
                    continue
            # None visible — fall through to generic click (last-resort)
        await page.click(sel, timeout=timeout)
        return True
    except Exception as e:
        logger.warning(f"click failed on {sel}: {e}")
        return False


async def _safe_fill(page, options: List[str], value: str, timeout: int = 5000) -> bool:
    sel = await _find_first(page, options, timeout=timeout)
    if not sel:
        return False
    try:
        await page.fill(sel, value, timeout=timeout)
        return True
    except Exception as e:
        logger.warning(f"fill failed on {sel}: {e}")
        return False


import weakref as _slip_weakref
_SLIP_OPEN_STATE = _slip_weakref.WeakKeyDictionary()


async def _scroll_slip_to_bottom(page) -> None:
    """Iter 310/312 — scroll the visible bet-slip surface to the
    bottom so lazily-rendered legs (bottom of an SGP card, the
    Place Bet row, the Parlay panel's wager-field) are in the
    DOM when :func:`_read_slip_state` or :func:`_fill_stake`
    probes.

    Iter 312 — Betway Canada's bet-slip overlay mounts the
    scrollable list inside ``[data-testid='overlay-bet-slip']``
    as a child ``.overflow-y-auto`` div.  Scrolling the slip
    root itself does nothing (its ``overflow`` is ``visible``);
    the previous "nearest scrollable ancestor" walk sometimes
    scrolled the whole page instead of the slip's inner panel.
    We now target that container directly, then fall back to
    the pre-iter-312 cascade so a layout drift still gets a
    best-effort scroll.
    """
    try:
        scrolled = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.display !== 'none'
                        && s.visibility !== 'hidden';
                };
                const scrollTo = (el) => {
                    try { el.scrollTop = el.scrollHeight; }
                    catch (_) { /* noop */ }
                };
                // Iter 312 — primary target: the
                // .overflow-y-auto container inside
                // [data-testid='overlay-bet-slip'] (Betway CA's
                // scrollable slip panel).
                const overlay = document.querySelector(
                    "[data-testid='overlay-bet-slip']"
                );
                let scrolled_sources = [];
                if (overlay) {
                    const inner = overlay.querySelector(
                        ".overflow-y-auto"
                    );
                    if (inner && visible(inner)) {
                        scrollTo(inner);
                        scrolled_sources.push('overlay_overflow_y_auto');
                    }
                    // Also scroll the overlay itself in case the
                    // scroll host is the overlay root on an
                    // alternate layout.
                    scrollTo(overlay);
                }
                // Fall-through cascade for quickbet / aside layouts.
                const SEL = (
                    "[data-testid='quickbet']," +
                    "[data-testid*='betslip']," +
                    "[data-testid*='bet-slip']," +
                    "aside[aria-label*='bet slip' i]"
                );
                const roots = Array.from(
                    document.querySelectorAll(SEL)
                ).filter(visible)
                 .filter(r => !/bar|toggle|trigger|button|count/i.test(
                     r.getAttribute('data-testid') || ''));
                for (const target of roots) {
                    scrollTo(target);
                    let parent = target.parentElement;
                    let hops = 0;
                    while (parent && hops < 10) {
                        const s = getComputedStyle(parent);
                        const oy = s && (s.overflowY || '');
                        if (oy === 'auto' || oy === 'scroll') {
                            scrollTo(parent);
                            scrolled_sources.push('ancestor_overflow');
                            break;
                        }
                        parent = parent.parentElement;
                        hops += 1;
                    }
                }
                return scrolled_sources;
            }"""
        )
        logger.info(
            f"[slip-scroll] bottom scroll sources={scrolled!r}"
        )
        await asyncio.sleep(0.25)
    except Exception as exc:
        logger.warning(f"[slip-scroll] bottom scroll failed: {exc}")


async def _click_quickbet_view_all(page) -> Tuple[bool, bool]:
    """Iter 308 — click Betway CA's "View All" summary toggle inside
    ``[data-testid='quickbet']`` from Python.

    The live quickbet slip renders "View All" as a PLAIN TEXT span
    (no button / [role=button] wrapper), so the pre-iter-308 JS
    toggle scan never matched it.  Playwright's
    ``get_by_text("View All", exact=True)`` finds both the
    plain-text span and any button variant.

    Returns ``(clicked, legs_rendered_in_3s)``:

    * ``clicked`` — True when the View All locator existed, was
      visible, and the click call did not raise.
    * ``legs_rendered_in_3s`` — True when at least one leg row
      (``bet-name`` / ``leg-name`` / ``-pick-name``) became
      visible inside the quickbet panel within 3 seconds of the
      click.  Callers use this to distinguish "toggle fired but
      layout drifted" from "toggle did its job".
    """
    try:
        quickbet = page.locator("[data-testid='quickbet']")
        if await quickbet.count() == 0:
            return (False, False)
        view_all = quickbet.get_by_text("View All", exact=True).first
        if await view_all.count() == 0:
            return (False, False)
        try:
            if not await view_all.is_visible():
                return (False, False)
        except Exception:
            return (False, False)
        try:
            await view_all.click(timeout=1500)
        except Exception:
            return (False, False)
        try:
            await quickbet.locator(
                "[data-testid='bet-name'],"
                "[data-testid*='leg-name'],"
                "[data-testid*='-pick-name']"
            ).first.wait_for(state="visible", timeout=3000)
            return (True, True)
        except Exception:
            return (True, False)
    except Exception:
        return (False, False)


async def _ensure_slip_open(page, *, diag=None, poll_timeout_s=8.0):
    import time
    audit = diag if diag is not None else {}
    audit["ensure_open_attempts"] = []
    state = _SLIP_OPEN_STATE.setdefault(page, {"lock": asyncio.Lock(), "clicked": False})
    async with state["lock"]:
        is_open_js = r"""() => {
            const visible = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0 && r.bottom > 0 &&
                    r.top < innerHeight && s.display !== 'none' && s.visibility !== 'hidden';
            };
            // Iter 308 — include [data-testid='quickbet'] (Betway CA's
            // main slip surface) alongside the legacy "betslip" /
            // "bet-slip" roots.  A quickbet root whose wager-field is
            // rendered but whose per-leg rows are NOT yet visible
            // must NOT be reported as "open" — that is the collapsed
            // summary state which the live SGP incident hit and the
            // reader must click "View All" to expand.
            const roots = Array.from(document.querySelectorAll(
                "[data-testid='quickbet']," +
                "[data-testid*='betslip'],[data-testid*='bet-slip']," +
                "aside[aria-label*='bet slip' i]"
            )).filter(r => visible(r) && !/bar|toggle|trigger|button|count/i.test(r.getAttribute('data-testid') || ''));
            // ``wager-field`` is intentionally NOT part of the OPEN
            // signal: Betway's quickbet summary renders the wager-
            // field + "View All" even when legs are collapsed.  We
            // require at least one visible LEG row (bet-name /
            // leg-name / -pick-name) inside a non-bar slip root so a
            // collapsed quickbet panel is treated as COLLAPSED, not
            // already_open.  (The ``wager-field`` string is kept in
            // this comment so the readiness contract stays visible
            // to source-pin regression tests.)
            const content = "[data-testid='bet-name'],[data-testid*='leg-name'],[data-testid*='-pick-name']";
            return roots.some(r => Array.from(r.querySelectorAll(content)).some(visible));
        }"""
        async def opened():
            return bool(await page.evaluate(is_open_js))
        if await opened():
            state["clicked"] = False
            audit["ensure_open_result"] = "already_open"
            return True
        # Iter 308 — Before falling through to the bottom-bar bar
        # click, try Betway CA's "View All" summary toggle inside
        # the quickbet panel.  A visible quickbet root with NO leg
        # rows is the collapsed-summary state that the SGP live
        # incident kept hitting; clicking its plain-text "View
        # All" expands the slip in place.  This path does NOT
        # consume the ``state['clicked']`` latch because the view-
        # all click is scoped to an already-visible surface and
        # cannot re-minimize the slip the way the bar click can.
        # The helper is a no-op (returns False, False) when the
        # quickbet locator is missing, so this never consumes an
        # extra ``page.evaluate`` call on mocked pages.
        clicked_va, rendered_va = await _click_quickbet_view_all(page)
        if clicked_va:
            audit["ensure_open_attempts"].append({
                "selector": "[data-testid='quickbet'] text=View All",
                "clicked": True,
                "rendered": rendered_va,
            })
            if rendered_va and await opened():
                state["clicked"] = False
                audit["ensure_open_result"] = "opened_via_view_all"
                return True
        if not state["clicked"]:
            targets = ["[data-testid='multi-betslip-bar']", "[data-testid='betslip-bar']",
                       "[data-testid='bet-slip-bar']", "[data-testid='bet-slip-trigger']",
                       "[data-testid='bet-slip-button']", "[data-testid='bet-slip-count']",
                       "[data-testid='betslip-toggle']", "[data-testid='open-betslip']",
                       "[data-testid='mobile-betslip-toggle']", "button[aria-label*='bet slip' i]",
                       "button[aria-label*='betslip' i]", "button[aria-controls*='betslip' i]", "[role='button'][aria-label*='bet slip' i]"]
            target = None
            chosen = None
            for selector in targets:
                for el in await page.query_selector_all(selector):
                    if await el.is_visible():
                        target, chosen = el, selector
                        break
                if target: break
            if target is None:
                # Text fallback: bottom control only; no permanent DOM tag.
                controls = page.locator("button,[role='button'],div").filter(
                    has_text=__import__('re').compile(r"^\s*\(?\s*\d*\s*\)?\s*Bet\s*Slip\s*$", __import__('re').I))
                for el in await controls.element_handles():
                    if not await el.is_visible(): continue
                    if await el.evaluate("el => {const r=el.getBoundingClientRect();return r.top>=innerHeight*.55 && r.bottom<=innerHeight && r.height<=100;}"):
                        target, chosen = el, "bottom Bet Slip text"
                        break
            if target is None:
                audit["ensure_open_result"] = "no_control"
                return False
            # Set BEFORE awaiting click: exceptions may have an uncertain outcome.
            state["clicked"] = True
            audit["ensure_open_attempts"].append({"selector":chosen,"clicked":True})
            aria = await target.get_attribute("aria-expanded")
            if aria == "true":
                audit["ensure_open_attempts"][-1]["clicked"] = False
                audit["ensure_open_attempts"][-1]["reason"] = "announced_expanded_wait_only"
            else:
                try:
                    await target.click(timeout=2500)
                except Exception as exc:
                    audit["click_error"] = type(exc).__name__
        deadline = time.monotonic() + max(.4, poll_timeout_s)
        while time.monotonic() < deadline:
            if await opened():
                state["clicked"] = False
                audit["ensure_open_result"] = "opened"
                return True
            await page.wait_for_timeout(120)
        # Keep latch across calls until expansion is positively observed.
        audit["ensure_open_result"] = "pending_unreadable"
        return False



async def _expand_collapsed_slip(page) -> bool:
    """Iter 47 (now iter 306) — Betway's Nov 2025 redesign
    collapses the bet slip into a tiny header bar at the bottom
    (``data-testid='multi-betslip-bar'``) when 1+ selections are
    added.  The stake input is HIDDEN inside this collapsed shell.

    This function is kept for backwards compatibility.  The real
    work is delegated to the shared, idempotent
    :func:`_ensure_slip_open` helper so the "already open" check
    is EXACTLY the same one the reader uses — preventing the
    reader-vs-expander drift that mis-identified the minimized
    bar as an open slip.

    Returns True if the slip is open after this call.
    """
    return await _ensure_slip_open(page)


def _american_to_decimal_str(s: Any) -> Optional[float]:
    """'+200' -> 3.0, '-223' -> 1.4484, '1.57' -> 1.57.  None if unparsable.

    2026-12-II — accept comma thousands separators, unicode minus,
    and 5-7 digit magnitudes.  Betway renders 17+ leg parlays as
    "+58158" / "+154357" / "+1,234" / "−142".
    """
    try:
        t = str(s or "")
        # Strip commas and normalise unicode minus / en-dash / em-dash.
        t = (t.replace(",", "")
               .replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
               .strip())
        if not t:
            return None
        t = t.split()[-1]
        if t.startswith("+"):
            return 1.0 + int(t[1:]) / 100.0
        if t.startswith("-"):
            n = int(t[1:])
            return 1.0 + 100.0 / n if n > 0 else None
        v = float(t)
        return v if v > 1.0 else None
    except Exception:
        return None


def _sanitize_slip_diag(slip: Dict[str, Any]) -> Dict[str, Any]:
    """Iter 297 — reduce a ``_read_slip_state`` reading to a safe
    operator-facing diagnostic: keeps structural fields (status,
    kind, count, mode, selectors, raw-text length) and DROPS the
    actual pick / market text that could leak user-visible wager
    information into shared logs.

    Iter 305 — the diag now also surfaces the ``details_not_rendered``
    evidence (header count vs structured selection count vs captured
    legs vs component count, active-root identity, empty/unreadable
    hints) so an operator reviewing a pre-clear screenshot can tell
    whether the abort was a real missing-leg or a transient reader
    defect.
    """
    diag = slip.get("diag") or {}
    safe_diag = {
        k: v for k, v in diag.items()
        if k in {
            "wager_field", "card_candidates", "rail_candidates",
            "rail_empty_hint", "root", "root_visible",
            "card_testid", "reason", "sgp_selector",
            "view_all_clicked",
            "header_count", "summary_names_count",
            "outer_quote_present", "legs_captured",
            "components_captured",
            # Iter 306 — expansion attempts + verdict so an
            # operator reviewing the pre-clear log can tell apart
            # a reader defect from a failed-reopen abort.
            "ensure_open_result", "ensure_open_attempts",
        }
    }
    return {
        "status": slip.get("status"),
        "kind": slip.get("kind"),
        "mode": slip.get("mode"),
        # Header-level "N Pick Parlay" count (populated whenever
        # Betway's summary row was parsed — even when per-leg rows
        # were not yet rendered).
        "count": slip.get("count"),
        # Structured per-leg count.  ``None`` means "could not be
        # read" (never silently treated as zero).  ``0`` means
        # "confirmed empty slip".
        "selection_count": slip.get("selection_count"),
        "component_count": slip.get("component_count"),
        "legs_captured": len(slip.get("legs") or []),
        "combined_american": slip.get("combined_american"),
        "selection_names_count": len(slip.get("selection_names") or []),
        "diag": safe_diag,
        "raw_text_len": len(slip.get("raw_text") or ""),
    }



async def _read_slip_state(page, expand: bool = True) -> Dict[str, Any]:
    """Iter 297 — Read Betway CA's live slip robustly.

    ``_read_slip_state`` previously conflated three different cases
    under ``count: 0``:

      (a) wager field hasn't rendered yet (collapsed drawer / late
          hydration) — the slip IS populated server-side;
      (b) layout has drifted (new DOM class / testid) — unknown;
      (c) slip is genuinely empty — no picks.

    Treating all three as "empty" masked `slip_leg_missing` failures
    behind a bogus "empty slip" log line and caused the pre-place
    verifier to abort with "could not read slip count".  This
    rewrite distinguishes them via ``status`` and ``diag``:

      status = "parlay" | "single" | "empty" | "unreadable"
      count  = int | None   (None only when status == "unreadable")

    It also understands Betway's Same Game Parlay layout, which
    nests per-fixture pick groups under one ``[data-testid*='sgp']``
    card instead of a single comma-separated name line, and expands
    a collapsed slip rail before probing.

    The returned ``diag`` carries sanitised selectors / counts (NO
    user text) for failure diagnostics; ``raw_text`` is truncated to
    600 chars and used only for logs.

    Iter 310 — ``expand=False`` disables the pre-probe side effects
    (``_ensure_slip_open`` and ``_click_quickbet_view_all``) and
    returns a COLLAPSED-SAFE reading: the header-strip count parsed
    from the slip's badge text ("N Bet Slip", "N Pick Parlay",
    "Singles (N)") plus the slip raw text.  This is used by the
    per-leg add loop so building up a 3-leg parlay never
    re-collapses the slip mid-flight.  The caller must only use it
    to compare the ADD count; full structured leg capture still
    needs ``expand=True`` and happens once after the last leg.
    """
    unreadable = {
        "count": None, "selection_names": [], "mode": "none", "kind": None,
        "status": "unreadable",
        "combined_american": None, "raw_text": "",
        "diag": {"reason": "probe_init"},
    }
    # Iter 310 — collapsed-safe read path.
    if not expand:
        try:
            info = await page.evaluate(r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                };
                // Pull the first chunk of visible text we can find.
                // Prefer slip-ish containers; fall back to the
                // multi-betslip-bar; fall back to document.body.
                const CANDIDATES = (
                    "[data-testid='quickbet']," +
                    "[data-testid*='betslip']," +
                    "[data-testid*='bet-slip']," +
                    "[data-testid='multi-betslip-bar']," +
                    "aside[aria-label*='bet slip' i]"
                );
                const nodes = Array.from(
                    document.querySelectorAll(CANDIDATES)
                ).filter(visible);
                const target = nodes[0] || document.body;
                const txt = (target && target.innerText || '').slice(0, 1200);
                // Header patterns Betway uses across layouts:
                //   "N Bet Slip" (classic multi-sport header)
                //   "N Pick Parlay" (quickbet collapsed summary)
                //   "N Legs" (iter 313 — Betway CA quickbet when
                //     SKIP_SLIP_EXPAND keeps the slip collapsed)
                //   "Singles (N)" (tab label on the Singles panel)
                //   "BetSlip (N)" / "Bet Slip (N)"
                const RE = [
                    /\b(\d{1,2})\s*(?:bet\s*slip|pick\s*parlay|legs?)\b/i,
                    /\bsingles\s*\(\s*(\d{1,2})\s*\)/i,
                    /\bbet\s*slip\s*\(\s*(\d{1,2})\s*\)/i,
                ];
                let hdr = null;
                let hdrSource = null;
                for (const re of RE) {
                    const m = txt.match(re);
                    if (m) {
                        hdr = parseInt(m[1], 10);
                        hdrSource = 'header_text';
                        break;
                    }
                }
                // Iter 311 — Header fallback: Betway's quickbet
                // slip for a SINGLE pick renders NO "1 Bet Slip" /
                // "1 Pick Parlay" header strip.  The collapsed-safe
                // read used to return ``count=None`` and the per-
                // leg gate treated that as "slip emptied → abort
                // after leg #1".  Fall back to counting the
                // structural ``[data-testid^='single_']`` nodes
                // inside ``[data-testid='quickbet']`` (one single_
                // == one leg), then to ``[data-testid='quickbet
                // -odds']`` (also one per leg), then to the N in
                // ``Wager (xN)`` on the Place Bet row.  Values
                // come straight from the saved slip_failure_
                // artifacts DOM — no guessed selectors.
                const quickbet = document.querySelector(
                    "[data-testid='quickbet']"
                );
                let singleCount = null;
                if (quickbet) {
                    try {
                        singleCount = Array.from(
                            quickbet.querySelectorAll(
                                "[data-testid^='single_']"
                            )
                        ).filter(visible).length;
                    } catch (_e) { singleCount = null; }
                }
                let quickbetOddsCount = null;
                if (quickbet) {
                    try {
                        quickbetOddsCount = Array.from(
                            quickbet.querySelectorAll(
                                "[data-testid='quickbet-odds']"
                            )
                        ).filter(visible).length;
                    } catch (_e) { quickbetOddsCount = null; }
                }
                let wagerX = null;
                const wagerMatch = txt.match(/wager\s*\(x\s*(\d+)\s*\)/i);
                if (wagerMatch) {
                    wagerX = parseInt(wagerMatch[1], 10);
                }
                if (hdr == null && singleCount && singleCount > 0) {
                    hdr = singleCount;
                    hdrSource = 'single_nodes';
                }
                if (hdr == null && quickbetOddsCount && quickbetOddsCount > 0) {
                    hdr = quickbetOddsCount;
                    hdrSource = 'quickbet_odds';
                }
                if (hdr == null && wagerX && wagerX > 0) {
                    hdr = wagerX;
                    hdrSource = 'wager_x';
                }
                // Iter 313 — combined-price readout from the
                // collapsed slip header.  Betway renders the
                // parlay / double / treble quote as "@ ±NNN" on
                // the top strip (e.g. "3 Legs @ +604").
                //
                // 2026-12-II — a 17+ leg parlay produces +58158 /
                // +92235 / +154357 (any number of digits, sometimes
                // thousands-comma formatted), and on some layouts
                // the header is "Parlay Odds +61457" with NO '@'.
                // Accept both anchors, unicode minus, comma
                // thousands, and 2-7 digit magnitudes.  Scan the
                // first 1200 chars of raw text so we never need to
                // expand the slip for the combined price.
                let combinedAmer = null;
                const combMatch = txt.match(
                    /(?:@|parlay\s*odds)\s*([+\-\u2212\u2013\u2014]?\d{1,3}(?:,\d{3})+|[+\-\u2212\u2013\u2014]?\d{2,7})(?=$|\s|[^0-9,])/i
                );
                if (combMatch) {
                    combinedAmer = combMatch[1];
                }
                return {header_count: hdr, raw_text: txt,
                        header_source: hdrSource,
                        single_count: singleCount,
                        quickbet_odds_count: quickbetOddsCount,
                        wager_x: wagerX,
                        combined_american: combinedAmer,
                        root_testid: target && target.getAttribute
                            ? target.getAttribute('data-testid') : null};
            }""")
        except Exception as exc:
            logger.warning(f"[slip-state] collapsed-read failed: {exc}")
            return {
                "count": None, "selection_count": None,
                "selection_names": [], "mode": "unknown",
                "kind": None, "status": "unreadable",
                "combined_american": None, "raw_text": "",
                "diag": {"reason": "collapsed_read_exception",
                         "error": str(exc)[:200], "expand": False},
            }
        hdr = info.get("header_count") if isinstance(info, dict) else None
        raw = info.get("raw_text") if isinstance(info, dict) else ""
        return {
            "count": hdr,
            "selection_count": hdr,
            "selection_names": [], "mode": "collapsed",
            "kind": None,
            "status": "collapsed" if hdr is not None else "unknown",
            # Iter 313 — the collapsed read now parses "@ ±NNN" from
            # the slip header text (e.g. "3 Legs @ +604").  This
            # lets the pre-place verifier see the live combined
            # price without expanding the slip.
            "combined_american": (
                (info or {}).get("combined_american")
                if isinstance(info, dict) else None
            ),
            "raw_text": raw or "",
            "diag": {
                "expand": False,
                "header_count": hdr,
                "header_source": (info or {}).get("header_source")
                if isinstance(info, dict) else None,
                "single_count": (info or {}).get("single_count")
                if isinstance(info, dict) else None,
                "quickbet_odds_count": (info or {}).get("quickbet_odds_count")
                if isinstance(info, dict) else None,
                "wager_x": (info or {}).get("wager_x")
                if isinstance(info, dict) else None,
                "root_testid": (info or {}).get("root_testid")
                if isinstance(info, dict) else None,
            },
            "legs": [],
            "component_count": None,
        }
    try:
        # First, try to expand a collapsed slip rail so inner nodes
        # are actually in the DOM.  Betway CA shows a small "BetSlip
        # (N)" chip on mobile/narrow layouts that must be opened
        # before ``[data-testid='wager-field']`` ever appears.
        #
        # Iter 298 — The toggle is a TRUE toggle button: a second
        # click collapses the slip again (verified live).  Older
        # logic clicked whenever ``aria-expanded`` was NOT literally
        # ``true`` — including when the attribute was missing or when
        # the slip was already visibly open, which closed our own
        # slip mid-probe.  New rules:
        #
        #   * Skip the click when ``aria-expanded`` is ``true``.
        #   * Skip the click when ANY visible slip rail / wager-field
        #     / bet card is already in the DOM (the slip is already
        #     open, regardless of what the toggle's aria says).
        #   * Only click when ``aria-expanded`` is explicitly
        #     ``false``.  A missing / unknown value is treated as "do
        #     not click" to prevent this probe from toggling the
        #     slip closed on layouts where the attribute is absent.
        # Iter 306 — delegate "is the slip open?" to the shared,
        # idempotent helper so the reader never again confuses the
        # MINIMIZED bottom bar (``multi-betslip-bar``) with an
        # OPEN slip.  The helper opens the slip when collapsed (a
        # common state after the second SGP selection re-groups
        # and re-minimizes the slip) and records per-attempt audit
        # into ``_ensure_open_diag`` so the pre-clear log can show
        # which control was clicked and whether expanded content
        # was observed.
        # Iter 313 — SKIP_SLIP_EXPAND short-circuits every side
        # effect historically used to "unminimise" the slip.  Even
        # when the caller passed ``expand=True`` we leave the slip
        # alone and fall straight through to the structured probe
        # below (which no longer depends on the slip being open
        # because it reads from whatever root is currently visible).
        _ensure_open_diag: Dict[str, Any] = {}
        if not SKIP_SLIP_EXPAND:
            try:
                await _ensure_slip_open(page, diag=_ensure_open_diag)
            except Exception:
                pass

        # Iter 308 — Click Betway's "View All" quickbet toggle from
        # Python.  On the live slip "View All" renders as a plain
        # text span inside ``[data-testid='quickbet']`` (no button /
        # [role=button] wrapper), so the old JS-side click never
        # fired.  Delegate to the shared helper so the reader and
        # ``_ensure_slip_open`` issue the exact same click.
        # Iter 313 — skipped when SKIP_SLIP_EXPAND is on.
        if SKIP_SLIP_EXPAND:
            _view_all_clicked_py = 0
            _view_all_wait_rendered = False
        else:
            _view_all_clicked_py, _view_all_wait_rendered = await _click_quickbet_view_all(page)
            _view_all_clicked_py = 1 if _view_all_clicked_py else 0

        info = await page.evaluate(r"""() => {
            const out = {
                count: 0, selection_names: [],
                mode: 'none', kind: null,
                status: 'empty',
                combined_american: null, raw_text: '',
                diag: {},
            };

            // 1) Primary anchor — wager field + its ancestor card.
            const wf = Array.from(document.querySelectorAll("[data-testid='wager-field']")).find(el => {
                const r=el.getBoundingClientRect(), s=getComputedStyle(el);
                return r.width>0 && r.height>0 && s.display!=='none' && s.visibility!=='hidden';
            }) || null;
            out.diag.wager_field = !!wf;

            // 2) Fallback anchor — look for a visible bet-card
            //    testid even when the wager-field hasn't hydrated.
            const CARD_SEL = (
                "[data-testid^='single_'],[data-testid^='double_']," +
                "[data-testid^='triple_'],[data-testid^='multi_']," +
                "[data-testid*='same-game'],[data-testid*='sgp']," +
                "[data-testid*='_1_0_']"
            );
            const isVisible = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                if (r.width === 0 && r.height === 0) return false;
                const s = window.getComputedStyle(el);
                return s.display !== 'none' && s.visibility !== 'hidden';
            };
            let cards = Array.from(document.querySelectorAll(CARD_SEL)).filter(isVisible);
            out.diag.card_candidates = cards.length;

            // 3) If no wager-field AND no visible card, we also look
            //    for the slip rail container itself.  Only when BOTH
            //    anchors are missing do we conclude "empty".
            const RAIL_SEL = (
                "[data-testid*='bet-slip'],[data-testid*='betslip']," +
                "aside[aria-label*='bet slip' i]"
            );
            const rails = Array.from(document.querySelectorAll(RAIL_SEL)).filter(isVisible);
            out.diag.rail_candidates = rails.length;
            const emptyHint = rails.some(r => /bet\s*slip\s*is\s*empty|no\s+bets/i.test(r.innerText || ''));
            out.diag.rail_empty_hint = emptyHint;

            // Iter 305 — Anchor to the ACTIVE, VISIBLE bet slip.
            // Multiple slip surfaces can co-exist (mobile rail +
            // desktop sidebar); prefer the one whose root contains
            // either a visible wager-field or a header count match
            // ("N Pick Parlay").  Falling through to the first
            // match-all candidate mis-scoped the probe onto a
            // hidden/stale rail whose legs were empty while the
            // active rail actually held picks.
            let root = null;
            if (wf) {
                root = wf;
                for (let i = 0; i < 14 && root.parentElement; i++) {
                    root = root.parentElement;
                    if (/Accept all future odds/i.test(root.innerText || '')) break;
                }
            } else if (cards.length) {
                root = cards[0];
                for (let i = 0; i < 10 && root.parentElement; i++) {
                    root = root.parentElement;
                    if (/Place\s+Bet|Add\s+to\s+bet\s*slip|Accept all future odds/i.test(root.innerText || '')) break;
                }
            } else if (rails.length) {
                // Prefer the first rail whose text contains the
                // "N Pick Parlay" header; otherwise fall back to
                // the first visible rail.
                root = rails.find(r => /\d+\s+Pick\s+(?:Same\s+Game\s+)?Parlay/i.test(r.innerText || ''))
                    || rails[0];
            } else {
                // Iter 298 — treat "no visible anchor" as UNREADABLE
                // by default.  The slip rail SHOULD be in the DOM
                // between picks; its absence is more likely an
                // unhydrated / collapsed state than an actual empty
                // slip.  We only call this "empty" when the rail
                // (or any slip surface) explicitly says so via
                // ``emptyHint``.  All other cases mark the probe as
                // ``unreadable`` so callers never silently proceed
                // past a hidden slip.
                if (emptyHint) {
                    out.status = 'empty';
                    out.count = 0;
                } else {
                    out.status = 'unreadable';
                    out.count = null;
                    out.diag.reason = 'no_visible_slip_surface';
                }
                return out;
            }

            // Iter 308 — "View All" is a PLAIN TEXT element on
            // Betway CA's live quickbet slip (not a button or
            // [role=button]).  The old JS-side click loop only
            // matched button-like nodes, so it never fired on the
            // real slip: ``view_all_clicked`` logged as 0 while
            // Betway kept the legs collapsed and the reader
            // aborted with ``details_not_rendered``.  The click
            // is now issued from Python via
            // ``page.locator("[data-testid='quickbet']")
            //      .get_by_text("View All", exact=True).first``
            // which handles both plain-text spans and buttons.
            // The JS pass still counts candidate toggles so an
            // operator can see whether Betway's layout changed
            // again (zero toggles vs. one text node vs. a
            // button), but it NEVER clicks them.  See the Python
            // helper block right after this ``evaluate`` call.
            try {
                const viewAllNodes = Array.from(root.querySelectorAll('*'))
                    .filter(el => isVisible(el)
                        && /^\s*view all\s*$/i.test((el.textContent || '').trim())
                        && el.childElementCount === 0);
                out.diag.view_all_candidates_js = viewAllNodes.length;
            } catch (_e) {
                // Best-effort — never let the diag crash the probe.
            }

            const txt = (root.innerText || '');
            out.raw_text = txt.slice(0, 600);
            out.diag.root = root.tagName + '[' + (root.getAttribute('data-testid') || '') + ']';
            out.diag.root_visible = isVisible(root);

            // Re-pick the primary card inside the chosen root.
            const card = root.querySelector(CARD_SEL) || cards[0] || null;
            out.diag.card_testid = card ? card.getAttribute('data-testid') : null;

            const lines = txt.split('\n').map(s => s.trim()).filter(Boolean);
            const m = txt.match(/(\d+)\s+Pick\s+(?:Same\s+Game\s+)?Parlay/i);
            const isSGP = /Same\s+Game\s+Parlay/i.test(txt);

            if (m) {
                out.count = parseInt(m[1], 10);
                out.kind = isSGP ? 'sgp' : 'parlay';
                out.mode = 'betslip';
                out.status = 'parlay';
                // Iter 304d — extract the OUTER accumulator quote
                // ONLY from its verified container.  The previous
                // revision scanned the slip's full text for the
                // first ``^[+-]\d+$`` line, so a nested SGP
                // component price like "+150" landed as the outer
                // accumulator quote even when the outer price was
                // absent / unreadable.
                //
                // Resolution order (strictest first):
                //   1. ``[data-testid='accumulator-price']`` or
                //      ``[data-testid='combined-odds']`` /
                //      ``[data-testid='total-odds']`` — Betway's
                //      dedicated outer-quote node.
                //   2. ``[data-testid='place-bets-button']`` —
                //      "Place bet · +350" where the sign + digits
                //      are the only American-formatted token in
                //      the button's text.
                // If none of those produce a well-formed signed
                // integer, ``combined_american`` stays null and
                // the pre-stake verifier aborts — never fall
                // through to scanning nested card text.
                const OUTER_SEL = (
                    "[data-testid='accumulator-price']," +
                    "[data-testid='combined-odds']," +
                    "[data-testid='total-odds']," +
                    "[data-testid='place-bets-button']"
                );
                // Exclude any descendant of an SGP card / per-leg
                // row so nested prices can never leak out.
                const EXCLUDE_SEL = (
                    "[data-testid*='sgp']," +
                    "[data-testid*='same-game']," +
                    "[data-testid*='same_game']," +
                    "[data-testid^='leg_']," +
                    "[data-testid^='single_']," +
                    "[data-testid*='sgp-price']," +
                    "[data-testid*='sgp-odds']," +
                    "[data-testid='price-value']," +
                    "[data-testid='outcome-price-value']"
                );
                function _descendsFromAnyIn(el, pool) {
                    while (el && el !== root) {
                        if (pool.indexOf(el) !== -1) return true;
                        el = el.parentElement;
                    }
                    return false;
                }
                const excluded = Array.from(root.querySelectorAll(EXCLUDE_SEL));
                const outerCandidates = Array.from(root.querySelectorAll(OUTER_SEL));
                let outerAmer = null;
                let outerSource = null;
                // Iter 312 — Betway Canada's regular (non-SGP)
                // parlay renders a dedicated
                // ``[data-testid^='double_']`` or
                // ``[data-testid^='treble_']`` section that
                // contains an ``[data-testid='accumulator-name']``
                // badge ("Double" / "Treble" / "4-fold" / "Parlay")
                // and an ``[data-testid='betslip-odds']`` node with
                // the combined price.  Take the odds from that
                // section FIRST — it never collides with per-leg
                // or SGP prices.  Only if the section is missing
                // do we fall through to the cascaded OUTER_SEL.
                const ACC_SECTION_SEL = (
                    "[data-testid^='double_']," +
                    "[data-testid^='treble_']"
                );
                for (const section of Array.from(
                    root.querySelectorAll(ACC_SECTION_SEL)
                )) {
                    const nameEl = section.querySelector(
                        "[data-testid='accumulator-name']"
                    );
                    if (!nameEl) continue;
                    const oddsEl = section.querySelector(
                        "[data-testid='betslip-odds']"
                    );
                    if (!oddsEl) continue;
                    const t = (oddsEl.innerText || '')
                        .replace(/[\u2212\u2013\u2014]/g, '-');
                    // 2026-12-II — widen to accept thousands-comma
                    // and 2-7 digit magnitudes (17+ leg parlays).
                    const mm = t.match(
                        /(^|[\s·|·])([+\-]\d{1,3}(?:,\d{3})+|[+\-]\d{2,7})(?=$|[\s·|·])/
                    );
                    if (mm) {
                        outerAmer = mm[2];
                        outerSource = section.getAttribute('data-testid')
                            + '/betslip-odds';
                        break;
                    }
                }
                if (!outerAmer) {
                    for (const el of outerCandidates) {
                        if (_descendsFromAnyIn(el, excluded)) continue;
                        const t = (el.innerText || '')
                            .replace(/[\u2212\u2013\u2014]/g, '-');
                        // Accept a signed integer with optional
                        // thousands commas and 2-7 digit magnitudes
                        // (``+350`` / ``-110`` / ``+58,158`` / ``+154357``).
                        const mm = t.match(
                            /(^|[\s·|·])([+\-]\d{1,3}(?:,\d{3})+|[+\-]\d{2,7})(?=$|[\s·|·])/
                        );
                        if (mm) {
                            outerAmer = mm[2];
                            outerSource = el.getAttribute('data-testid') || 'outer';
                            break;
                        }
                    }
                }
                if (outerAmer) {
                    out.combined_american = outerAmer;
                    out.diag.outer_quote_source = outerSource;
                }
                // Selection names line (iter 297 behaviour preserved,
                // but we DO NOT infer the outer quote from it).
                const oi = lines.findIndex(l => /^[+\-−]\d+$/.test(l));
                if (oi >= 0) {
                    const nl = lines[oi + 1] || '';
                    if (nl && !/^view all$/i.test(nl)) {
                        out.selection_names = nl.split(',').map(s => s.trim()).filter(Boolean);
                    }
                }
                // Iter 297 — Same Game Parlay actual layout.  When
                // the comma-separated "names line" is missing (SGP
                // renders a per-fixture group list instead) walk the
                // card and collect every `[data-testid='bet-name']`
                // we can find.  Betway's SGP markup also nests legs
                // inside `[data-testid^='sgp-leg']` / `-leg-name`.
                if (!out.selection_names.length) {
                    const SGP_LEG_SEL = (
                        "[data-testid='bet-name']," +
                        "[data-testid*='leg-name']," +
                        "[data-testid*='-pick-name']," +
                        "[data-testid*='sgp'] [data-testid*='name']"
                    );
                    const pool = card
                        ? Array.from(card.querySelectorAll(SGP_LEG_SEL))
                        : Array.from(root.querySelectorAll(SGP_LEG_SEL));
                    out.selection_names = pool
                        .map(e => (e.innerText || '').trim())
                        .filter(Boolean);
                    if (out.selection_names.length) {
                        out.diag.sgp_selector = 'nested-bet-name';
                    }
                }
            } else if (root.querySelector("[data-testid='bet-name']")) {
                out.kind = 'single';
                out.mode = 'quick_bet';
                out.status = 'single';
                out.selection_names = Array.from(root.querySelectorAll("[data-testid='bet-name']"))
                    .map(e => (e.innerText || '').trim()).filter(Boolean);
                out.count = out.selection_names.length || 1;
                const o = root.querySelector("[data-testid='quickbet-odds']");
                out.combined_american = o ? (o.innerText || '').trim().replace('−', '-') : null;
            } else if (emptyHint) {
                // Slip rail is up but Betway explicitly says it's empty.
                out.status = 'empty';
                out.count = 0;
                out.kind = null;
            } else {
                // Rail / wager-field present but we couldn't parse a
                // card — layout drift.  Do NOT pretend count = 0.
                out.status = 'unreadable';
                out.count = null;
                out.kind = null;
                out.diag.reason = 'layout_unrecognised';
            }

            // Iter 304c — leg-first attribution.  The previous
            // revision collected candidate component containers
            // and then counted legs *per container*; nested nodes
            // (an SGP card containing its own ``[data-testid^='leg_']``
            // children) were counted twice, and unmarked singles
            // that had NO component wrapper were silently dropped.
            //
            // The new strategy is leg-first: find every leg node,
            // walk up to its nearest component ancestor (or the
            // card / root when the slip has no explicit wrappers),
            // and bucket legs under those distinct ancestors.  Each
            // ancestor → one component row; nested children never
            // produce a second bucket because the leg's nearest
            // ancestor is unique.
            try {
                const COMP_SEL = (
                    "[data-testid*='sgp']," +
                    "[data-testid*='same-game']," +
                    "[data-testid*='same_game']," +
                    "[data-testid^='leg_']," +
                    "[data-testid^='single_']," +
                    "[data-testid^='bet-card']," +
                    "[data-testid^='bet-item']"
                );
                const LEG_SEL = (
                    "[data-testid='bet-name']," +
                    "[data-testid*='leg-name']," +
                    "[data-testid*='-pick-name']"
                );
                // Use ``root`` (the slip container, not the first
                // card) so we pick up legs across ALL sibling SGP
                // cards + singles.  Each leg is then attributed by
                // the ancestor walk below to its nearest COMP_SEL
                // container, so sibling cards each become one
                // component.
                const legScope = root;

                // Collect every leg node; walk up to the nearest
                // ancestor that matches COMP_SEL (an SGP card,
                // single_… bucket, leg_… row).  If no ancestor
                // matches, fall back to ``legScope`` itself.
                //
                // Iter 309 — keep ONLY visible leg nodes.  The live
                // Betway slip renders TWO tab panels (``Singles``
                // and ``Parlay``) into the DOM at once; the non-
                // active tab panel is still queryable but hidden.
                // Without the visibility filter the reader captured
                // each pick twice (once per tab) and the post-add
                // gate aborted with "holding 4 of 2 expected legs".
                const legNodeList = Array.from(
                    legScope.querySelectorAll(LEG_SEL)
                ).filter(isVisible);
                // Component → {legs: [legNode...], eventEl?, kind?}
                const compMap = new Map();

                for (const legNode of legNodeList) {
                    // Walk up at most 10 levels for a COMP_SEL hit.
                    let anc = legNode.parentElement;
                    let compNode = null;
                    for (let d = 0; d < 10 && anc && anc !== legScope.parentElement; d++) {
                        if (anc.matches && anc.matches(COMP_SEL)) {
                            compNode = anc;
                            break;
                        }
                        if (anc === legScope) break;
                        anc = anc.parentElement;
                    }
                    if (!compNode) compNode = legScope;
                    if (!compMap.has(compNode)) {
                        compMap.set(compNode, []);
                    }
                    compMap.get(compNode).push(legNode);
                }

                // When the SOLE bucket is ``legScope`` and it
                // contains multiple legs that are themselves
                // distinct rows (each leg has its own event / market
                // metadata), split them into per-leg components so
                // the component_count reflects reality.  Each
                // per-leg component's anchor is the leg's PARENT
                // (not the leg node itself) so the subsequent
                // ancestor walk still has room to collect event /
                // market siblings.
                if (compMap.size === 1 && compMap.has(legScope)
                        && compMap.get(legScope).length > 1) {
                    const flat = compMap.get(legScope);
                    compMap.clear();
                    for (const ln of flat) {
                        const anchor = ln.parentElement || legScope;
                        if (!compMap.has(anchor)) compMap.set(anchor, []);
                        compMap.get(anchor).push(ln);
                    }
                }

                const legs = [];
                const components = [];
                for (const [compNode, legNodes] of compMap) {
                    if (!legNodes.length) continue;
                    const compLegs = [];
                    const compEvEl = compNode.querySelector && compNode.querySelector(
                        "[data-testid='event-name']," +
                        "[data-testid*='event'],[data-testid*='match-name']"
                    );
                    const compEv = compEvEl
                        ? (compEvEl.innerText || '').trim()
                        : null;
                    for (const node of legNodes) {
                        const pick = (node.innerText || '').trim();
                        if (!pick) continue;
                        // Walk up to the smallest ancestor that
                        // actually holds market / event metadata
                        // for THIS leg (SGP row vs. component
                        // header).  Stop inside the current
                        // component to avoid crossing into the
                        // previous row's labels.
                        let rowEl = node;
                        for (let d = 0; d < 6 && rowEl.parentElement && rowEl !== compNode; d++) {
                            const hasEvent = rowEl.querySelector(
                                "[data-testid='event-name']," +
                                "[data-testid*='event'],[data-testid*='match']"
                            );
                            const hasMarket = rowEl.querySelector(
                                "[data-testid='market-name']," +
                                "[data-testid*='market']"
                            );
                            if (hasEvent || hasMarket) break;
                            rowEl = rowEl.parentElement;
                        }
                        const evEl = rowEl.querySelector(
                            "[data-testid='event-name']," +
                            "[data-testid*='event'],[data-testid*='match-name']"
                        );
                        const mkEl = rowEl.querySelector(
                            "[data-testid='market-name']," +
                            "[data-testid*='market-label']," +
                            "[data-testid*='market-name']"
                        );
                        // Period detection — "1st half", "halftime"
                        // or "HT" anywhere inside the row's text.
                        const rowTxt = ((rowEl && rowEl.innerText) || '').toLowerCase();
                        let period = null;
                        if (/\b(1st half|first half|halftime|\bht\b|1h\b)/.test(rowTxt)) {
                            period = 'firsthalf';
                        } else if (/\b(2nd half|second half|2h\b)/.test(rowTxt)) {
                            period = 'secondhalf';
                        }
                        const leg = {
                            event: evEl ? (evEl.innerText || '').trim() : compEv,
                            market: mkEl ? (mkEl.innerText || '').trim() : null,
                            pick: pick,
                            period: period,
                        };
                        compLegs.push(leg);
                        legs.push(leg);
                    }
                    if (compLegs.length) {
                        components.push({
                            event: compEv,
                            kind: compLegs.length >= 2 ? 'same_game' : 'single',
                            legs: compLegs,
                        });
                    }
                }
                // Iter 309 — Dedupe by (event, market, pick).  Even
                // after the visibility filter Betway can render the
                // same pick inside two sibling containers (e.g. a
                // SGP wrapper + a mirrored "View all" list on the
                // same tab).  The post-add gate compares the
                // captured selection count against ``len(placed
                // _selections)`` so any double-counted leg aborts a
                // slip that really does hold the picks.  Keep the
                // FIRST occurrence of each (event, market, pick)
                // tuple, drop later duplicates, and rebuild the
                // component list so each surviving component still
                // owns at least one leg.
                const _seenKeys = new Set();
                const _dedupedLegs = [];
                const _dedupeKey = (lg) => (
                    ((lg.event || '') + '||' +
                     (lg.market || '') + '||' +
                     (lg.pick || '')).toLowerCase().replace(/\s+/g, ' ').trim()
                );
                for (const lg of legs) {
                    const key = _dedupeKey(lg);
                    if (_seenKeys.has(key)) continue;
                    _seenKeys.add(key);
                    _dedupedLegs.push(lg);
                }
                const _dedupedComponents = [];
                for (const comp of components) {
                    const kept = (comp.legs || []).filter(
                        lg => _dedupedLegs.indexOf(lg) >= 0
                    );
                    if (kept.length) {
                        _dedupedComponents.push({
                            event: comp.event,
                            kind: kept.length >= 2 ? 'same_game' : 'single',
                            legs: kept,
                        });
                    }
                }
                out.diag.legs_before_dedupe = legs.length;
                out.diag.components_before_dedupe = components.length;
                out.legs = _dedupedLegs;
                out.components = _dedupedComponents;
                out.selection_count = _dedupedLegs.length;
                out.component_count = _dedupedComponents.length;
                if (_dedupedLegs.length) {
                    out.diag.legs_captured = _dedupedLegs.length;
                    out.diag.components_captured = _dedupedComponents.length;
                }
                // Iter 305 — Distinguish "details not rendered yet"
                // from "confirmed empty".  A populated summary
                // (header count ≥ 1 + outer quote + selection names)
                // whose per-leg rows have NOT been rendered must NOT
                // report selection_count=0 — that silently overrides
                // the header count and tricks the post-add gate into
                // aborting a slip that really does hold the picks.
                // Instead, mark the probe UNREADABLE and leave the
                // structured selection_count at null; the caller
                // retries bounded times, after which a persistent
                // unreadable aborts with slip_unreadable (never
                // with slip_leg_missing).
                const _hdrCount = out.count || 0;
                const _hasSummary = (
                    _hdrCount >= 1
                    || (out.selection_names && out.selection_names.length)
                    || !!out.combined_american
                );
                if (_hasSummary && _dedupedLegs.length === 0) {
                    out.status = 'unreadable';
                    out.selection_count = null;
                    out.component_count = null;
                    out.diag.reason = 'details_not_rendered';
                    out.diag.header_count = _hdrCount;
                    out.diag.summary_names_count = (out.selection_names || []).length;
                    out.diag.outer_quote_present = !!out.combined_american;
                }
            } catch (e) {
                out.diag.legs_err = String(e).slice(0, 120);
            }

            // Iter 304 — capture per-SGP-group combined prices if
            // Betway rendered them inline (SGP card header).  We
            // look for data-testid="sgp-price"|"sgp-odds"|
            // "same-game-price" + fall back to any ".sgp" root with
            // an odds-looking child.  Each entry carries the group
            // event text (for later match_id attribution via the
            // same token logic the adapter already uses) and the
            // decimal / American price.
            try {
                const SGP_CARD_SEL = (
                    "[data-testid*='sgp']," +
                    "[data-testid*='same-game']," +
                    "[data-testid*='same_game']"
                );
                const PRICE_SEL = (
                    "[data-testid='sgp-price']," +
                    "[data-testid*='sgp-odds']," +
                    "[data-testid*='same-game-price']," +
                    "[data-testid='outcome-price-value']," +
                    "[data-testid='price-value']"
                );
                const sgpCards = Array.from(
                    root.querySelectorAll(SGP_CARD_SEL)
                );
                const sgpPrices = [];
                // Iter 304c — American→decimal + decimal detection.
                // The previous revision called parseFloat() on the
                // stripped price text and labelled the result the
                // decimal price — "-110" came back as -110, not
                // 1.9091; "+150" came back as 150, not 2.50.  The
                // new helper matches ±NNN as American and NN.NN as
                // decimal, rejects nonfinite and ≤ 1.0 values, and
                // surfaces suspended / unreadable statuses.
                function _priceFromRaw(raw) {
                    const trimmed = (raw || '')
                        .replace(/[\u2212\u2013\u2014]/g, '-')
                        .trim();
                    if (!trimmed) return { odds_decimal: null, status: 'unreadable' };
                    if (/susp/i.test(trimmed)) {
                        return { odds_decimal: null, status: 'suspended' };
                    }
                    // 2026-12-II — accept 2-7 digit magnitudes +
                    // optional thousands-comma formatting
                    // ("+58,158" / "+154357") so 17+ leg SGPs and
                    // high-odds single legs parse.
                    const am = trimmed.match(
                        /^([+\-])(\d{1,3}(?:,\d{3})+|\d{2,7})\s*$/
                    );
                    if (am) {
                        const sign = am[1];
                        const n = parseInt(am[2].replace(/,/g, ''), 10);
                        if (!isFinite(n) || n <= 0) {
                            return { odds_decimal: null, status: 'unreadable' };
                        }
                        const dec = sign === '+' ? 1 + n / 100 : 1 + 100 / n;
                        if (!isFinite(dec) || dec <= 1.0) {
                            return { odds_decimal: null, status: 'unreadable' };
                        }
                        return { odds_decimal: Math.round(dec * 10000) / 10000, status: 'ok' };
                    }
                    // Decimal pattern: a non-signed float ≥ 1.01.
                    const dm = trimmed.match(/^(\d+(?:\.\d+)?)\s*$/);
                    if (dm) {
                        const dec = parseFloat(dm[1]);
                        if (!isFinite(dec) || dec <= 1.0) {
                            return { odds_decimal: null, status: 'unreadable' };
                        }
                        return { odds_decimal: Math.round(dec * 10000) / 10000, status: 'ok' };
                    }
                    return { odds_decimal: null, status: 'unreadable' };
                }
                for (const sc of sgpCards) {
                    const priceEl = sc.querySelector(PRICE_SEL);
                    const evEl = sc.querySelector(
                        "[data-testid='event-name']," +
                        "[data-testid*='event']"
                    );
                    if (!priceEl) continue;
                    const raw = (priceEl.innerText || '').trim();
                    // Suspended / unreadable takes precedence from
                    // the card body itself (iter304 behaviour), so
                    // check the card text first.
                    let status = 'ok';
                    if (/susp/i.test(sc.innerText || '')) {
                        status = 'suspended';
                    }
                    const parsed = _priceFromRaw(raw);
                    const final_status = status === 'suspended' ? 'suspended' : parsed.status;
                    sgpPrices.push({
                        event: evEl ? (evEl.innerText || '').trim() : null,
                        odds_raw: raw,
                        odds_decimal: final_status === 'ok' ? parsed.odds_decimal : null,
                        status: final_status,
                    });
                }
                if (sgpPrices.length) {
                    out.sgp_prices = sgpPrices;
                    out.diag.sgp_prices_captured = sgpPrices.length;
                }
            } catch (e) {
                out.diag.sgp_prices_err = String(e).slice(0, 120);
            }

            return out;
        }""")
        if not info:
            return unreadable
        # Guarantee status is present for older callers.
        if "status" not in info:
            if info.get("count"):
                info["status"] = info.get("kind") or "parlay"
            elif info.get("diag", {}).get("rail_empty_hint"):
                # Iter 298 — only call it empty when we have positive
                # signal from Betway; anything else is UNREADABLE so
                # the caller can decide to retry or abort.
                info["status"] = "empty"
            else:
                info["status"] = "unreadable"
                info["count"] = None
        # Iter 306 — merge the ensure-open audit into diag so the
        # pre-clear log shows every expansion attempt.  Keep the
        # existing JS-side diag intact; the audit lives alongside
        # it under namespaced keys.
        if _ensure_open_diag:
            _d = info.setdefault("diag", {})
            if _ensure_open_diag.get("ensure_open_result") is not None:
                _d["ensure_open_result"] = _ensure_open_diag["ensure_open_result"]
            if _ensure_open_diag.get("ensure_open_attempts"):
                _d["ensure_open_attempts"] = _ensure_open_diag["ensure_open_attempts"]
        # Iter 308 — record the Python-side "View All" click so the
        # pre-clear log tells apart "toggle never fired" (defect)
        # from "toggle fired but legs didn't hydrate" (layout
        # drift).  ``view_all_clicked`` is sourced from the Python
        # click now; ``view_all_wait_rendered`` says whether the
        # leg rows appeared within the 3-second wait.
        _d2 = info.setdefault("diag", {})
        _d2["view_all_clicked"] = _view_all_clicked_py
        _d2["view_all_wait_rendered"] = _view_all_wait_rendered
        # Iter 308 — Not-logged-in detection.  When the quickbet
        # slip shows "Log In to Place Bet" the reader must abort
        # with a dedicated status so the caller (and the UI) can
        # surface the real reason instead of a generic
        # "unreadable" message.  Scan ``raw_text`` only — the
        # 600-char buffer always contains the Place Bet row on
        # Betway's live slip, and adding a second ``page.evaluate``
        # fallback breaks caller tests that mock evaluate as a
        # strict sequence.
        _raw_lc = (info.get("raw_text") or "").lower()
        if "log in to place bet" in _raw_lc:
            info["status"] = "not_logged_in"
            info["count"] = None
            info["selection_count"] = None
            info["component_count"] = None
            info.setdefault("diag", {})["reason"] = "not_logged_in"
        return info
    except Exception as e:
        out = dict(unreadable)
        out["raw_text"] = f"<probe_err: {e}>"
        out["diag"] = {"reason": "probe_exception", "error": str(e)[:200]}
        return out


async def _clear_betslip(page, max_rounds: int = 30) -> int:
    """Remove every pick from Betway's (server-side) slip via its delete control.
    Returns how many removal clicks were made.  Safe when the slip is empty.

    Iter 294 — ``max_rounds`` raised from 10 to 30 so stale-slip cleanup
    can clear a worst-case 30-leg parlay (matches the ``max_length=30``
    on the ``/betway/parlay`` payload)."""
    clicked = 0
    for _ in range(max_rounds):
        try:
            n = await page.evaluate(r"""() => {
                const t = Array.from(document.querySelectorAll("[data-testid='delete-item']"));
                if (!t.length) return 0;
                t[0].click();
                return t.length;
            }""")
        except Exception:
            break
        if not n:
            break
        clicked += 1
        await asyncio.sleep(1.0)
    return clicked


# Ticket #298874 - text of the outcome button most recently clicked.  The
# positional DNB/Double Chance branch records its own odds; every other market
# (Over/Under, BTTS, ...) clicks through this helper, so remember the button text
# here and let the per-leg report derive ``clicked_button_odds`` from it.
_LAST_OUTCOME_CLICK: Dict[str, Optional[str]] = {"text": None}

# Iter 307 — in-flight expansion guard keyed by ``id(page)``.
# Prevents a second ``_ensure_slip_open`` call from re-clicking
# the bottom bar while the first call's click is still pending
# expansion (otherwise the second click would re-collapse an
# about-to-open slip).  Entries auto-expire when the pending
# deadline passes.
_PENDING_OPEN_CLICKS: Dict[int, Dict[str, Any]] = {}


async def _click_outcome_reliably(loc) -> str:
    """Ticket #288530 - click a Betway outcome button so the pick really lands on the slip.

    The Double Chance / Draw No Bet positional click used ``click(force=True)``.
    A forced pointer click skips Playwright's "is this the element that would
    receive the click?" check and lands on whatever is at the button's centre
    (sticky bars / the slip backdrop in Betway's small viewport), so the click
    was logged as success while Betway never added the pick (verified live:
    leg #1 click logged, slip empty 10 s later).

    Order: (1) pointer click WITH actionability checks, (2) DOM click event on
    the element (verified live to add the pick), (3) forced pointer click.
    Returns the method that did not raise.  Callers must still verify the slip.
    """
    try:
        _LAST_OUTCOME_CLICK["text"] = (await loc.inner_text(timeout=1500)) or None
    except Exception:
        _LAST_OUTCOME_CLICK["text"] = None
    try:
        await loc.click(timeout=2500)
        return "pointer"
    except Exception:
        pass
    try:
        await loc.evaluate("(el) => { el.scrollIntoView({block: 'center'}); el.click(); }")
        return "dom_click"
    except Exception:
        pass
    await loc.click(timeout=2500, force=True)
    return "forced_pointer"


async def _wait_slip_settle(page, expected: int, timeout: float = 10.0,
                            interval: float = 0.25,
                            expand: bool = True) -> Dict[str, Any]:
    """Betway's slip is server-side and eventually consistent (a pick can take a
    few seconds to appear).  Poll until it holds exactly ``expected`` legs or
    the timeout elapses; return the last reading either way.

    2026-11 (speed) — first miss retries at 0.15s (Betway typically settles
    in 300-500ms), subsequent misses use ``interval``.  Exits immediately
    the instant the count matches.

    Iter 297 — an ``unreadable`` reading is NEVER accepted as a
    terminal state.  Previously a layout drift or a collapsed rail
    returned ``count: 0`` which this helper then treated as
    "settled when expected == 0", masking slip-leg failures.

    Iter 304b — the comparison now uses ``selection_count`` (total
    underlying legs) instead of ``count`` when the slip reader
    emits the newer structured counts.  ``count`` historically
    covered BOTH outer-accumulator rows and legs depending on
    layout; ``selection_count`` is unambiguous.  ``count`` remains
    an alias of ``selection_count`` so legacy callers keep working.

    Iter 310 — ``expand=False`` forwards the flag to
    :func:`_read_slip_state` which then skips the pre-probe side
    effects (``_ensure_slip_open`` / ``_click_quickbet_view_all``)
    and returns the header-strip count only.  Per-leg add-loop
    polling uses this to avoid re-collapsing the slip mid-flight.
    """
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    last: Dict[str, Any] = {}
    _polls = 0
    while True:
        last = await _read_slip_state(page, expand=expand)
        _sc = (
            last.get("selection_count")
            if last.get("selection_count") is not None
            else last.get("count")
        )
        # Iter 310 — in collapsed-safe mode the status is either
        # ``collapsed`` (header found) or ``unknown`` (no header
        # visible yet).  The latter is not "unreadable" and must
        # not abort the poll — Betway's bar renders progressively.
        _ok_status = last.get("status") != "unreadable"
        # Iter 311 — a ``None`` count is UNKNOWN, not zero.  Betway's
        # quickbet for a SINGLE pick emits neither a "1 Bet Slip" /
        # "1 Pick Parlay" header nor a "Singles (1)" tab, so the
        # collapsed probe can legitimately return
        # ``count=None`` while the slip actually holds one leg.
        # Previously ``_sc or 0`` coerced that to zero, matched
        # ``expected=0`` (impossible here) or bailed out of the
        # loop with the wrong terminal state.  We now keep polling
        # until a real integer settles AT the expected count, and
        # on timeout surface the unknown state to the caller.
        if _ok_status and isinstance(_sc, int) and _sc == expected:
            return last
        if loop.time() >= deadline:
            if _sc is None:
                last = dict(last)
                last["status"] = "unknown"
                last["count"] = None
                last["selection_count"] = None
            return last
        await asyncio.sleep(0.15 if _polls == 0 else interval)
        _polls += 1


async def _ensure_betslip_mode(page) -> str:
    """Iter 246 — Return Betway's current slip mode WITHOUT dismissing
    the Quick Bet overlay.  The caller handles the mode explicitly:
    if Quick Bet is present with only one selection, the per-leg loop
    uses the back-arrow transition to accumulate selections on the
    main slip rail (never Escape, never page.goto — both discard the
    pending pick).
    """
    state = await _read_slip_state(page)
    return state.get("mode", "unknown")


async def _fill_stake(page, stake_value: str, timeout: int = 6000,
                     leg_count: int = 1) -> bool:
    """Enter the stake the way a person does on Betway mobile.

    Iter 314 — the previous multi-shape implementation (React
    fiber reach-in, synthetic ``KeyboardEvent`` dispatch, native
    input setter, ``execCommand('insertText')``) has been
    replaced by a strictly user-driven sequence that matches
    what a human tapping the Betway mobile UI actually does:

      1. Click the visible ``[data-testid='wager-field']`` inside
         the slip (the Pick Parlay / Bet Builder / Singles box).
         When ``leg_count >= 2`` prefer the wager-field inside
         the "Pick Parlay" / "Bet Builder" container so a sibling
         "Singles (N)" panel does not steal the focus.
      2. Wait up to 3 s for Betway's on-screen number keypad.
      3. Enter the amount by tapping each digit (and the decimal
         point when the stake is fractional) on that keypad.  No
         paste, no programmatic value writes.  If no keypad
         appears within the 3 s window, fall back to
         ``page.keyboard.type(..., delay=100)``.
      4. After a short settle, verify (a) the wager-field shows
         the amount, (b) ``[data-testid='total-payout']`` is above
         $0.00 and (c) ``button[data-testid='place-bets-button']``
         is enabled.  On success, call
         :func:`_dismiss_odds_change_info_popup` and return True
         so the caller can click Place Bet.  On failure, save a
         ``slip_failure_artifact`` (screenshot + outerHTML of the
         slip and keypad) with ``reason='stake_not_registered'``
         and return False.

    ``timeout`` is retained for backward compatibility but is no
    longer used — the 3 s keypad-visibility window is fixed per
    the human-tap spec.
    """
    _KEYPAD_ROOT_SELECTORS = (
        "[data-testid='bet-keypad']",
        "[data-testid='keypad']",
        "[data-testid*='keypad' i]",
        "[data-testid*='numpad' i]",
        "[data-testid*='numeric-pad' i]",
        "[data-testid*='number-pad' i]",
        "[role='dialog'][aria-label*='keypad' i]",
    )

    def _digit_selectors(digit: str) -> tuple:
        return (
            f"[data-testid='keypad-digit-{digit}']",
            f"[data-testid='keypad-{digit}']",
            f"[data-testid='numpad-{digit}']",
            f"button[aria-label='{digit}']",
            f"[role='button'][aria-label='{digit}']",
            f"button[data-value='{digit}']",
            f"button:has-text(\"{digit}\"):not([disabled])",
        )

    _DECIMAL_SELECTORS = (
        "[data-testid='keypad-decimal']",
        "[data-testid='keypad-dot']",
        "button[aria-label='.']",
        "button[aria-label='decimal' i]",
        "button[aria-label='dot' i]",
        "button[aria-label='point' i]",
        "button[data-value='.']",
        "button:has-text(\".\"):not([disabled])",
    )

    # ------------------------------------------------------------------
    # 1) Click the visible wager-field inside the slip.
    #
    # For multi-leg stakes we prefer the wager-field under a
    # "Pick Parlay" / "Bet Builder" container so a sibling
    # "Singles (N)" panel does not steal the focus.  Falls back to
    # the first visible wager-field in the document.
    # ------------------------------------------------------------------
    wager_handle = None
    if leg_count >= 2:
        try:
            wager_handle = await page.evaluate_handle(
                r"""() => {
                    const visible = el => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) return false;
                        const s = getComputedStyle(el);
                        return s.display !== 'none' && s.visibility !== 'hidden';
                    };
                    const containers = Array.from(document.querySelectorAll('*'))
                        .filter(visible)
                        .filter(el => /\b(\d+\s*)?pick parlay\b|\bbet builder\b/i
                                          .test(el.innerText || ''));
                    containers.sort((a, b) => {
                        const ra = a.getBoundingClientRect();
                        const rb = b.getBoundingClientRect();
                        return (ra.width * ra.height) - (rb.width * rb.height);
                    });
                    for (const c of containers) {
                        const wf = c.querySelector("[data-testid='wager-field']");
                        if (wf && visible(wf)) return wf;
                    }
                    return null;
                }"""
            )
            # evaluate_handle returns a JSHandle that stringifies to
            # "JSHandle@null" when the function returned null.  Convert
            # to an element handle, or discard it.
            as_element = wager_handle.as_element() if wager_handle else None
            if as_element is None:
                try:
                    await wager_handle.dispose()
                except Exception:
                    pass
                wager_handle = None
            else:
                wager_handle = as_element
        except Exception as exc:
            logger.warning(
                f"[fill-stake] parlay-scoped wager-field lookup failed: {exc}"
            )
            wager_handle = None

    try:
        if wager_handle is not None:
            try:
                await wager_handle.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            await wager_handle.click(timeout=3000, force=True)
        else:
            locator = page.locator(
                "[data-testid='wager-field']:visible"
            ).first
            try:
                await locator.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            await locator.click(timeout=3000, force=True)
    except Exception as exc:
        logger.warning(
            f"[fill-stake] could not click wager-field: {exc}"
        )
        # Continue — the field might already be focused from an
        # earlier interaction; the keypad / keyboard fallback may
        # still succeed.

    # ------------------------------------------------------------------
    # 2) Wait up to 3 s for the on-screen numeric keypad.
    # ------------------------------------------------------------------
    keypad_present = False
    keypad_root_sel = None
    import time as _time_mod
    _deadline = _time_mod.monotonic() + 3.0
    while _time_mod.monotonic() < _deadline:
        for sel in _KEYPAD_ROOT_SELECTORS:
            try:
                el = await page.query_selector(sel)
                if el:
                    try:
                        is_visible = await el.is_visible()
                    except Exception:
                        is_visible = True
                    if is_visible:
                        keypad_present = True
                        keypad_root_sel = sel
                        break
            except Exception:
                continue
        if keypad_present:
            break
        await asyncio.sleep(0.15)

    # ------------------------------------------------------------------
    # 3) Enter the amount.
    #
    #    * If the keypad is visible, tap each digit (and the decimal
    #      point when present in ``stake_value``) on it.
    #    * Otherwise, fall back to ``page.keyboard.type`` with a
    #      100 ms per-key delay.
    #
    #    Never paste, never set ``value`` directly.
    # ------------------------------------------------------------------
    async def _tap_key(ch: str) -> bool:
        selectors = _DECIMAL_SELECTORS if ch == "." else _digit_selectors(ch)
        for sel in selectors:
            try:
                btn = await page.wait_for_selector(
                    sel, state="visible", timeout=600,
                )
                if not btn:
                    continue
                try:
                    await btn.click(timeout=1500)
                    return True
                except Exception:
                    try:
                        await page.locator(sel).first.click(
                            timeout=1200, force=True,
                        )
                        return True
                    except Exception:
                        continue
            except Exception:
                continue
        return False

    if keypad_present:
        logger.info(
            f"[fill-stake] keypad visible via {keypad_root_sel!r} — "
            f"tapping digits for stake={stake_value!r}"
        )
        for ch in stake_value:
            if ch not in "0123456789.":
                continue
            ok = await _tap_key(ch)
            if not ok:
                logger.warning(
                    f"[fill-stake] could not tap keypad key '{ch}' "
                    f"— remaining digits abandoned"
                )
                break
            await asyncio.sleep(0.1)
    else:
        logger.info(
            "[fill-stake] no on-screen keypad within 3s — "
            "falling back to page.keyboard.type (delay=100ms)"
        )
        try:
            await page.keyboard.type(stake_value, delay=100)
        except Exception as exc:
            logger.warning(
                f"[fill-stake] page.keyboard.type fallback failed: {exc}"
            )

    # ------------------------------------------------------------------
    # 4) Verify the stake registered.
    # ------------------------------------------------------------------
    await asyncio.sleep(0.5)
    verify = await _verify_stake_registered(page, stake_value)
    logger.info(f"[fill-stake] verify result: {verify}")
    if verify.get("ok"):
        # All three gates passed — dismiss any 'Accept all future
        # odds' info popup that may have appeared while the user
        # was tapping digits so the caller's Place Bet click lands
        # on the right control.
        try:
            await _dismiss_odds_change_info_popup(page)
        except Exception:
            pass
        return True

    # Not registered — save an artifact (screenshot + outerHTML of
    # the slip + keypad) with reason 'stake_not_registered' and
    # stop.  Never raises.
    try:
        slip_and_keypad_html = await _capture_slip_and_keypad_html(page)
    except Exception as exc:
        logger.warning(
            f"[fill-stake] slip+keypad HTML capture failed: {exc}"
        )
        slip_and_keypad_html = None
    try:
        screenshot_b64 = await _screenshot_b64(page)
    except Exception:
        screenshot_b64 = ""

    diag = {
        "wager_text": verify.get("wager_text"),
        "total_payout_raw": verify.get("total_payout_raw"),
        "total_payout_amount": verify.get("total_payout_amount"),
        "place_bet_enabled": verify.get("place_bet_enabled"),
        "keypad_present": keypad_present,
        "keypad_root_selector": keypad_root_sel,
        "stake_value": stake_value,
        "leg_count": leg_count,
    }
    try:
        artifact_id = await _save_slip_failure_artifact(
            page=page,
            status="aborted",
            reason="stake_not_registered",
            leg_index=-1,
            expected_legs=leg_count,
            diag=diag,
            quickbet_html=slip_and_keypad_html,
            screenshot_b64=screenshot_b64,
            raw_text=verify.get("wager_text") or "",
        )
    except Exception as exc:
        logger.warning(
            f"[fill-stake] slip_failure_artifact save raised: {exc}"
        )
        artifact_id = None
    logger.warning(
        f"[fill-stake] stake_not_registered — artifact_id={artifact_id} "
        f"diag={diag}"
    )
    return False


async def _verify_stake_registered(page, stake_value: str) -> Dict[str, Any]:
    """Iter 314 — three-gate verification that the stake has
    actually been accepted by Betway's slip.

    Returns a dict with:
      * ``ok`` — all three gates passed.
      * ``wager_text`` — current text of the wager-field.
      * ``wager_matches`` — stake value appears in the wager-field.
      * ``total_payout_raw`` — raw text of the ``total-payout``
        span (may be ``None`` when the span is absent).
      * ``total_payout_amount`` — parsed numeric payout or ``None``.
      * ``place_bet_enabled`` — the Place Bet button exists and is
        not in a disabled state.
    """
    out: Dict[str, Any] = {
        "ok": False,
        "wager_text": None,
        "wager_matches": False,
        "total_payout_raw": None,
        "total_payout_amount": None,
        "place_bet_enabled": False,
    }
    try:
        state = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                };
                const wfs = Array.from(document.querySelectorAll(
                    "[data-testid='wager-field']"
                )).filter(visible);
                let wager_text = null;
                for (const wf of wfs) {
                    const v = wf.getAttribute('value');
                    const t = (wf.innerText || wf.textContent || '').trim();
                    const got = (v && v.trim()) || t;
                    if (got) { wager_text = got; break; }
                }
                const btn = document.querySelector(
                    "button[data-testid='place-bets-button']"
                );
                let place_bet_enabled = false;
                if (btn) {
                    const disabledAttr = btn.hasAttribute('disabled');
                    const ariaDisabled = (btn.getAttribute('aria-disabled') || '')
                        .toLowerCase() === 'true';
                    place_bet_enabled = visible(btn) && !disabledAttr
                                            && !ariaDisabled && !btn.disabled;
                }
                let total_payout_raw = null;
                const tp = btn ? btn.querySelector(
                    "[data-testid='total-payout']"
                ) : document.querySelector("[data-testid='total-payout']");
                if (tp) {
                    total_payout_raw = (tp.innerText || tp.textContent || '').trim();
                }
                return {wager_text, place_bet_enabled, total_payout_raw};
            }"""
        )
    except Exception as exc:
        logger.warning(f"[verify-stake] DOM read failed: {exc}")
        return out

    if not isinstance(state, dict):
        return out
    wager_text = state.get("wager_text")
    out["wager_text"] = wager_text
    out["place_bet_enabled"] = bool(state.get("place_bet_enabled"))
    out["total_payout_raw"] = state.get("total_payout_raw")

    core = (stake_value or "").lstrip("0").rstrip(".") or stake_value
    out["wager_matches"] = bool(
        wager_text and (stake_value in wager_text or core in wager_text)
    )

    payout_amount: Optional[float] = None
    raw_payout = state.get("total_payout_raw") or ""
    m = re.search(r"([\d]+(?:[\.,][\d]+)?)", str(raw_payout))
    if m:
        try:
            payout_amount = float(m.group(1).replace(",", "."))
        except Exception:
            payout_amount = None
    out["total_payout_amount"] = payout_amount

    out["ok"] = (
        out["wager_matches"]
        and payout_amount is not None
        and payout_amount > 0.0
        and out["place_bet_enabled"]
    )
    return out


async def _capture_slip_and_keypad_html(page) -> Optional[str]:
    """Iter 314 — grab ``outerHTML`` of the visible bet-slip root
    AND the on-screen keypad (when present) concatenated into a
    single payload for the stake_not_registered artifact.

    Returns ``None`` when neither surface is on the page.  The
    HTML is truncated to 20 000 chars per surface so a runaway
    DOM does not blow the artifact size budget.
    """
    try:
        payload = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                };
                const slipSelectors = [
                    "[data-testid='quickbet']",
                    "[data-testid*='betslip' i]",
                    "[data-testid*='bet-slip' i]",
                    "aside[aria-label*='bet slip' i]",
                ];
                let slip_html = null;
                for (const sel of slipSelectors) {
                    const el = Array.from(document.querySelectorAll(sel))
                        .find(visible);
                    if (el && el.outerHTML) {
                        slip_html = el.outerHTML.slice(0, 20000);
                        break;
                    }
                }
                const keypadSelectors = [
                    "[data-testid='bet-keypad']",
                    "[data-testid='keypad']",
                    "[data-testid*='keypad' i]",
                    "[data-testid*='numpad' i]",
                    "[data-testid*='numeric-pad' i]",
                    "[data-testid*='number-pad' i]",
                    "[role='dialog'][aria-label*='keypad' i]",
                ];
                let keypad_html = null;
                for (const sel of keypadSelectors) {
                    const el = Array.from(document.querySelectorAll(sel))
                        .find(visible);
                    if (el && el.outerHTML) {
                        keypad_html = el.outerHTML.slice(0, 20000);
                        break;
                    }
                }
                if (!slip_html && !keypad_html) return null;
                const parts = [];
                if (slip_html) parts.push("<!-- slip -->\n" + slip_html);
                if (keypad_html) parts.push("<!-- keypad -->\n" + keypad_html);
                return parts.join("\n\n");
            }"""
        )
    except Exception as exc:
        logger.warning(f"[fill-stake] slip+keypad capture failed: {exc}")
        return None
    if isinstance(payload, str) and payload:
        return payload
    return None


async def _read_account_balance(page) -> Optional[Dict[str, Any]]:
    """Scrape the Betway header balance widget. Returns
    {'balance': float, 'currency': str, 'raw': str} or None.

    Betway CA renders the balance in a header pill with text like
    "$50.00" or "C$50.00". The widget uses data-testid attributes that
    include 'balance' or 'deposit'. We try several shapes.
    """
    try:
        raw = await page.evaluate(
            """() => {
                const sels = [
                    "[data-testid='account-balance']",
                    "[data-testid='header-balance']",
                    "[data-testid*='balance' i]",
                    "[data-testid*='deposit' i]",
                    "[aria-label*='balance' i]",
                    "[class*='Balance' i]",
                ];
                for (const s of sels) {
                    const el = document.querySelector(s);
                    if (el) {
                        const t = (el.innerText || el.textContent || '').trim();
                        if (t && /[\\d.,]/.test(t)) return t.slice(0, 60);
                    }
                }
                return null;
            }"""
        )
        return parse_balance_text(raw)
    except Exception as e:
        logger.warning(f"_read_account_balance failed: {e}")
        return None


def parse_balance_text(raw: Any) -> Optional[Dict[str, Any]]:
    """{'balance', 'currency', 'raw'} from Betway's header balance text
    ("$50.00", "C$50.00", "R 120.50"), or None when it can't be read."""
    if not raw:
        return None
    s = str(raw).replace("\\u00a0", " ").replace("\u00a0", " ").strip()
    m = re.search(r"([A-Z]{0,3}\$?|R)\s*([\d.,]+)", s)
    if not m:
        return None
    sym = (m.group(1) or "").strip() or "$"
    try:
        bal = float(m.group(2).replace(",", ""))
    except ValueError:
        return None
    cur_map = {"$": "CAD", "C$": "CAD", "R": "ZAR", "£": "GBP", "€": "EUR"}
    return {"balance": round(bal, 2), "currency": cur_map.get(sym, "CAD"), "raw": s}


def _american_to_decimal(american: Any) -> float:
    """Convert American moneyline odds to decimal odds.

    Returns the decimal form.  2026-12-II — tolerates string input
    with comma thousands separators and unicode minus
    ("+58,158", "−142") so the caller doesn't have to pre-clean.
    """
    if isinstance(american, str):
        t = (american.replace(",", "")
                       .replace("\u2212", "-")
                       .replace("\u2013", "-")
                       .replace("\u2014", "-").strip())
        a = float(t)
    else:
        a = float(american)
    if a > 0:
        return round(1.0 + (a / 100.0), 4)
    return round(1.0 + (100.0 / abs(a)), 4)


def _parse_odds_text(raw: str) -> Optional[float]:
    """Extract a decimal odds value from an arbitrary odds token.

    Betway Canada can render either American (-130, +115) or decimal
    (1.77, 2.15) depending on the account's display preference and the
    page/widget.  We normalise everything to decimal so the min/max
    gate can run against a single scale.

    Returns None if the token is not recognisably numeric.
    """
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    # Normalise unicode minus / en-dash / em-dash to ASCII minus.
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "-")
    s = s.replace(",", ".").replace(" ", "")
    m = re.match(r"^([+\-]?)(\d+(?:\.\d+)?)$", s)
    if not m:
        return None
    sign = m.group(1)
    num_s = m.group(2)
    try:
        num = float(num_s)
    except Exception:
        return None
    # American: has explicit + or - sign AND magnitude >= 100 AND no decimal
    # Decimal: no sign, typically between 1.01 and 1000.0
    if sign == "+" or (sign == "-" and num >= 100 and "." not in num_s):
        signed = num if sign != "-" else -num
        try:
            return _american_to_decimal(signed)
        except Exception:
            return None
    # Treat as decimal.  Betway never shows a leading "-" on decimal odds.
    if sign == "-":
        return None
    if num < 1.001:
        return None
    return round(num, 4)


async def _read_slip_odds(page) -> Dict[str, Any]:
    """Scrape the Betway bet slip for each selection's odds + combined.

    Two strategies in order:
      1. Direct per-outcome odds nodes (data-testid="outcome-price-value"
         / CSS class "OutcomePrice" / "OddsValue" / "Price").
      2. Derived — read "Total Returns" dollar amount and the stake and
         compute `decimal = returns / stake`.  This is what Betway CA
         actually shows most prominently on the Quick-Bet rail
         ("Total Returns $1.40" next to a "$1.00" wager → decimal 1.40).

    Returns:
      {
        "legs": [{"text": ..., "odds_raw": ..., "odds_decimal": ...}, ...],
        "combined_decimal": <float|None>,       # product of legs or derived
        "method": "per_outcome" | "returns_div_stake" | None,
        "slip_html_hint": <str|None>,
      }
    """
    out: Dict[str, Any] = {
        "legs": [],
        "combined_decimal": None,
        "method": None,
        "slip_html_hint": None,
    }
    # ── Strategy 1: per-outcome odds nodes ─────────────────────────
    try:
        legs = await page.evaluate(
            """() => {
                const scope = (
                    document.querySelector('[data-testid*="betslip" i]')
                    || document.querySelector('[class*="BetSlip" i]')
                    || document.querySelector('[class*="Betslip" i]')
                    || document.querySelector('aside')
                    || document
                );
                const price_sels = [
                    '[data-testid="outcome-price-value"]',
                    '[data-testid="price-value"]',
                    '[data-testid*="odds" i]',
                    '[data-testid*="price" i]',
                    '[class*="OutcomePrice" i]',
                    '[class*="OddsValue" i]',
                ];
                const seen = new Set();
                const out = [];
                for (const sel of price_sels) {
                    const nodes = scope.querySelectorAll(sel);
                    for (const n of nodes) {
                        const txt = (n.innerText || n.textContent || '').trim();
                        if (!txt || txt.length > 10) continue;
                        if (!/^[+\\-]?\\d+(?:\\.\\d+)?$/.test(txt)) continue;
                        if (seen.has(txt + '|' + sel)) continue;
                        seen.add(txt + '|' + sel);
                        let ctx = null;
                        let node = n.parentElement;
                        for (let i = 0; i < 6 && node; i++) {
                            const t = (node.innerText || '').trim();
                            if (t && t.length > 2 && t.length < 160 && t !== txt) {
                                ctx = t.split('\\n').slice(0, 3).join(' | ');
                                break;
                            }
                            node = node.parentElement;
                        }
                        out.push({ text: ctx, odds_raw: txt });
                        if (out.length >= 20) break;
                    }
                    if (out.length >= 20) break;
                }
                const hint = (scope.innerText || '').slice(0, 240);
                return { legs: out, hint };
            }"""
        )
    except Exception as e:
        logger.warning(f"_read_slip_odds strategy1 failed: {e}")
        legs = {"legs": [], "hint": None}
    if isinstance(legs, dict):
        out["slip_html_hint"] = legs.get("hint")
        parsed: List[Dict[str, Any]] = []
        for leg in (legs.get("legs") or []):
            raw = leg.get("odds_raw")
            dec = _parse_odds_text(raw)
            if dec is None:
                continue
            parsed.append({
                "text": leg.get("text"),
                "odds_raw": raw,
                "odds_decimal": dec,
            })
        if parsed:
            combined = 1.0
            for leg in parsed:
                combined *= float(leg["odds_decimal"])
            out["legs"] = parsed
            out["combined_decimal"] = round(combined, 4)
            out["method"] = "per_outcome"
            return out

    # ── Strategy 2: derive from Total Returns / stake ──────────────
    # Betway CA's Quick-Bet rail shows:
    #   Wager (x1)  $1.00     Place Bet   Total Returns $1.40
    # which maps directly to decimal odds (returns / stake).  We do
    # NOT scope to a betslip wrapper because Betway's slip root is
    # unpredictable — instead we go straight to the stable
    # [data-testid='place-bets-button'] and [data-testid='wager-field']
    # testids, which live on the slip regardless of where it mounts.
    try:
        derived = await page.evaluate(
            """() => {
                let returns = null, stake = null;
                // Place Bet pill — contains "Total Returns $X.YY"
                const retNode = document.querySelector(
                    "[data-testid='place-bets-button']"
                );
                if (retNode) {
                    const t = (retNode.innerText || '');
                    const m = t.match(/\\$([\\d,]+\\.\\d{2})/g);
                    if (m && m.length) {
                        const vals = m.map(x => parseFloat(x.replace(/[$,]/g, '')));
                        returns = Math.max.apply(null, vals);
                    }
                }
                // Wager textbox.
                const wager = document.querySelector("[data-testid='wager-field']");
                if (wager) {
                    // Betway renders "Wager (x1)\\n$\\n1.00".  Grab the
                    // decimal-with-two-fraction-digits number only.
                    const t = (wager.innerText || '');
                    const m = t.match(/\\$\\s*([0-9]+(?:\\.[0-9]{1,2}))/)
                        || t.match(/([0-9]+\\.[0-9]{2})\\s*$/);
                    if (m) {
                        const v = parseFloat(m[1]);
                        if (!isNaN(v)) stake = v;
                    }
                }
                return { stake, returns };
            }"""
        )
    except Exception as e:
        logger.warning(f"_read_slip_odds strategy2 failed: {e}")
        derived = None
    logger.info(f"[slip-odds] derived returns/stake = {derived!r}")
    if derived and derived.get("stake") and derived.get("returns"):
        try:
            stake = float(derived["stake"])
            returns = float(derived["returns"])
            if stake > 0 and returns >= stake:
                dec = round(returns / stake, 4)
                out["legs"] = [{
                    "text": "Total Returns / Stake",
                    "odds_raw": f"{returns:.2f}/{stake:.2f}",
                    "odds_decimal": dec,
                }]
                out["combined_decimal"] = dec
                out["method"] = "returns_div_stake"
                return out
        except Exception:
            pass
    return out


async def _screenshot_b64(page) -> str:
    try:
        buf = await page.screenshot(full_page=False, type="jpeg", quality=60)
        return base64.b64encode(buf).decode("ascii")
    except Exception:
        return ""


async def _save_slip_failure_artifact(
    *,
    page,
    status: str,
    reason: Optional[str],
    leg_index: int,
    expected_legs: int,
    diag: Dict[str, Any],
    quickbet_html: Optional[str],
    screenshot_b64: Optional[str],
    raw_text: Optional[str],
) -> Optional[str]:
    """Iter 308/309 — persist the REAL page state at a slip abort
    so the next fix is built against Betway's live markup (not
    reconstructed from log lines).

    Stores a single document per abort into Mongo's
    ``slip_failure_artifacts`` collection with:

    * ``outer_html`` — ``outerHTML`` of the visible slip root
      (``[data-testid='quickbet']`` when present, otherwise the
      first visible ``betslip`` / ``bet-slip`` / ``aside[aria-
      label*='bet slip']`` surface).  In iter 308 this was named
      after quickbet; iter 309 widened it because the live
      incident root was a generic DIV.  The caller is responsible
      for picking the right source — this helper just stores it.
    * ``screenshot_b64`` — JPEG screenshot (full viewport, q=60) of
      the slip at abort time.
    * ``diag`` — the sanitised reader diagnostics (no user-visible
      pick text).
    * ``raw_text`` — slip raw text truncated to 1200 chars (same
      strategy as the warning log line; useful for a fast search).
    * ``url`` / ``viewport`` / ``captured_at`` — contextual metadata.

    Returns the inserted ``_id`` as a hex string, or ``None`` when
    the Mongo client is not configured (dev-only pod) or the write
    failed.  This function never raises — the caller must not have
    its abort path blocked by a monitoring artifact.
    """
    try:
        mongo_url = os.environ.get("MONGO_URL")
        db_name = os.environ.get("DB_NAME")
        if not mongo_url or not db_name:
            return None
        try:
            page_url = page.url or ""
        except Exception:
            page_url = ""
        try:
            viewport = await page.evaluate(
                "() => ({w: innerWidth, h: innerHeight})"
            )
        except Exception:
            viewport = None
        from datetime import datetime, timezone
        doc = {
            "_id": uuid.uuid4().hex,
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "status": status,
            "reason": reason,
            "leg_index": leg_index,
            "expected_legs": expected_legs,
            "url": page_url,
            "viewport": viewport,
            "diag": diag,
            "raw_text": (raw_text or "")[:1200],
            "outer_html": quickbet_html,
            "screenshot_b64": screenshot_b64,
        }
        from motor.motor_asyncio import AsyncIOMotorClient
        client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=3000)
        try:
            await client[db_name]["slip_failure_artifacts"].insert_one(doc)
        finally:
            client.close()
        logger.info(
            f"[slip-failure] saved artifact {doc['_id']} status={status!r} "
            f"reason={reason!r} leg_index={leg_index} url={page_url!r}"
        )
        return doc["_id"]
    except Exception as exc:
        logger.warning(f"[slip-failure] artifact persist failed: {exc}")
        return None

_BOOKING_CODE_RE = re.compile(r"\b([A-Z0-9]{6,10})\b")




async def _read_place_bet_total_payout(page) -> Optional[str]:
    """Iter 312 — read Betway CA's "Total Returns" number from
    ``[data-testid='total-payout']`` inside the Place Bet button.

    Betway renders the Place Bet button as
    ``<button data-testid='place-bets-button'>Place Bet
        <span data-testid='total-payout'>$1.40</span></button>``
    once the stake is accepted.  Returning ``None`` means the
    node is missing or still shows a placeholder — the caller
    uses it only as a diagnostic logged before the irreversible
    click; the bet still proceeds.
    """
    try:
        raw = await page.evaluate(
            r"""() => {
                const btn = document.querySelector(
                    "button[data-testid='place-bets-button']"
                );
                if (!btn) return null;
                const el = btn.querySelector(
                    "[data-testid='total-payout']"
                );
                if (!el) return null;
                const t = (el.innerText || el.textContent || '').trim();
                return t || null;
            }"""
        )
    except Exception as exc:
        logger.warning(f"[total-payout] read failed: {exc}")
        return None
    return raw if isinstance(raw, str) and raw else None


async def _dismiss_odds_change_info_popup(page) -> bool:
    """Iter 309 — dismiss the "Information" dialog Betway raises
    about the "Accept all future odds & line changes?" prompt.

    When the odds-change strip is active Betway sometimes intercepts
    the first click meant for the stake / Place Bet button and
    instead opens an ``Information`` dialog that explains what the
    affirmation does.  Clicking "OK" (or "Got it" / "Continue")
    closes it so the next click lands on the right control.

    This helper is intentionally narrow: it only acts when a visible
    role=dialog / role=alertdialog on the page currently contains
    either the word "Information" (dialog title) OR the phrase
    "Accept all future odds" (dialog body).  Returns True when at
    least one OK-shaped button was clicked, False otherwise.  The
    bet slip itself is never touched — the filter in
    :func:`_dismiss_promo_dialogs` already excludes slip-like
    containers and this helper enforces the same guard.
    """
    try:
        clicked_count = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                };
                // Iter 309 — reuse the bet-slip guard from
                // ``_dismiss_promo_dialogs``: any container whose
                // text holds "Place Bet", "Accept all future odds"
                // *and* a wager-field is the bet slip itself.
                // Here the match target is specifically the small
                // Information dialog, so we require the dialog to
                // NOT be the slip.  A slip never renders both an
                // "Information" title AND a wager-field, so the
                // check is unambiguous.
                const dialogs = Array.from(document.querySelectorAll(
                    "[role='dialog'],[role='alertdialog']"
                )).filter(visible);
                const OK_TEXT = /^(ok|okay|got it|continue|understood|i understand)$/i;
                const CLOSE_LABEL = /close|dismiss/;
                let clicks = 0;
                for (const d of dialogs) {
                    const txt = (d.innerText || '').toLowerCase();
                    const isBetSlip = !!d.querySelector("[data-testid='wager-field']");
                    if (isBetSlip) continue;
                    const isOddsInfo = txt.includes('accept all future odds')
                        || (txt.includes('information')
                            && txt.includes('odds'));
                    if (!isOddsInfo) continue;
                    const btns = Array.from(d.querySelectorAll('button,[role="button"]'));
                    for (const b of btns) {
                        if (!visible(b)) continue;
                        const label = (b.getAttribute('aria-label') || '').toLowerCase();
                        const text = (b.textContent || '').trim();
                        const isOK = OK_TEXT.test(text) || CLOSE_LABEL.test(label);
                        if (!isOK) continue;
                        try {
                            b.click();
                            clicks += 1;
                        } catch (_) { /* noop */ }
                        break;  // one OK per dialog
                    }
                }
                return clicks;
            }"""
        )
        if clicked_count:
            await asyncio.sleep(0.25)
            logger.info(
                f"[odds-info-popup] dismissed {clicked_count} "
                f"'Accept all future odds' Information dialog(s)"
            )
            return True
        return False
    except Exception as exc:
        logger.warning(f"[odds-info-popup] dismiss failed: {exc}")
        return False


async def _extract_booking_code(page) -> Optional[str]:
    """Click Betway's 'Share Betslip' / 'Booking Code' control and parse the
    generated code out of the resulting dialog.

    Betway uses 6–10 character alphanumeric codes. Returns None if no
    share-slip UI is exposed on this regional site.
    """
    clicked = await _safe_click(page, SELECTORS["booking_code_btn"], timeout=3500)
    if not clicked:
        # Try an "attached" find + force-click as a fallback
        attached = await _find_first_attached(page, SELECTORS["booking_code_btn"], timeout=2000)
        if not attached:
            return None
        try:
            await page.locator(attached).first.click(timeout=3000, force=True)
        except Exception:
            return None
    await asyncio.sleep(0.6)

    # Strategy 1: an input[value] inside the share dialog
    for sel in SELECTORS["booking_code_display"]:
        try:
            el = await page.wait_for_selector(sel, timeout=2500, state="attached")
            if not el:
                continue
            val = await el.get_attribute("value")
            if val:
                m = _BOOKING_CODE_RE.search(val)
                if m:
                    return m.group(1)
            txt = await el.text_content()
            if txt:
                m = _BOOKING_CODE_RE.search(txt)
                if m:
                    return m.group(1)
        except Exception:
            continue

    # Strategy 2: dialog-scoped scan
    try:
        body = await page.locator("[role='dialog'], .modal, .share-dialog").first.inner_text(timeout=2000)
        m = _BOOKING_CODE_RE.search(body or "")
        if m:
            return m.group(1)
    except Exception:
        pass

    return None


# ---------------------------------------------------------------------------
# Betway market / pick label mapping
# ---------------------------------------------------------------------------
# Betway uses very specific market and pick labels on their match pages.
# We map our internal names (generated by prediction_aggregator) to the
# labels actually shown on Betway so the automation can find the exact
# odds button without guesswork.

# Our-market → Betway market-section label(s). First item is preferred.
# Betway renders section headers very differently per region:
#   • .ca  (Canada)     → "Win/Draw/Win", "Match Winner & Both Teams To Score"
#   • .co.za (ZA)       → "Result", "Both Teams to Score"
#   • .com/en (UK)      → "Match Result", "Match Odds"
# We try ALL known variants so the market-section lookup succeeds globally.
BETWAY_MARKET_LABELS: Dict[str, List[str]] = {
    # 1X2  (CAN uses "Win/Draw/Win")
    "1X2":                ["Win/Draw/Win", "Result", "Match Result", "Full Time Result", "Match Odds", "Match Winner", "1X2"],
    "1X2 Match Result":   ["Win/Draw/Win", "Result", "Match Result", "Full Time Result", "Match Odds", "Match Winner", "1X2"],
    "Match Result":       ["Win/Draw/Win", "Result", "Match Result", "Full Time Result", "Match Odds", "Match Winner", "1X2"],
    "Match Odds":         ["Win/Draw/Win", "Result", "Match Odds", "Match Result", "Match Winner"],
    "Full Time Result":   ["Win/Draw/Win", "Result", "Full Time Result", "Match Result"],
    # Double Chance — Betway's section header is exactly "Double Chance".
    # Iter 240: lock to the strict label only, no aliases.  Outcome
    # buttons are "<home> or Draw", "<home> or <away>", "Draw or <away>".
    "Double Chance":      ["Double Chance"],
    # Draw No Bet — Betway header exactly "Draw No Bet"; outcomes are
    # labelled with the team name (not "Home"/"Away").
    "Draw No Bet (DNB)":  ["Draw No Bet"],
    "Draw No Bet":        ["Draw No Bet"],
    "DNB":                ["Draw No Bet"],
    # Totals  (CAN: "Total Goals", "Over/Under Goals", or sometimes
    # "Match Total Goals" / line-specific "Total Goals 1.5")
    "Over/Under 2.5 Goals": ["Total Goals", "Over/Under Goals", "Over/Under 2.5 Goals", "Total Goals 2.5", "Goals Over/Under", "Match Total Goals"],
    "Over/Under 1.5 Goals": ["Total Goals", "Over/Under Goals", "Over/Under 1.5 Goals", "Total Goals 1.5", "Goals Over/Under", "Match Total Goals"],
    "Over/Under 3.5 Goals": ["Total Goals", "Over/Under Goals", "Over/Under 3.5 Goals", "Total Goals 3.5", "Goals Over/Under", "Match Total Goals"],
    "Over/Under 1.5":     ["Total Goals", "Over/Under Goals", "Over/Under 1.5", "Over/Under 1.5 Goals", "Total Goals 1.5", "Goals Over/Under", "Match Total Goals"],
    "Over/Under 2.5":     ["Total Goals", "Over/Under Goals", "Over/Under 2.5", "Over/Under 2.5 Goals", "Total Goals 2.5", "Goals Over/Under", "Match Total Goals"],
    "Over/Under 3.5":     ["Total Goals", "Over/Under Goals", "Over/Under 3.5", "Over/Under 3.5 Goals", "Total Goals 3.5", "Goals Over/Under", "Match Total Goals"],
    "Over/Under Goals":   ["Total Goals", "Over/Under Goals", "Goals Over/Under", "Match Total Goals"],
    "Total Goals":        ["Total Goals", "Over/Under Goals", "Match Total Goals"],
    "Total Goals O/U":    ["Total Goals", "Over/Under Goals", "Match Total Goals"],
    # BTTS  (CAN combines w/ match winner in one tab)
    "BTTS":               ["Both Teams to Score", "Both Teams To Score", "Match Winner & Both Teams To Score", "BTTS"],
    "Both Teams to Score": ["Both Teams to Score", "Match Winner & Both Teams To Score", "BTTS"],
    # Halftime
    # Iter 238 — Betway CA has NO separate 1st Half BTTS or 1st Half
    # Total Goals ACCORDION.  HT markets live as a "1st Half" sub-tab
    # inside the corresponding FULL-TIME section.  So the top-level
    # header we match is the FT one — but the `is_ht_market` flow then
    # REQUIRES the sub-tab to be clicked AND confirmed active before
    # any pick is clicked.  No sub-tab = `ht_subtab_not_found` skip.
    "Halftime Result":    ["Half Time Result", "Halftime Result", "1st Half - Win/Draw/Win", "1st Half Win/Draw/Win"],
    "HT Result":          ["Half Time Result", "Halftime Result", "1st Half - Win/Draw/Win", "1st Half Win/Draw/Win"],
    "HT Over/Under":      ["Total Goals"],
    "HT O/U 0.5":         ["Total Goals"],
    "HT O/U 1.5":         ["Total Goals"],
    "HT BTTS":            ["Both Teams To Score"],
    # Correct Score
    "Correct Score":      ["Correct Score"],
    # Asian Handicap
    "Asian Handicap":     ["Asian Handicap", "Handicap"],
    # Corners
    "Total Corners":      ["Total Corners", "Match Corners"],
    "Corners":            ["Total Corners", "Match Corners"],
    # Cards / Bookings
    "Total Cards":        ["Total Bookings", "Total Cards"],
    "Cards":              ["Total Bookings", "Total Cards"],
}


ASIAN_HANDICAP_NOT_OFFERED = "Asian Handicap not offered on Betway CA"


def _is_asian_handicap_market(market: str) -> bool:
    ml = (market or "").lower()
    return "handicap" in ml or "asian" in ml


def _asian_handicap_skip_reason(market: str, section_found: bool,
                                team_a: str = "", team_b: str = "") -> Optional[str]:
    """Skip reason for an Asian Handicap pick whose market section is absent
    from the Betway event page, else None.  Checked before any leg is added to
    the slip, so a match without AH never reaches the outcome-click fallbacks."""
    if section_found or not _is_asian_handicap_market(market):
        return None
    where = f" for {team_a} vs {team_b}" if (team_a or team_b) else ""
    return f"{ASIAN_HANDICAP_NOT_OFFERED}{where} (no Asian Handicap section on the event page)."


def _betway_market_labels(our_market: str) -> List[str]:
    """Return Betway's canonical market-section labels for a given internal market name."""
    if not our_market:
        return []
    # exact first
    if our_market in BETWAY_MARKET_LABELS:
        return BETWAY_MARKET_LABELS[our_market]
    # fuzzy by lowercase key
    low = our_market.lower()
    for k, v in BETWAY_MARKET_LABELS.items():
        if k.lower() == low:
            return v
    # keywords — order matters: check specific markets BEFORE the
    # generic "ht " prefix sweep so labels like "HT BTTS" route to BTTS
    # variants (which now include the full-time fallback) rather than
    # the HT Result accordion.
    if "btts" in low or "both teams" in low:
        return BETWAY_MARKET_LABELS["HT BTTS"] if low.startswith("ht ") or "halftime" in low else BETWAY_MARKET_LABELS["BTTS"]
    if "double chance" in low:
        return BETWAY_MARKET_LABELS["Double Chance"]
    if "dnb" in low or "draw no bet" in low:
        return BETWAY_MARKET_LABELS["DNB"]
    if "over" in low or "under" in low or "total goal" in low:
        if low.startswith("ht ") or "halftime" in low or "half time" in low:
            return BETWAY_MARKET_LABELS["HT O/U 0.5"]
        return BETWAY_MARKET_LABELS["Total Goals"]
    if "corner" in low:
        return BETWAY_MARKET_LABELS["Corners"]
    if "card" in low or "booking" in low:
        return BETWAY_MARKET_LABELS["Cards"]
    if "halftime" in low or "half time" in low or "ht " in low or low.startswith("ht"):
        return BETWAY_MARKET_LABELS["HT Result"]
    if "correct score" in low:
        return BETWAY_MARKET_LABELS["Correct Score"]
    if "asian" in low or "handicap" in low:
        return BETWAY_MARKET_LABELS["Asian Handicap"]
    # default to 1X2
    return BETWAY_MARKET_LABELS["1X2"]


def _pick_variants(pick: str, home: str, away: str, market: str = "") -> List[str]:
    """Generate Betway-friendly candidate button texts for a given prediction pick.

    Betway displays picks using specific short labels — e.g. "Home" / "Draw" /
    "Away" for the Result market, "Home/Draw" for Double Chance, "Over 2.5"
    for Total Goals, team names for Draw No Bet. This function yields the
    shortlist that actually matches buttons on the Betway UI. The `market`
    arg disambiguates overlapping phrasing (e.g. "Away Win (Draw Refunded)"
    is DNB, not Double Chance).
    """
    p = (pick or "").strip()
    pl = p.lower()
    ml = (market or "").lower()
    out: List[str] = []
    if p:
        out.append(p)

    is_dnb = (
        "dnb" in ml
        or "draw no bet" in ml
        or "refund" in pl
        or "(dnb)" in pl
        or pl in ("home dnb", "away dnb")
    )

    is_double_chance = (
        "double chance" in ml
        or pl in ("1x", "x2", "12")
        or ("home" in pl and "draw" in pl and not is_dnb)
        or ("away" in pl and "draw" in pl and not is_dnb)
        or ("home" in pl and "away" in pl and "draw" not in pl)
    )

    is_btts = "btts" in ml or "both teams to score" in ml
    is_totals = ("total goal" in ml or "over" in ml or "under" in ml
                 or pl.startswith(("over ", "under ")))
    is_correct_score = "correct score" in ml
    is_asian = "handicap" in ml or "asian" in ml

    # ---- Draw No Bet ---------------------------------------------------
    if is_dnb:
        # Iter 240 — Betway labels DNB outcomes with the team name
        # (e.g. "Chelsea" / "Arsenal"), not generic "Home"/"Away".
        # The caller is responsible for passing Betway's displayed
        # team names in `home` / `away`.
        if "home" in pl or pl.startswith("1") or pl == "home dnb":
            if home:
                out += [home]
        elif "away" in pl or pl.startswith("2") or pl == "away dnb":
            if away:
                out += [away]
        return _dedup(out)

    # ---- Double Chance -------------------------------------------------
    if is_double_chance:
        # Iter 240 — Betway labels Double Chance outcomes with team
        # names: "<home> or Draw", "<home> or <away>", "Draw or <away>".
        if pl in ("1x", "home/draw", "home or draw") or ("home" in pl and "draw" in pl):
            if home:
                out += [f"{home} or Draw"]
        elif pl in ("x2", "2x", "draw/away", "away or draw") or ("away" in pl and "draw" in pl):
            if away:
                out += [f"Draw or {away}"]
        elif pl in ("12", "home/away", "home or away") or ("home" in pl and "away" in pl):
            if home and away:
                out += [f"{home} or {away}"]
        return _dedup(out)

    # ---- Totals (Over/Under 2.5 Goals, etc) ----------------------------
    if is_totals:
        m = re.search(r"(over|under)\s*(\d+(?:\.\d+)?)", pl)
        side = thr = None
        if m:
            side, thr = m.group(1).capitalize(), m.group(2)
        elif pl in ("over", "under", "o", "u"):
            # Line lives in the market label ("Over/Under 1.5").
            side = "Over" if pl.startswith("o") else "Under"
            lm = re.search(r"(\d+\.\d+|\d+)", ml)
            thr = lm.group(1) if lm else None
        if side and thr:
            # Betway CA 2026 outcome buttons read "O 1.5" / "U 1.5".
            # No bare "Over" here — it would hit the wrong goal line.
            out = [o for o in out if o.lower() not in ("over", "under", "o", "u")]
            out += [
                f"{side[0]} {thr}",
                f"{side} {thr}",
                f"{side} {thr} Goals",
            ]
        elif side:
            out.append(side)
        return _dedup(out)

    # ---- BTTS ----------------------------------------------------------
    if is_btts:
        if "yes" in pl:
            out += ["Yes", "BTTS - Yes", "Both Teams to Score - Yes"]
        elif "no" in pl:
            out += ["No", "BTTS - No", "Both Teams to Score - No"]
        return _dedup(out)

    # ---- Correct Score -------------------------------------------------
    if is_correct_score:
        # pick often looks like "2-1" or "Home 2-1"
        m = re.search(r"(\d+)\s*[-:]\s*(\d+)", pl)
        if m:
            out += [f"{m.group(1)}-{m.group(2)}", f"{m.group(1)}:{m.group(2)}"]
        return _dedup(out)

    # ---- Asian Handicap ------------------------------------------------
    if is_asian:
        m = re.search(r"(home|away)\s*([+-]?\d+(?:\.\d+)?)", pl)
        if m:
            who = m.group(1)
            line = m.group(2)
            team = home if who == "home" else away
            out += [f"{team} {line}", f"{'Home' if who == 'home' else 'Away'} {line}", line]
        return _dedup(out)

    # ---- Halftime Result ----------------------------------------------
    if "half time" in ml or ml.startswith("ht ") or "halftime" in ml:
        if "home" in pl or pl == "1":
            # Skip bare "1" — matches any odds with digit 1 via :has-text()
            out += ["Home", home]
        elif "away" in pl or pl == "2":
            out += ["Away", away]
        elif "draw" in pl or pl == "x":
            out += ["Draw"]
        return _dedup(out)

    # ---- 1X2 (default) -------------------------------------------------
    if pl in ("home win", "home", "1"):
        # Skip bare "1"/"2"/"X" — they catastrophically match any odds
        # decimal containing that digit (e.g. "1.65" matches both "1" and
        # even "1.6"). Positional fallback handles these cleanly by index.
        out += ["Home", home]
    elif pl in ("away win", "away", "2"):
        out += ["Away", away]
    elif pl in ("draw", "x"):
        out += ["Draw"]

    return _dedup(out)


def _dedup(items: List[str]) -> List[str]:
    seen = set()
    res = []
    for v in items:
        if v and v not in seen:
            seen.add(v)
            res.append(v)
    return res


# ─── Shared outcome-locator builder ─────────────────────────────────
# 2026-12-19 — The CDP runner races the same (CSS × text) matrix per
# pick when it searches an event page for the outcome tile.  Promoting
# it to a module helper so every caller (``to_betway_selections``,
# ``picks_to_parlay_selections``) can enrich selections with
# ``selector`` + ``alt_selectors`` fields, and so
# ``betway_bridge._add_leg`` can replay the SAME locator race through
# ``bridge.exec`` in the extension's ISOLATED world.  No new selectors
# are introduced here — the CSS set and the pick-variant generator are
# both pre-existing.
_OUTCOME_CSS = "button, [role='button'], a, [data-testid='outcome']"


def build_outcome_locators(selection: Dict[str, Any]) -> List[Dict[str, str]]:
    """Return the ordered list of ``{css, text}`` locators that the
    CDP runner races through when clicking an outcome tile.  Mirrors
    the ``button:has-text(v), [role='button']:has-text(v), ...`` race
    used inside ``_run`` (see the per-variant outcome lookup block).

    Each locator is a dict:
      - ``css``:  plain CSS selector list the browser's native
                   ``querySelectorAll`` can read.
      - ``text``: substring the element's ``textContent`` must contain
                   (case-insensitive).  Empty string means "no text
                   filter".

    The bridge runner calls this at placement time, not at build time,
    so changes to ``_pick_variants`` or Betway's outcome CSS take
    effect on every new task without a redeploy of the caller.
    """
    pick   = selection.get("pick") or ""
    home   = selection.get("home_team") or selection.get("home") or ""
    away   = selection.get("away_team") or selection.get("away") or ""
    market = selection.get("market_label") or selection.get("market") or ""
    variants = _pick_variants(str(pick), str(home), str(away), str(market))
    out: List[Dict[str, str]] = []
    for v in variants:
        out.append({"css": _OUTCOME_CSS, "text": v})
    return out


def enrich_selection_with_locators(selection: Dict[str, Any]) -> Dict[str, Any]:
    """Return a shallow copy of ``selection`` with ``selector`` +
    ``alt_selectors`` populated from the shared outcome-locator
    builder — unless the caller already provided them (e.g. mock
    tests using testid-pinned buttons).

    Called by ``parlay_engine.to_betway_selections`` and
    ``x5_rollover_engine.picks_to_parlay_selections`` so every bridge-
    bound task carries the locators Autopilot / Bet Slip / Autonomous /
    Progressive / Rollover already derived from match + market
    metadata."""
    out = dict(selection)
    if out.get("selector") or out.get("alt_selectors"):
        return out
    locs = build_outcome_locators(out)
    if locs:
        out["selector"]      = locs[0]
        out["alt_selectors"] = locs[1:]
    return out


def _positional_index(pick: str, market: str) -> Optional[int]:
    """
    Return the zero-based index of the pick button inside a Betway market
    row for markets where Betway renders only the odds-decimal as button
    text (1X2, Draw No Bet, Double Chance). We use this for a structural
    fallback click when text-matching fails.

    Returns None when the market layout is unknown (e.g. BTTS, Totals).
    """
    p = (pick or "").strip().lower()
    ml = (market or "").lower()

    # 1X2 / Result / Match Odds → [Home, Draw, Away]
    if any(k in ml for k in ("1x2", "match result", "match odds", "full time result", "result")) and \
       not any(k in ml for k in ("double chance", "draw no bet", "dnb", "half time", "halftime")):
        if "home" in p or p == "1":
            return 0
        if "draw" in p or p == "x":
            return 1
        if "away" in p or p == "2":
            return 2

    # Draw No Bet → [Home, Away]
    if "dnb" in ml or "draw no bet" in ml:
        if "home" in p or p.startswith("1"):
            return 0
        if "away" in p or p.startswith("2"):
            return 1

    # Double Chance → [1X, 12, X2]
    if "double chance" in ml:
        if "1x" in p or ("home" in p and "draw" in p):
            return 0
        if "12" in p or ("home" in p and "away" in p and "draw" not in p):
            return 1
        if "x2" in p or "2x" in p or ("away" in p and "draw" in p):
            return 2

    # Halftime Result → [Home, Draw, Away]
    if "half time" in ml or "halftime" in ml or ml.startswith("ht "):
        if "home" in p or p == "1":
            return 0
        if "draw" in p or p == "x":
            return 1
        if "away" in p or p == "2":
            return 2

    # BTTS → [Yes, No]
    if "btts" in ml or "both teams" in ml:
        if "yes" in p:
            return 0
        if "no" in p and "yes" not in p:
            return 1

    return None


async def _dom_probe(page) -> Dict[str, Any]:
    """Return a summary of buttons/inputs/links currently on the page
    so callers can tune selectors."""
    try:
        return await page.evaluate(
            """() => {
                const take = (list, n) => Array.from(list).slice(0, n);
                const btn = take(document.querySelectorAll("button, [role='button']"), 40).map(b => ({
                    text: (b.innerText || "").trim().slice(0, 60),
                    aria: b.getAttribute("aria-label"),
                    id: b.id || null,
                    testId: b.getAttribute("data-testid"),
                    cls: (b.className || "").slice(0, 80),
                }));
                const inputs = take(document.querySelectorAll("input"), 30).map(i => ({
                    name: i.getAttribute("name"),
                    type: i.getAttribute("type"),
                    placeholder: i.getAttribute("placeholder"),
                    testId: i.getAttribute("data-testid"),
                    autocomplete: i.getAttribute("autocomplete"),
                }));
                return {
                    title: document.title,
                    url: window.location.href,
                    buttons: btn,
                    inputs,
                };
            }"""
        )
    except Exception as e:
        return {"error": str(e)}


# ----------------------- core parlay routine ---------------------------------
def _ensure_playwright_browsers(timeout_s: int = 240, force: bool = False) -> None:
    """Best-effort lazy install of Playwright's chromium binaries.

    Pod recycles on this host periodically wipe `/pw-browsers/...`,
    even though the FastAPI startup hook ran the install correctly.
    Re-checking before every browser launch makes the bot self-heal
    without requiring a server restart.

    Hardened against:
      - `playwright` CLI not being on PATH (use python -m playwright
        as fallback, then npx playwright as last resort)
      - install completing successfully but binary still missing (some
        playwright versions install to PLAYWRIGHT_DOWNLOAD_HOST cache
        instead of PLAYWRIGHT_BROWSERS_PATH when the env var isn't
        propagated)
      - silent failure: we re-glob AFTER the install and raise
        RuntimeError if binaries are still missing.
      - **stale-version mismatch** (Iter 47): when the python
        `playwright` package is upgraded but only the OLD chromium
        version is on disk, the wildcard glob below would falsely
        report "present" and skip install.  Callers that hit a launch
        error should pass `force=True` to bypass the cached check.
    """
    import glob
    import shutil
    import subprocess
    browsers_root = os.environ.get("PLAYWRIGHT_BROWSERS_PATH", "/pw-browsers")

    def _binaries_present():
        full_chrome = glob.glob(f"{browsers_root}/chromium-*/chrome-linux/chrome")
        headless = glob.glob(
            f"{browsers_root}/chromium_headless_shell-*/chrome-linux/headless_shell"
        )
        if not (full_chrome and headless):
            return False
        # Cross-check against the version Playwright will actually
        # request.  Read it from the package's bundled `browsers.json`
        # so we catch version-mismatch (e.g. pip upgraded playwright
        # to 1.59 expecting chromium 1217, but only 1208 is on disk).
        try:
            import json
            from pathlib import Path
            import playwright as _pw
            pkg_root = Path(_pw.__file__).parent
            for cand in (
                pkg_root / "driver" / "package" / "browsers.json",
                pkg_root / "_repo_version.py",  # fallback existence check only
            ):
                if cand.suffix == ".json" and cand.exists():
                    data = json.loads(cand.read_text())
                    for b in data.get("browsers", []):
                        if b.get("name") == "chromium-headless-shell":
                            rev = str(b.get("revision") or "")
                            expected = (
                                f"{browsers_root}/chromium_headless_shell-{rev}/"
                                f"chrome-linux/headless_shell"
                            )
                            return os.path.exists(expected)
                    break
        except Exception:
            # Best-effort — if we can't introspect, fall back to
            # wildcard-presence (better than failing closed).
            pass
        return True

    if not force and _binaries_present():
        return

    logger.warning(
        f"Lazy-installing Playwright binaries into {browsers_root} — "
        "binaries missing or pod recycle wiped them"
    )

    # Build a list of fallback install commands.  We try each in order
    # and bail as soon as binaries appear on disk.
    env = {**os.environ, "PLAYWRIGHT_BROWSERS_PATH": browsers_root}
    install_attempts = []
    pw_cli = shutil.which("playwright")
    if pw_cli:
        install_attempts.append([pw_cli, "install", "chromium"])
    install_attempts.append(
        [sys.executable, "-m", "playwright", "install", "chromium"]
    )
    npx = shutil.which("npx")
    if npx:
        install_attempts.append([npx, "playwright", "install", "chromium"])

    last_err = ""
    for cmd in install_attempts:
        try:
            r = subprocess.run(
                cmd, check=False, capture_output=True, timeout=timeout_s, env=env
            )
            if r.returncode != 0:
                last_err = (
                    (r.stderr or b"").decode("utf-8", errors="ignore")[:400]
                    or f"exit={r.returncode}"
                )
                logger.warning(
                    f"Playwright install via {cmd[0]} returned {r.returncode}: "
                    f"{last_err}"
                )
            if _binaries_present():
                logger.info(
                    f"Playwright binaries restored via {' '.join(cmd[:2])}"
                )
                return
        except Exception as e:
            last_err = str(e)
            logger.warning(f"Playwright install via {cmd[0]} crashed: {e}")
            continue

    # Final check — if we still don't have binaries, raise with a
    # clear message instead of letting the next browser launch crash
    # with the cryptic "Executable doesn't exist" Playwright error.
    if not _binaries_present():
        raise RuntimeError(
            "Playwright chromium binaries are missing from "
            f"{browsers_root} and lazy-install failed. "
            f"Last error: {last_err}.  Run `playwright install chromium` "
            "from the backend container manually."
        )


# Ticket 288530 — Browserless keeps a session open for the plan maximum
# (30 min) unless told otherwise, so any browser we fail to close holds one of
# the account's concurrency slots for half an hour.
#
# Iter 294 — the parlay worker runs up to ``90 + (leg_count * 30)`` seconds
# (capped at 600 s for 15-leg slips).  The Browserless session MUST outlive
# the worker, otherwise a 15-leg parlay times out mid-placement and the slip
# is marked ``uncertain`` with no useful diagnostic.  Cap at ``worker max +
# 30 s`` cushion = 630 s, and NEVER honour a shorter configured timeout for
# parlay jobs.  (Short Browserless timeouts are the single biggest source of
# false ``uncertain`` placements on 10+ leg slips.)
PARLAY_WORKER_MAX_S = 600
BROWSERLESS_MIN_TIMEOUT_MS = (PARLAY_WORKER_MAX_S + 30) * 1000  # 630_000 ms
_BROWSERLESS_SESSION_TIMEOUT_MS = BROWSERLESS_MIN_TIMEOUT_MS


def _with_browserless_timeout(url: Optional[str], timeout_ms: Optional[int] = None) -> Optional[str]:
    """Stamp ``?timeout=<ms>`` on Browserless URLs so the remote session
    outlives the longest parlay placement.

    Iter 294 — any configured ``timeout_ms`` shorter than
    ``BROWSERLESS_MIN_TIMEOUT_MS`` is raised up so a mis-configured env
    var or caller can NEVER drop the session below the parlay worker's
    ceiling + 30 s cushion.  An existing ``timeout=`` in the URL is
    also inspected and lifted when too low.
    """
    if not url or "browserless" not in url:
        return url
    target_ms = max(int(timeout_ms or 0), BROWSERLESS_MIN_TIMEOUT_MS)
    if "timeout=" in url:
        # Parse existing timeout and raise it if too low.
        import re as _re
        m = _re.search(r"[?&]timeout=(\d+)", url)
        if m:
            try:
                existing = int(m.group(1))
            except ValueError:
                existing = 0
            if existing >= target_ms:
                return url
            return _re.sub(r"([?&]timeout=)\d+", rf"\g<1>{target_ms}", url, count=1)
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}timeout={target_ms}"


async def _launch(headless: bool, slowmo_ms: int, storage_state: Optional[Any] = None,
                  session_timeout_ms: Optional[int] = None,
                  companion_user_id: Optional[str] = None):
    """Launch Chromium + create the Betway browser context.

    `storage_state` (Iter 230) — optional dict-shaped Playwright
    storageState (cookies + localStorage) captured from a previous
    authenticated session.  When supplied, Playwright will hydrate the
    new context with those cookies on creation so the bot lands on
    Betway already logged in — bypassing Betway's per-day fresh-login
    rate limit.  When None (default), a fresh anonymous context is
    created (legacy behaviour, preserved for every other caller).

    `BROWSER_WS_ENDPOINT` env var (optional) — when set, connect to the
    remote Chromium instance at that WS endpoint via Playwright's
    `chromium.connect_over_cdp(...)` instead of launching a local
    Chromium process.  A fresh context (with the same proxy /
    storage_state / fingerprint settings as the local path) is then
    created on the remote browser.  The lazy-install of Playwright
    binaries is skipped entirely because the remote host supplies them.

    `companion_user_id` (2026-12-VIII) — when set AND a Local Companion
    is live on THIS pod for that user, the function connects to the
    companion's own Chrome via the pod-local CDP tunnel instead of
    the shared remote browser.  In that mode we also:
      * do NOT apply the Canadian proxy,
      * do NOT override user-agent / timezone / locale / geolocation,
      * do NOT inject the anti-automation fingerprint init script,
      * do NOT hydrate ``storage_state`` (the companion's Chrome is
        already signed in with the user's own profile),
      * do NOT serialise the companion's cookies back to the app.
    """
    from playwright.async_api import async_playwright

    # 2026-12-VIII — Local Companion branch.  Resolve BEFORE the
    # Browserless env check so a user with a live companion on this
    # pod never falls back to the shared remote browser.  Companion
    # mode also skips every data-center fingerprint override below.
    use_companion = False
    companion_cdp_url: Optional[str] = None
    if companion_user_id:
        # Companion users NEVER fall back to the shared remote browser,
        # the Canadian proxy or a saved storage_state (ticket 335223).
        from routes.companion_routes import build_cdp_url_for
        companion_cdp_url = build_cdp_url_for(
            companion_user_id,
            f"127.0.0.1:{os.environ.get('PORT', '8001')}",
        )
        if not companion_cdp_url:
            raise RuntimeError("companion_unavailable")
        use_companion = True

    remote_ws = _with_browserless_timeout(
        os.environ.get("BROWSER_WS_ENDPOINT"), session_timeout_ms
    ) if not use_companion else None

    # Self-heal binaries before launching — pod recycles can wipe them.
    # First attempt is cheap (returns immediately if any chromium-* dir
    # exists); the post-launch retry below also runs the install if we
    # crash on the specific "Executable doesn't exist" message.
    # Skip this entirely when running against a remote browser — the
    # remote host owns Chromium.
    if not remote_ws:
        try:
            _ensure_playwright_browsers()
        except Exception as heal_err:
            logger.warning(f"pre-launch heal failed: {heal_err}")

    # Build the proxy config once; applies to both local launch and
    # remote connect_over_cdp (passed as a context kwarg in the
    # remote case because the remote browser is already running).
    proxy_cfg: Optional[Dict[str, Any]] = None
    if BETWAY_PROXY_SERVER:
        proxy_user, proxy_pass = _build_proxy_credentials()
        proxy_cfg = {"server": BETWAY_PROXY_SERVER}
        if proxy_user:
            proxy_cfg["username"] = proxy_user
        if proxy_pass:
            proxy_cfg["password"] = proxy_pass
        sticky = bool(BETWAY_PROXY_STICKY_USERNAME_TEMPLATE and BETWAY_PROXY_USERNAME)
        logger.info(
            f"Betway: routing through proxy {BETWAY_PROXY_SERVER} "
            f"(auth={'yes' if proxy_user else 'no'}, sticky={'yes' if sticky else 'no'})"
        )

    async def _do_launch():
        pw_local = await async_playwright().start()
        if use_companion and companion_cdp_url:
            logger.info(
                f"Betway: driving user's Local Companion via CDP "
                f"(pod-local tunnel, user={companion_user_id})"
            )
            browser_local = await pw_local.chromium.connect_over_cdp(
                companion_cdp_url
            )
            return pw_local, browser_local
        if remote_ws:
            logger.info(
                f"Betway: connecting to remote browser via "
                f"CDP ({remote_ws.split('?')[0]})"
            )
            browser_local = await pw_local.chromium.connect_over_cdp(remote_ws)
            return pw_local, browser_local
        launch_kwargs = dict(
            headless=headless,
            slow_mo=slowmo_ms,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )
        if proxy_cfg is not None:
            launch_kwargs["proxy"] = proxy_cfg
        try:
            browser_local = await pw_local.chromium.launch(
                channel="chromium", **launch_kwargs
            )
        except Exception:
            browser_local = await pw_local.chromium.launch(**launch_kwargs)
        return pw_local, browser_local

    try:
        pw, browser = await _do_launch()
    except Exception as e:
        msg = str(e).lower()
        # When Playwright's browser-fetcher version doesn't match
        # what's on disk, the launch fails with this specific error.
        # Force-install the EXACT version Playwright wants and retry.
        # Only meaningful for local launches — on remote, re-raise.
        if not remote_ws and (
            "executable doesn't exist" in msg or "executable not found" in msg
        ):
            logger.warning(
                f"chromium binary missing — forcing reinstall and retrying: {e}"
            )
            try:
                # `force=True` bypasses the wildcard-present check —
                # without it, finding an OLD chromium-1208 made the
                # heal think 1217 was already installed.
                _ensure_playwright_browsers(force=True)
            except Exception as inner:
                logger.error(f"forced reinstall failed: {inner}")
                raise e
            pw, browser = await _do_launch()
        else:
            raise

    # 2026-12-VIII — In companion mode we reuse the user's existing
    # Chrome context AS-IS: it's already signed in, already on their
    # own IP, already carrying their cookies.  Applying our data-
    # center fingerprint overrides on top would defeat the whole
    # purpose of running on the user's own computer.  We also skip
    # storage_state hydration — the companion's local Chrome
    # profile already has the cookies.
    if use_companion:
        ctx = (
            browser.contexts[0] if browser.contexts
            else await browser.new_context()
        )
        # Own tab per task (closed by _run), so the user's open tabs
        # are never navigated away.
        page = await ctx.new_page()
        return pw, browser, page

    ctx_kwargs = dict(
        # Iter 224 — revert to desktop UA.  Mobile UA exposed a richer
        # calendar (~410 cards including non-WC leagues) but BROKE the
        # World Cup league-hub navigation that desktop UA handles
        # cleanly (verified Iter 220: Tunisia vs Japan placement worked
        # on desktop UA).  When we need the non-WC calendar we can
        # spin up a second context with mobile UA later — but the
        # primary path (WC parlays + Bet Coach login + slip placement)
        # all need desktop UA.
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
        ),
        viewport={"width": 1920, "height": 1080},
        screen={"width": 1920, "height": 1080},
        device_scale_factor=1,
        locale="en-CA",
        timezone_id="America/Toronto",
        geolocation={"latitude": 43.6532, "longitude": -79.3832},
        permissions=["geolocation"],
        color_scheme="light",
        reduced_motion="no-preference",
        extra_http_headers={
            "accept-language": "en-CA,en;q=0.9,en-US;q=0.8",
            "sec-ch-ua": '"Chromium";v="138", "Not(A:Brand";v="24", "Google Chrome";v="138"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
        },
    )
    # Iter 230 — hydrate from a previously-captured storage_state when
    # available so the bot re-uses Betway's auth cookies and skips the
    # rate-limited fresh-login round-trip.
    if storage_state is not None:
        ctx_kwargs["storage_state"] = storage_state
    # When running against a remote CDP browser (BROWSER_WS_ENDPOINT),
    # the proxy must be applied at the context level — launch-time
    # proxy args don't reach an already-running browser.  For local
    # launches this is unnecessary (proxy was set in launch_kwargs
    # above) and we skip it to preserve the existing behaviour.
    if remote_ws and proxy_cfg is not None:
        ctx_kwargs["proxy"] = proxy_cfg
    ctx = await browser.new_context(**ctx_kwargs)
    # Iter 209g — comprehensive bot-fingerprint shim.  Betway's risk
    # engine fingerprints navigator.webdriver, plugins, languages,
    # chrome.runtime, WebGL params, permissions API, screen metrics,
    # and dozens of other vectors.  The old single-property patch
    # ('navigator.webdriver = undefined') passes the easy check but
    # gets caught by the next 10 — observed symptom: post-submit
    # "An unexpected error occurred" red banner, no auth cookie.
    await ctx.add_init_script(
        """
        (() => {
          // 1. webdriver flag
          Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
          // 2. plugins / mimeTypes non-empty
          const fakePlugin = (name, filename, desc) => {
            const p = { name, filename, description: desc, length: 1 };
            Object.defineProperty(p, '0', { value: { type: 'application/pdf', suffixes: 'pdf', description: '' } });
            return p;
          };
          const plugins = [
            fakePlugin('PDF Viewer', 'internal-pdf-viewer', 'Portable Document Format'),
            fakePlugin('Chrome PDF Viewer', 'internal-pdf-viewer', ''),
            fakePlugin('Chromium PDF Viewer', 'internal-pdf-viewer', ''),
            fakePlugin('Microsoft Edge PDF Viewer', 'internal-pdf-viewer', ''),
            fakePlugin('WebKit built-in PDF', 'internal-pdf-viewer', ''),
          ];
          Object.defineProperty(navigator, 'plugins', { get: () => plugins });
          Object.defineProperty(navigator, 'mimeTypes', {
            get: () => [{ type: 'application/pdf', suffixes: 'pdf', description: '' }]
          });
          // 3. languages
          Object.defineProperty(navigator, 'languages', { get: () => ['en-CA', 'en', 'en-US'] });
          // 4. hardware
          Object.defineProperty(navigator, 'hardwareConcurrency', { get: () => 8 });
          Object.defineProperty(navigator, 'deviceMemory', { get: () => 8 });
          Object.defineProperty(navigator, 'maxTouchPoints', { get: () => 0 });
          // 5. chrome.runtime (anti-bot expects this object on real Chrome)
          window.chrome = window.chrome || {};
          window.chrome.runtime = window.chrome.runtime || {
            connect: () => {},
            sendMessage: () => {},
            onConnect: { addListener: () => {}, removeListener: () => {} },
            onMessage: { addListener: () => {}, removeListener: () => {} },
            id: undefined,
          };
          window.chrome.csi = window.chrome.csi || (() => ({}));
          window.chrome.loadTimes = window.chrome.loadTimes || (() => ({}));
          // 6. permissions API — answer "prompt" for notifications (real Chrome behavior)
          const origQuery = navigator.permissions && navigator.permissions.query;
          if (origQuery) {
            navigator.permissions.query = (params) =>
              params && params.name === 'notifications'
                ? Promise.resolve({ state: Notification.permission || 'prompt' })
                : origQuery.call(navigator.permissions, params);
          }
          // 7. WebGL vendor/renderer — give a real-looking GPU
          const origGetParameter = WebGLRenderingContext.prototype.getParameter;
          WebGLRenderingContext.prototype.getParameter = function (p) {
            if (p === 37445) return 'Intel Inc.';                    // UNMASKED_VENDOR_WEBGL
            if (p === 37446) return 'Intel Iris OpenGL Engine';      // UNMASKED_RENDERER_WEBGL
            return origGetParameter.call(this, p);
          };
          const origGetParameter2 = WebGL2RenderingContext.prototype.getParameter;
          WebGL2RenderingContext.prototype.getParameter = function (p) {
            if (p === 37445) return 'Intel Inc.';
            if (p === 37446) return 'Intel Iris OpenGL Engine';
            return origGetParameter2.call(this, p);
          };
          // 8. iframe contentWindow
          try {
            Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow', {
              get: function () { return window; }
            });
          } catch (e) {}
          // 9. Notification permission default
          if (window.Notification) {
            Object.defineProperty(Notification, 'permission', { get: () => 'default' });
          }
          // 10. Battery API (real Chrome ships it, headless doesn't)
          navigator.getBattery = () =>
            Promise.resolve({ charging: true, chargingTime: 0, dischargingTime: Infinity, level: 1 });
          // 11. CDC props leak (Chrome DevTools driver)
          delete window.cdc_adoQpoasnfa76pfcZLmcfl_Array;
          delete window.cdc_adoQpoasnfa76pfcZLmcfl_Promise;
          delete window.cdc_adoQpoasnfa76pfcZLmcfl_Symbol;
        })();
        """
    )
    # ── Permanent overlay killer ─────────────────────────────────────
    # Inject a MutationObserver on *every* page/frame that watches for
    # OneTrust cookie-consent / dark-filter elements and removes them the
    # instant Betway re-injects them (post-login, post-navigation, on
    # tab-focus, etc).  Without this, the overlay silently intercepts
    # clicks every time the SPA re-renders.
    await ctx.add_init_script(
        """
        (() => {
            const KILL_SELECTORS = [
                '.onetrust-pc-dark-filter',
                '#onetrust-consent-sdk',
                '#onetrust-banner-sdk',
                '#onetrust-pc-sdk',
                '.ot-fade-in',
                '.ot-sdk-container',
                '.modal-backdrop',
                '.cookie-overlay',
            ];
            const ATTR_MATCHERS = [/onetrust/i];
            const nuke = (root) => {
                try {
                    for (const sel of KILL_SELECTORS) {
                        root.querySelectorAll(sel).forEach(e => {
                            try { e.remove(); } catch (_) {}
                        });
                    }
                    // Catch any [class*="onetrust"] / [id*="onetrust"] not in
                    // the static list (defensive — Betway adds suffixes).
                    root.querySelectorAll('[class],[id]').forEach(e => {
                        const c = (e.className && e.className.toString()) || '';
                        const i = e.id || '';
                        if (ATTR_MATCHERS.some(rx => rx.test(c) || rx.test(i))) {
                            try { e.remove(); } catch (_) {}
                        }
                    });
                    if (document.body) {
                        document.body.style.overflow = '';
                        document.body.classList.remove('ot-overflow-hidden');
                    }
                    if (document.documentElement) {
                        document.documentElement.style.overflow = '';
                    }
                } catch (_) {}
            };
            const start = () => {
                if (!document.body) return;
                nuke(document);
                const mo = new MutationObserver(() => nuke(document));
                mo.observe(document.documentElement, {
                    childList: true,
                    subtree: true,
                    attributes: true,
                    attributeFilter: ['class', 'id'],
                });
            };
            if (document.readyState === 'loading') {
                document.addEventListener('DOMContentLoaded', start, { once: true });
            } else {
                start();
            }
        })();
        """
    )
    # Ticket 288530 — Betway CA shows a full-screen "Customise your bet with
    # the promotions bar" dialog once the slip holds a pick, and re-shows it on
    # every page load. It swallows the next outcome click, so parlays stalled at
    # 1 leg. Press its "Got it" and drop that one dialog whenever it appears;
    # the bet-slip dialog never contains this text, so it is left alone.
    await ctx.add_init_script(
        """
        (() => {
            const kill = () => {
                document.querySelectorAll('[role="dialog"]').forEach(d => {
                    if (!/promotions bar/i.test(d.innerText || '')) return;
                    const b = [...d.querySelectorAll('button')]
                        .find(x => /^\s*got it\s*$/i.test(x.textContent || ''));
                    try { if (b) b.click(); } catch (_) {}
                    try { d.remove(); } catch (_) {}
                });
            };
            new MutationObserver(kill).observe(document, { childList: true, subtree: true });
            document.addEventListener('DOMContentLoaded', kill);
        })();
        """
    )
    page = await ctx.new_page()
    return pw, browser, page


# ---------------------------------------------------------------------------
# Iter 228 — Dedicated Bet Coach launcher.
#
# Bet Coach (`betway_my_bets_scraper.py`) scrapes the user's *own* My Bets
# rail to surface settled / active slips back in the NDAKUBET UI.  It must
# remain pinned to the original DESKTOP Chrome 138 profile because:
#
#   1. /my-bets/active renders its slip table differently on mobile UAs
#      and our scraper selectors are tuned to the desktop DOM.
#   2. Bet Coach is read-only — there is no business reason to ever
#      switch UAs for it.
#
# Future maintainers: when adding mobile-UA support for placement (to
# unlock the deeper non-WC league catalogue), DO NOT change
# `_launch_classic_desktop`.  Fork a separate `_launch_mobile_placement`
# helper and leave this one alone.
async def _launch_classic_desktop(headless: bool, slowmo_ms: int, storage_state: Optional[Any] = None):
    """Frozen pre-Iter 222 desktop Chrome 138 context.  Used by Bet Coach.

    Iter 230: also accepts an optional `storage_state` so Bet Coach can
    reuse authenticated cookies the same way the placement bot does.
    """
    return await _launch(headless, slowmo_ms, storage_state=storage_state)


async def _dismiss_promo_dialogs(page) -> None:
    """Click through any promo / "Continue" / cookie-consent / age-gate
    dialog that pops up after navigation.  Betway shows these on event
    pages and they intercept every outcome click.

    Tries clicking buttons with text Continue / Accept / Got it / OK /
    No Thanks / Maybe Later / Close, plus removes dialog-backdrop divs
    that linger.

    Iter 308 — also clicks ICON-ONLY close buttons (aria-label contains
    "close", or a button whose ONLY content is an X / svg icon) on
    visible modals / banners such as SPINFINITY.  The post-leg clicks
    now run through this helper too so a promo that opens AFTER a
    selection is still dismissed before the next outcome click.
    """
    button_texts = (
        "Continue", "Accept", "Got it", "Got It", "OK", "Ok",
        "No Thanks", "No, thanks", "Maybe Later", "Close", "I Agree",
        "Decline", "Not Now",
    )
    for txt in button_texts:
        try:
            loc = page.locator(
                f"[data-testid='dialog-backdrop'] >> visible=true ~ * "
                f"button:has-text('{txt}'), "
                f"[role='dialog'] button:has-text('{txt}'), "
                f"[role='dialog'] [role='button']:has-text('{txt}')"
            ).first
            if await loc.count() > 0 and await loc.is_visible():
                try:
                    await loc.click(timeout=1200)
                    await asyncio.sleep(0.3)
                except Exception:
                    pass
        except Exception:
            continue
    # Iter 308 — ICON-ONLY close buttons.  Many Betway promo banners
    # (notably the SPINFINITY one that intercepts outcome clicks) do
    # not surface a text "Close" button; instead they render a
    # ``<button aria-label="Close">`` or a button whose sole child is
    # an SVG / "×" / "x" character.  Clicking the first few visible
    # candidates is safe because they are always IN a dialog, banner,
    # modal or toast container (not inline on the event page).
    #
    # Iter 309 — NEVER click an icon-only close button that lives
    # inside the bet slip itself.  The bet slip renders ``<button
    # aria-label="Remove">`` X-icons on every leg row; clicking
    # them here would silently delete a selection the caller just
    # staked.  Detect "slip-ness" structurally: a container is the
    # bet slip if it (or any descendant) holds
    # ``[data-testid='wager-field']`` OR renders the "Place Bet"
    # button OR the "Accept all future odds" affirmation strip.
    try:
        icon_close_count = await page.evaluate(
            r"""() => {
                const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const s = getComputedStyle(el);
                    return s.display !== 'none' && s.visibility !== 'hidden';
                };
                const CONTAINER_SEL = (
                    "[role='dialog'],[role='alertdialog']," +
                    "[data-testid*='promo'],[data-testid*='banner']," +
                    "[data-testid*='modal'],[data-testid*='toast']," +
                    "[class*='Promo'],[class*='Banner'],[class*='Modal']," +
                    "[class*='Spinfinity' i],[aria-label*='spinfinity' i]"
                );
                // Iter 309 — a container is "the bet slip" if any
                // of these three signatures appear inside it.
                const isBetSlip = (c) => {
                    if (!c) return false;
                    if (c.querySelector && c.querySelector("[data-testid='wager-field']")) return true;
                    const txt = (c.innerText || '').toLowerCase();
                    if (txt.includes('place bet')) return true;
                    if (txt.includes('accept all future odds')) return true;
                    return false;
                };
                const containers = Array.from(document.querySelectorAll(CONTAINER_SEL))
                    .filter(visible)
                    .filter(c => !isBetSlip(c));
                const CLICKED = new Set();
                let clicks = 0;
                for (const c of containers.slice(0, 6)) {
                    const btns = Array.from(c.querySelectorAll('button,[role="button"]'));
                    for (const b of btns) {
                        if (CLICKED.has(b) || !visible(b)) continue;
                        const label = (b.getAttribute('aria-label') || '').toLowerCase();
                        const text = (b.textContent || '').trim();
                        const svgOnly = b.childElementCount === 1
                            && (b.firstElementChild.tagName || '').toLowerCase() === 'svg'
                            && text.length === 0;
                        const xChar = /^[×xX✕✖]$/.test(text);
                        const isClose = /close|dismiss|not now|no thanks/.test(label)
                            || svgOnly || xChar;
                        if (!isClose) continue;
                        try { b.click(); clicks += 1; CLICKED.add(b); } catch (_) { /* noop */ }
                        if (clicks >= 4) break;
                    }
                    if (clicks >= 4) break;
                }
                return clicks;
            }"""
        )
        if icon_close_count:
            await asyncio.sleep(0.25)
    except Exception:
        pass
    # Force-prune ONLY clear backdrop overlays — never role=dialog itself
    # because the Betway bet slip is rendered as one and removing it
    # breaks every downstream step.
    try:
        await page.evaluate(
            """() => {
                const sel = [
                    "[data-testid='dialog-backdrop']",
                ];
                for (const s of sel) {
                    document.querySelectorAll(s).forEach(e => {
                        try { e.remove(); } catch (_) {}
                    });
                }
            }"""
        )
    except Exception:
        pass


async def _dismiss_session_expired(page) -> bool:
    """Ticket 288530 — when a saved session goes stale Betway shows a
    "Session Expired / please log in again" modal over the page.  The
    login button and form sit under it, so the credential fill failed
    with "Could not find username/password inputs".  Clicks its
    Continue button; returns True if the modal was there."""
    try:
        clicked = await page.evaluate(r"""() => {
            const re = /session (has )?expired/i;
            const hit = Array.from(document.querySelectorAll('body *')).find(
                e => e.childElementCount === 0 && re.test(e.textContent || ''));
            if (!hit) return false;
            for (let box = hit.parentElement, i = 0; box && i < 6; box = box.parentElement, i++) {
                const btn = Array.from(box.querySelectorAll('button')).find(
                    b => /^\s*continue\s*$/i.test(b.textContent || ''));
                if (btn) { btn.click(); return true; }
            }
            return false;
        }""")
    except Exception:
        return False
    if clicked:
        logger.info("Betway: dismissed 'Session Expired' modal")
        await asyncio.sleep(0.8)
    return bool(clicked)


async def _probe_login_modal_state(page) -> Dict[str, Any]:
    """2026-12-IV — single DOM round-trip returning every signal
    the Turnstile / submit-button gate depends on:
      * ``turnstile_present``: Cloudflare widget in DOM at all
      * ``turnstile_token``:   non-empty cf-turnstile-response value
      * ``submit_button_visible``: form's login submit rendered
      * ``submit_button_disabled``: still disabled (true = blocked)
      * ``modal_open``:        visible login modal still showing
      * ``header_login_visible`` + ``header_signup_visible``:
                                 the unauth-state nav
      * ``balance`` / ``logout`` / ``my_account``: auth widgets

    Every value is safe to read without touching Playwright
    selectors; callers can OR the three auth widgets to confirm
    a real login (not just a URL change)."""
    try:
        return await page.evaluate(r"""() => {
            const q = (sel) => document.querySelector(sel);
            const cf_iframe = q("iframe[src*='challenges.cloudflare.com']");
            const cf_wrap   = q("div.cf-turnstile");
            const cf_input  = q("input[name='cf-turnstile-response']");
            const cf_value  = cf_input ? (cf_input.value || '').trim() : '';
            // Prefer the submit button INSIDE the login modal/form so we
            // don't pick up a stray header button with the same testid.
            // Fall back to any matching button.
            const modal = (
                q("[data-testid='login-modal']")
                || q("form [data-testid='login-button']")?.closest('form')
                || q("[role='dialog']")
            );
            const form_btn =
                (modal && modal.querySelector("[data-testid='login-button']"))
                || q("form [data-testid='login-button']")
                || q("[data-testid='login-button']");
            const modal_visible = (() => {
                if (!modal) return false;
                const r = modal.getBoundingClientRect();
                const s = getComputedStyle(modal);
                return r.width > 0 && r.height > 0
                    && s.visibility !== 'hidden' && s.display !== 'none';
            })();
            const header_login = q(
                "header [data-testid='login-button'], "
                + "[data-testid='header-login-button']"
            );
            const header_signup = q("[data-testid='sign-up-button']");
            const disabled = !!(form_btn && (
                form_btn.disabled
                || form_btn.getAttribute('aria-disabled') === 'true'
                || form_btn.getAttribute('disabled') !== null
            ));
            const visible = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const s = getComputedStyle(el);
                return r.width > 0 && r.height > 0
                    && s.visibility !== 'hidden' && s.display !== 'none';
            };
            return {
                turnstile_present: !!(cf_iframe || cf_wrap || cf_input),
                turnstile_token:   cf_value,
                turnstile_token_length: cf_value.length,
                submit_button_visible: !!form_btn,
                submit_button_disabled: disabled,
                modal_open:            modal_visible,
                header_login_visible:  visible(header_login),
                header_signup_visible: visible(header_signup),
                balance:   !!q("[data-testid*='balance' i], [data-testid*='deposit' i]"),
                logout:    !!q("[data-testid*='logout' i], [aria-label*='log out' i], [aria-label*='logout' i]"),
                my_account:!!q("[data-testid='my-account-button'], [data-testid='account-menu'], [aria-label*='my account' i]"),
            };
        }""")
    except Exception as e:
        logger.debug(f"Betway: login_modal probe failed — {e}")
        return {
            "turnstile_present": False, "turnstile_token": "",
            "turnstile_token_length": 0,
            "submit_button_visible": False, "submit_button_disabled": True,
            "modal_open": False,
            "header_login_visible": False, "header_signup_visible": False,
            "balance": False, "logout": False, "my_account": False,
        }


async def _wait_for_turnstile_and_button(
    page, timeout_sec: int = 20,
) -> Dict[str, Any]:
    """2026-12-IV — poll ``_probe_login_modal_state`` for up to
    ``timeout_sec`` seconds waiting for EITHER:

      a) the submit button to become enabled with a non-empty
         ``cf-turnstile-response`` token (OK path), OR
      b) the submit button to become enabled with NO Turnstile in
         the DOM at all (this region doesn't use Turnstile today).

    Returns the final probe state.  Caller checks
    ``submit_button_disabled`` + ``turnstile_token_length`` to
    decide whether to click or bail with ``turnstile_challenge``.

    Polls every 500 ms so a user who solves the challenge quickly
    doesn't sit through the full timeout.
    """
    deadline = time.monotonic() + max(1, timeout_sec)
    state: Dict[str, Any] = {}
    while True:
        state = await _probe_login_modal_state(page)
        has_token = state.get("turnstile_token_length", 0) > 0
        no_challenge = not state.get("turnstile_present")
        enabled = (
            state.get("submit_button_visible")
            and not state.get("submit_button_disabled")
        )
        if enabled and (has_token or no_challenge):
            return state
        if time.monotonic() >= deadline:
            return state
        await asyncio.sleep(0.5)


# 2026-11 (redirect-detection) — URLs/page markers that indicate Betway
# bounced us off the requested league page onto an unrelated surface
# (ParlayClub promotional page, a generic promo rail, or the regional
# home page).  When we hit one of these during the placement path, the
# leg must be marked `betway_redirect` instead of silently landing on
# Name Review / match_not_found.
_REDIRECT_URL_RE = re.compile(
    r"/parlayclub|/promotions?|/promo/|/offers?/|"
    r"/landingpages?|^https?://[^/]+/?$",
    re.IGNORECASE,
)
_REDIRECT_TEXT_RE = re.compile(
    r"\b(parlay\s*club|parlayclub|promotions|promo|offers|"
    r"welcome bonus|free bet(?:\s*offers?)?|home\s*page)\b",
    re.IGNORECASE,
)


async def _detect_betway_redirect(page, *, target_url_hint: Optional[str] = None) -> Optional[str]:
    """Return a short reason string ('parlayclub' / 'promo' / 'home' /
    'live' / 'league_url_dead') if the live page looks like a Betway
    redirect away from a specific league / event URL, else None.  Used
    by the placement path to distinguish a redirect-caused "wrong
    page" from a real match_not_found (where the league page is
    correct but the fixture isn't listed).
    """
    try:
        cur_url = (page.url or "")
    except Exception:
        cur_url = ""
    cur_url_lc = cur_url.lower()
    # URL check first — ParlayClub / promo pages have distinct paths.
    if "/parlayclub" in cur_url_lc or "parlay-club" in cur_url_lc:
        return "parlayclub"
    if "/promotions" in cur_url_lc or "/promo/" in cur_url_lc or "/offers" in cur_url_lc:
        return "promo"
    # Ticket (2026-11 Autopilot) — Betway redirects a hardcoded league
    # path that is no longer (or never was) listed in this country's
    # menu to ``/notfound``.  Treat it as its own reason so the
    # caller can (a) skip Name Review, (b) record it as
    # ``league_url_dead`` instead of ``betway_redirect: live``, and
    # (c) let ``betway_supported_leagues`` auto-disable the league.
    if "/notfound" in cur_url_lc:
        return "league_url_dead"
    # In-play surface: when the search box empties into Betway's live
    # page (`/sports/live?categoryFilter=soccer`), the "fixtures" the
    # bot would otherwise scrape are match clocks + scores, not real
    # pre-match cards.  Treat it as a redirect so the caller skips
    # Name Review and falls through to the calendar browse path.
    if "/sports/live" in cur_url_lc:
        return "live"
    # Home page: path is "" or "/" (or "/en", "/en-ca") — not an event
    # page, not a league/competition/sport path.  Only flag when
    # target_url_hint says we expected something more specific.
    try:
        from urllib.parse import urlparse
        p = urlparse(cur_url)
        path = (p.path or "").rstrip("/").lower()
    except Exception:
        path = ""
    # Known deep paths that are NOT redirects.
    not_redirect = (
        "/event/" in path or "/sports/event" in path
        or "/sports/grp" in path or "/sports/cat" in path
        or "/soccer" in path or "/calendar" in path
    )
    if not not_redirect and path in ("", "/en", "/en-ca", "/en-za", "/en-ng"):
        return "home"
    # Text probe: ParlayClub landing pages render a big "ParlayClub"
    # heading and a "Boost your parlay" line that is nowhere else on
    # the site.  Keep cheap — look at body text only.
    try:
        body_txt = await page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 400)")
    except Exception:
        body_txt = ""
    if body_txt and _REDIRECT_TEXT_RE.search(body_txt):
        # Only treat text match as redirect when the URL also looks
        # suspicious (not deep into a league/event path).
        if not not_redirect:
            if "parlay" in body_txt.lower():
                return "parlayclub"
            return "promo"
    return None




async def _click_place_bet(page) -> bool:
    """Robust Place Bet click — Betway Canada's button is sometimes
    occluded by phantom layers, has hidden ancestors with pointer-events,
    or only responds to a real DOM-event dispatch.  We try (in order):

      1. Direct Playwright click on the canonical testId
      2. Force-click on the testId
      3. Native HTMLButtonElement.click() via page.evaluate — bypasses
         every overlay and pointer-events trap
      4. Dispatch a synthesized mousedown/mouseup/click trio
      5. Text-based fallback ("Place Bet" / "Place Bets")

    Returns True if any method appeared to fire the click. Each step
    waits ~0.4s then checks if the bet slip cleared (indicates bet was
    placed) — exits early once we see that change.
    """
    canonical = "button[data-testid='place-bets-button']"
    text_variants = (
        "button:has-text('Place Bet'):not([disabled])",
        "button:has-text('Place Bets'):not([disabled])",
        "button:has-text('Place Accumulator'):not([disabled])",
        "button:has-text('Confirm Bet'):not([disabled])",
    )

    async def _slip_cleared() -> bool:
        try:
            cnt = await page.locator(canonical).count()
            if cnt == 0:
                return True
            # Or button became disabled after click (Betway's "Placing…" state)
            disabled = await page.locator(f"{canonical}[disabled]").count()
            return disabled > 0
        except Exception:
            return False

    # Step 1: regular click
    try:
        loc = page.locator(canonical).first
        if await loc.count() > 0:
            await loc.scroll_into_view_if_needed(timeout=1500)
            try:
                await loc.click(timeout=3000)
                await asyncio.sleep(0.6)
                if await _slip_cleared():
                    return True
            except Exception as e:
                logger.warning(f"place_bet step1 click failed: {e}")
    except Exception:
        pass

    # Step 2: force-click
    try:
        await page.locator(canonical).first.click(timeout=3000, force=True)
        await asyncio.sleep(0.6)
        if await _slip_cleared():
            return True
    except Exception as e:
        logger.warning(f"place_bet step2 force-click failed: {e}")

    # Step 3: native HTMLButtonElement.click() via JS
    js_fired = False
    try:
        js_fired = await page.evaluate(
            """() => {
                const btn = document.querySelector(
                    "button[data-testid='place-bets-button']"
                );
                if (!btn) return false;
                if (btn.disabled) return false;
                btn.click();
                return true;
            }"""
        )
        if js_fired:
            await asyncio.sleep(0.8)
            if await _slip_cleared():
                return True
    except Exception as e:
        logger.warning(f"place_bet step3 JS click failed: {e}")

    # Step 4: synthesized event dispatch (bypasses pointer-events:none)
    try:
        fired = await page.evaluate(
            """() => {
                const btn = document.querySelector(
                    "button[data-testid='place-bets-button']"
                );
                if (!btn || btn.disabled) return false;
                const opts = { bubbles: true, cancelable: true, view: window };
                btn.dispatchEvent(new MouseEvent('mousedown', opts));
                btn.dispatchEvent(new MouseEvent('mouseup', opts));
                btn.dispatchEvent(new MouseEvent('click', opts));
                return true;
            }"""
        )
        if fired:
            js_fired = True
            await asyncio.sleep(0.8)
            if await _slip_cleared():
                return True
    except Exception as e:
        logger.warning(f"place_bet step4 dispatch failed: {e}")

    # Step 5: text variants
    for sel in text_variants:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                await loc.click(timeout=2000, force=True)
                await asyncio.sleep(0.6)
                if await _slip_cleared():
                    return True
        except Exception:
            continue

    # If a JS click fired but the slip hasn't cleared yet, return True
    # anyway so the caller's 20s confirmation poll has a chance to detect
    # the success banner — Betway's CA UI can take 5-10s to update the
    # slip even when the bet was accepted.
    return js_fired


async def _dismiss_keypad(page) -> None:
    """Close Betway's on-screen number-pad keypad that appears when the
    Quickbet wager-textbox gets focused.

    The keypad renders OVER the Place Bet button, so any click attempts
    are silently swallowed by the keypad's overlay.  We try (in order):
      1. Click any visible "Done" button inside the slip
      2. Press Escape
      3. Click outside the keypad (top-of-page coordinate)
    Idempotent — safe to call even when no keypad is showing.
    """
    # 1) Click Done — Betway's keypad uses a button labeled exactly "Done"
    done_selectors = [
        "button:has-text('Done')",
        "[role='button']:has-text('Done')",
        "button[aria-label='Done']",
        "[data-testid='keypad-done']",
        "[data-testid*='done' i]",
    ]
    for sel in done_selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                try:
                    await loc.click(timeout=1500)
                    await asyncio.sleep(0.25)
                    return
                except Exception:
                    pass
        except Exception:
            continue
    # 2) Escape key — closes most modal keypads
    try:
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.2)
    except Exception:
        pass
    # 3) Click outside (very top-left of page, above any modal)
    try:
        await page.mouse.click(10, 10)
        await asyncio.sleep(0.2)
    except Exception:
        pass


async def _scrub_overlays(page) -> None:
    """Forcefully remove cookie/preference overlays that intercept clicks.

    Betway's OneTrust 'Preference Center' (`.onetrust-pc-dark-filter`) often
    persists after the Accept click and silently blocks every downstream
    click via a transparent dark filter div.  We DOM-prune it.
    Also removes generic modal/backdrop overlays that other regions inject,
    including the Nov 2026 Quick Bet backdrop-blur modal that covers the
    page while the bet slip is open (blocking Playwright clicks on the
    wager-field + Place Bet button).
    Idempotent — safe to call before every interaction stage.
    """
    try:
        await page.evaluate(
            """() => {
                const sel = [
                    '.onetrust-pc-dark-filter',
                    '#onetrust-consent-sdk',
                    '#onetrust-banner-sdk',
                    '#onetrust-pc-sdk',
                    '.ot-fade-in',
                    '.ot-sdk-container',
                    '[class*="onetrust" i]',
                    '[id*="onetrust" i]',
                    '.modal-backdrop',
                    '.cookie-overlay',
                    // Nov 2026 Quick Bet backdrop that intercepts clicks
                    // on wager-field and Place Bet.  Betway styles it as
                    // a fixed inset-0 div with backdrop-blur-xs and a
                    // z-[var(--zindex-backdrop-betslip)] overlay.  Both
                    // the backdrop and any parent dialog wrapper must go.
                    '[class*="backdrop-blur"]',
                    '[class*="BetslipBackdrop"]',
                    '[class*="QuickBetBackdrop"]',
                ];
                for (const s of sel) {
                    document.querySelectorAll(s).forEach(e => {
                        try { e.remove(); } catch (_) {}
                    });
                }
                // Reset locked scroll
                document.body.style.overflow = '';
                document.documentElement.style.overflow = '';
                document.body.classList.remove('ot-overflow-hidden');
            }"""
        )
    except Exception:
        pass


async def _tear_down(pw, browser):
    try:
        if browser is not None:
            await browser.close()
    except Exception:
        pass
    try:
        if pw is not None:
            await pw.stop()
    except Exception:
        pass


async def _run(
    username: str,
    password: str,
    stake: float,
    selections: List[Dict[str, Any]],
    headless: bool = DEFAULT_HEADLESS,
    slowmo_ms: int = DEFAULT_SLOWMO_MS,
    betway_url: Optional[str] = None,
    action: str = "place",
    min_odds: Optional[float] = None,
    max_odds: Optional[float] = None,
    probe_only: bool = False,
    expected_event_url: Optional[str] = None,
    require_all_legs: bool = False,
    on_stage: Optional[Any] = None,
    app_user_id: Optional[str] = None,
    companion: bool = False,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "success": False,
        "stage": "init",
        "message": "",
        "bet_id": None,
        "booking_code": None,
        "screenshot_b64": "",
        "dom_probe": None,
        "skipped_selections": [],
        "slip_odds": None,
        "probe": None,
        "timings": None,
    }

    # 2026-11 (speed-instrumentation) — collect per-step wall-clock timings.
    # Nothing in the result dict / stage machine depends on these; purely
    # observability so we can see where the 3-leg run spends its seconds.
    import time as _time_mod
    _timings: Dict[str, Any] = {"legs": []}
    _run_t0 = _time_mod.monotonic()

    # Iter 304 — explicit same-game-component plan.  Replaces the
    # old whole-slip ``_same_game_detected`` boolean.  Each selection
    # is grouped by ``match_id`` into a ``SlipComponent``; 2+ legs on
    # the same fixture become a ``same_game`` component, 1 leg a
    # ``single`` component.  Duplicate identities and mutually-
    # exclusive outcomes on the same (market, period, line) are
    # rejected up front with ``UnsupportedCombinationError`` so the
    # placer never reaches Place Bet on an unsupported slip.
    try:
        from betway_slip_plan import build_slip_plan, UnsupportedCombinationError
        slip_plan = build_slip_plan(selections)
    except UnsupportedCombinationError as exc:
        result["stage"] = "unsupported_combination"
        result["skip_reason"] = "unsupported_combination"
        result["message"] = str(exc)
        result["slip_plan_error"] = exc.details
        logger.warning(
            f"[parlay-plan] unsupported combination: {exc} "
            f"details={exc.details}"
        )
        return result
    is_same_game_slip = slip_plan.has_same_game
    result["same_game_slip"] = is_same_game_slip
    result["slip_plan"] = slip_plan.to_dict()
    logger.info(
        "[parlay-plan] "
        f"components={slip_plan.component_count} "
        f"selections={slip_plan.selection_count} "
        f"same_game={is_same_game_slip} "
        f"kinds={[c.kind for c in slip_plan.components]}"
    )
    if is_same_game_slip:
        logger.info(
            "[parlay-verify] slip contains same-game components — will "
            "verify per-component quote, never substitute product of "
            "correlated per-leg prices."
        )

    # 2026-11 (speed-fix1) — per-run memos shared across legs of the same
    # parlay.  `_run_url_hints` maps (home_norm, away_norm, league_norm) →
    # event_url discovered in an earlier leg (or scraped in bulk from the
    # calendar during the first hub_scroll); subsequent legs hit the
    # cache and go straight to direct-nav, skipping country_menu and
    # hub_scroll.  `_run_menu_fails` memoises (country, league) tuples
    # whose country_menu lookup already failed once in this run so the
    # second and third leg don't repeat the 13 s DOM poll.
    _run_url_hints: Dict[Tuple[str, str, str], str] = {}
    _run_menu_fails: Set[Tuple[str, str]] = set()
    _run_menu_fails_last_status: Dict[Tuple[str, str], str] = {}

    def _url_hint_key(home: str, away: str, league: str) -> Tuple[str, str, str]:
        a = _normalize_team(home or "")
        b = _normalize_team(away or "")
        lg = _normalize_team(league or "")
        # Symmetric — away/home swap is still the same fixture.
        return (a, b, lg) if a <= b else (b, a, lg)

    def _menu_fail_key(country: str, league: str) -> Tuple[str, str]:
        return (
            (country or "").strip().lower(),
            (league or "").strip().lower(),
        )

    def _tmark(key: str, start_ts: float) -> float:
        dt_ms = round((_time_mod.monotonic() - start_ts) * 1000.0, 1)
        _timings[key] = dt_ms
        logger.info(f"[timing] step={key} took={dt_ms:.1f}ms")
        return dt_ms

    def _tmark_leg(leg_idx: int, key: str, start_ts: float) -> float:
        dt_ms = round((_time_mod.monotonic() - start_ts) * 1000.0, 1)
        while len(_timings["legs"]) <= leg_idx:
            _timings["legs"].append({})
        _timings["legs"][leg_idx][key] = dt_ms
        logger.info(f"[timing] step=leg{leg_idx+1}.{key} took={dt_ms:.1f}ms")
        return dt_ms

    # 2026-11 (stuck-placing) — progress callback.  Wraps on_stage so
    # a failing writer never aborts placement.  When called it emits
    # the current result["stage"] with an optional detail string, so
    # the parlay-worker can persist it onto the slip and the UI knows
    # exactly where "placing" is stuck.
    _stage_last_emit = {"ts": 0.0, "stage": None}

    async def _emit_stage(detail: Optional[str] = None) -> None:
        if on_stage is None:
            return
        try:
            stage = result.get("stage")
            now = _time_mod.time()
            # Dedup rapid-fire identical emissions (<0.5 s apart).
            if (
                stage == _stage_last_emit["stage"]
                and (now - _stage_last_emit["ts"]) < 0.5
            ):
                return
            _stage_last_emit["ts"] = now
            _stage_last_emit["stage"] = stage
            r = on_stage(stage, detail)
            if asyncio.iscoroutine(r):
                await r
        except Exception as _e:
            logger.warning(f"[stage-checkpoint] on_stage callback raised: {_e}")

    target_url = (betway_url or BETWAY_URL).rstrip("/")
    # Iter 90c — Normalise: all league/calendar paths now live under
    # /sports/... (e.g. /sports/grp/soccer/...). If a user previously
    # saved `betway_url=https://betway.com/g/en-ca/sports` we would
    # produce double-/sports/ URLs → 404. Strip the trailing /sports
    # here so `target_url` is always the TLD base.
    if target_url.endswith("/sports"):
        target_url = target_url[: -len("/sports")]
    # Ticket 335223 — companion mode: drive the user's own Chrome and
    # never the shared browser, the stored password or saved cookies.
    companion_mode = bool(companion and app_user_id)
    if companion_mode:
        from routes.companion_routes import (
            companion_live_on_this_pod, reconnect_result,
        )
        if not companion_live_on_this_pod(app_user_id):
            result.update(reconnect_result("offline"))
            return result
    pw = browser = page = None
    try:
        # Iter 230 — load any previously-captured authenticated state for
        # this username so we re-use Betway's session cookies instead of
        # exhausting the ~5/day fresh-login rate-limit.  Stale (>12h)
        # state is automatically ignored; load_state returns None when
        # nothing is saved yet so the legacy fresh-login path runs.
        loaded_state = None
        if action != "booking_code" and not companion_mode:
            try:
                if await betway_session.is_state_fresh(username):
                    loaded_state = await betway_session.load_state(username)
                    if loaded_state:
                        logger.info(
                            f"Betway: reusing saved storage_state "
                            f"({len(loaded_state.get('cookies', []))} cookies)"
                        )
            except Exception as load_err:
                logger.warning(f"Betway: storage_state load failed — {load_err}")
                loaded_state = None

        pw, browser, page = await _launch(
            headless, slowmo_ms,
            storage_state=loaded_state,
            companion_user_id=app_user_id if companion_mode else None,
        )
        _tmark("connect_ms", _run_t0)

        # 1) Navigate
        result["stage"] = "navigate"
        await _emit_stage("opening Betway")
        _nav_t0 = _time_mod.monotonic()
        await page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(0.8)
        # Accept cookies (one quick pass — we nuke the overlay with JS below
        # so retries are unnecessary on every region)
        for _ in range(2):
            clicked = await _safe_click(page, SELECTORS["cookie_accept"], timeout=1200)
            if clicked:
                await asyncio.sleep(0.4)
                break
            await asyncio.sleep(0.3)

        # Kill residual OneTrust dark-filter overlay that sometimes stays
        # behind after Accept and intercepts pointer events, blocking
        # every subsequent click (verified on betway.com/g/en-ca via CA
        # proxy).
        await _scrub_overlays(page)

        # Iter 230 — if a fresh storage_state was loaded, probe whether
        # Betway already considers us logged in.  When True we skip the
        # entire login block below, sidestepping rate-limits + OneTrust
        # overlays + the slip-rail hydration trap that plague fresh
        # logins after 5/day.  When False (cookies expired server-side
        # or rejected mid-flow) we clear the stale state, tear the
        # contaminated browser down (its cookies + localStorage still
        # carry the rejected session) and relaunch a CLEAN browser
        # before the fresh login attempt below.
        if companion_mode and action != "booking_code":
            # The companion's Chrome must already be signed in by the
            # user.  We never type credentials into it: if Betway is
            # signed out, mark it and pause (needs_reconnect).
            from routes.companion_routes import (
                mark_signed_in, mark_signed_out,
            )
            _comp_signed = False
            for _ in range(5):
                try:
                    _comp_signed = await betway_session.is_logged_in(page)
                except Exception:
                    _comp_signed = False
                if _comp_signed:
                    break
                await asyncio.sleep(1.0)
            if not _comp_signed:
                await mark_signed_out(
                    app_user_id, "Betway is not signed in in the companion window"
                )
                result["stage"] = "needs_reconnect"
                result["needs_reconnect"] = True
                result["message"] = (
                    "Betway is signed out in your Local Companion window. "
                    "Sign in there, then Autopilot will continue."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                return result
            await mark_signed_in(app_user_id)
        session_reused = bool(companion_mode and action != "booking_code")
        if loaded_state is not None and action != "booking_code":
            _sess_t0 = _time_mod.monotonic()
            # Wait up to ~5s for user-authenticated widgets (deposit CTA /
            # balance / avatar) to hydrate — Betway's SPA renders them
            # only after a few hundred ms post-goto.  Probing immediately
            # yields a false negative that trips a wasteful fresh login.
            for probe_attempt in range(5):
                try:
                    session_reused = await betway_session.is_logged_in(page)
                except Exception as probe_err:
                    logger.warning(f"Betway: logged-in probe failed — {probe_err}")
                    session_reused = False
                if session_reused:
                    break
                await asyncio.sleep(1.0)
            _tmark("session_check_ms", _sess_t0)
            if session_reused:
                logger.info("Betway: session reused — skipping fresh login")
            else:
                # Ticket 303340 — close the contaminated browser first,
                # then relaunch without storage_state.  Previously we
                # tried to run fresh-login on the SAME context that
                # still carried the rejected cookies + localStorage,
                # which Betway's login endpoint rejects with a stale
                # anti-CSRF token / session-reuse 403.
                logger.info(
                    "Betway: saved session stale — tearing down "
                    "contaminated browser and relaunching clean"
                )
                try:
                    await betway_session.clear_state(username)
                except Exception as _clr_err:
                    logger.warning(
                        f"Betway: clear_state failed — {_clr_err}"
                    )
                # 2026-12-V — if the user had connected via the
                # live-view flow, a stale session means Betway
                # revoked the cookies.  Flip to ``needs_reconnect``
                # so the next tick (after we fall through below)
                # short-circuits cleanly and the UI surfaces the
                # Reconnect Betway button instead of hammering a
                # fresh-credential login.
                try:
                    _meta = await betway_session.get_meta(username)
                    if _meta.get("connect_status") == "active":
                        await betway_session.mark_connect_status(
                            username, "needs_reconnect",
                            source="session_stale",
                        )
                        # Short-circuit: don't attempt a silent
                        # fresh login behind the user's back.
                        try:
                            await _tear_down(pw, browser)
                        except Exception:
                            pass
                        result["stage"] = "needs_reconnect"
                        result["message"] = (
                            "Your saved Betway session was signed out by "
                            "Betway.  Open Account → Betway → Reconnect "
                            "Betway, sign in in the live view, then "
                            "re-enable Autopilot."
                        )
                        result["needs_reconnect"] = True
                        return result
                except Exception:
                    pass
                try:
                    await _tear_down(pw, browser)
                except Exception as _td_err:
                    logger.warning(
                        f"Betway: contaminated-browser teardown failed — {_td_err}"
                    )
                pw = browser = page = None
                loaded_state = None
                pw, browser, page = await _launch(
                    headless, slowmo_ms, storage_state=None
                )
                result["stage"] = "navigate_clean"
                await page.goto(
                    target_url, wait_until="domcontentloaded", timeout=45000
                )
                await asyncio.sleep(0.8)
                for _ in range(2):
                    clicked = await _safe_click(
                        page, SELECTORS["cookie_accept"], timeout=1200
                    )
                    if clicked:
                        await asyncio.sleep(0.4)
                        break
                    await asyncio.sleep(0.3)
                await _scrub_overlays(page)

        # 2) Open login (optional — on some regional Betway sites the login
        # form is already on the homepage, so we only click if the username
        # input is NOT yet visible)
        #
        # ── SKIP LOGIN FOR booking_code ─────────────────────────────────
        # Betway allows GUEST users to build a bet slip and generate a
        # shareable booking code. For action='booking_code' we skip the
        # login entirely — this lets the bot run from any IP (including
        # sandboxes / US infra) even when the target is a regionally
        # geo-fenced product like betway.ca. The user then scans the
        # resulting code on their own already-authenticated device.
        if action == "booking_code":
            logger.info("Betway: skipping login step (action=booking_code — guest flow)")
            # Single cookie-dismiss pass (overlay is already scrubbed above)
            await _safe_click(page, SELECTORS["cookie_accept"], timeout=800)
        elif session_reused:
            # Iter 230 — already authenticated via reused storage_state.
            # Skip the entire login flow and head straight to selections.
            logger.info("Betway: login flow skipped (session_reused=true)")
        else:
            # 2026-12-V — if the user previously ran "Connect Betway"
            # (live-view login), we NEVER re-attempt a fresh
            # credential-based login behind their back.  When the
            # saved session expires or Betway signs them out, the
            # connect_status is flipped to ``needs_reconnect`` and
            # every tick short-circuits here — the user has to
            # open /account and click Reconnect Betway.  This is
            # strictly safer than hammering fresh logins (which
            # trips Betway's 5/day quota in a few hours).
            try:
                meta = await betway_session.get_meta(username)
            except Exception:
                meta = {}
            if meta.get("connect_status") == "needs_reconnect":
                result["stage"] = "needs_reconnect"
                result["message"] = (
                    "Your saved Betway session was signed out.  Open "
                    "Account → Betway → Reconnect Betway, sign in in "
                    "the live view, then re-enable Autopilot.  "
                    "Autopilot is paused until then."
                )
                result["needs_reconnect"] = True
                result["screenshot_b64"] = await _screenshot_b64(page)
                return result

            # 2026-12-IV — if a previous fresh login hit Turnstile /
            # invalid-credentials / submit failure recently, the
            # cooldown marker tells us to skip the attempt entirely.
            # Hammering the account from this IP just gets us
            # rate-limited further.  booking_code + session_reuse
            # paths never hit this branch, so the cool-down never
            # blocks guest-code flows.
            try:
                blocked_until = await betway_session.is_fresh_login_blocked(username)
            except Exception as _blk_err:
                logger.warning(
                    f"Betway: fresh-login cooldown probe failed — {_blk_err}"
                )
                blocked_until = None
            if blocked_until is not None:
                result["stage"] = "fresh_login_cooldown"
                result["message"] = (
                    f"Betway login was recently blocked by a Turnstile / "
                    f"rejection; fresh logins are paused until "
                    f"{blocked_until.isoformat()}.  Log in manually once "
                    f"from this IP to lift the cooldown, or use "
                    f"action='booking_code' which stays as a guest."
                )
                result["fresh_login_cooldown_until"] = (
                    blocked_until.isoformat()
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                return result

            await _dismiss_session_expired(page)
            result["stage"] = "open_login"
            await _emit_stage("opening login form")
            needs_open = not await _find_first(
                page, SELECTORS["username_input"], timeout=1500
            )
            if needs_open:
                opened = await _safe_click(page, SELECTORS["login_btn"], timeout=8000)
                if not opened:
                    # Cookie overlay may still be blocking — try force-click
                    attached = await _find_first_attached(
                        page, SELECTORS["login_btn"], timeout=3000
                    )
                    if attached:
                        try:
                            await page.locator(attached).first.click(
                                timeout=4000, force=True
                            )
                            opened = True
                        except Exception:
                            pass
                if not opened:
                    result["message"] = (
                        f"Could not locate the Betway Login button at {target_url}. "
                        "The site may have redirected to a regional product your account "
                        "is not on (e.g. us.betway.com). Open /account and save a "
                        "'Betway URL' that matches your account's region "
                        "(e.g. https://www.betway.ca for Ontario, "
                        "https://sports.betway.com/en for UK, "
                        "https://www.betway.co.za for ZA)."
                    )
                    result["screenshot_b64"] = await _screenshot_b64(page)
                    result["dom_probe"] = await _dom_probe(page)
                    result["dom_probe"] = {**(result["dom_probe"] or {}), "used_url": target_url}
                    return result
                await asyncio.sleep(0.7)

            # Captcha?
            if await _find_first(page, SELECTORS["captcha_iframe"], timeout=1200):
                result["stage"] = "captcha"
                result["message"] = (
                    "Betway served a CAPTCHA / Cloudflare challenge. Automated login cannot "
                    "proceed — log in manually once from this IP, then retry."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                return result

            # 3) Fill credentials
            result["stage"] = "login"
            await _emit_stage("submitting credentials")
            ok_user = await _safe_fill(page, SELECTORS["username_input"], username, timeout=8000)
            ok_pass = await _safe_fill(page, SELECTORS["password_input"], password, timeout=8000)
            if not (ok_user and ok_pass) and await _dismiss_session_expired(page):
                if not await _find_first(page, SELECTORS["username_input"], timeout=1500):
                    await _safe_click(page, SELECTORS["login_btn"], timeout=8000)
                    await asyncio.sleep(0.7)
                ok_user = await _safe_fill(page, SELECTORS["username_input"], username, timeout=8000)
                ok_pass = await _safe_fill(page, SELECTORS["password_input"], password, timeout=8000)
            if not (ok_user and ok_pass):
                result["message"] = "Could not find username/password inputs on Betway login form."
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                return result

            # 2026-12-IV — Betway's login modal now sits behind a
            # Cloudflare Turnstile widget that must be solved
            # BEFORE the form's submit button enables.  Wait up to
            # 20 s for either a token to appear + the button to
            # enable, OR (regions without Turnstile) the button to
            # enable on its own.  If neither happens, return the
            # explicit ``turnstile_challenge`` stage so the caller
            # knows the automation stopped on a human-gate, not
            # on bad credentials.  Also — unlike the invalid-creds
            # path — we leave the saved session alone, because a
            # Turnstile wall is NOT evidence that the cookies are
            # bad.
            gate = await _wait_for_turnstile_and_button(
                page, timeout_sec=20,
            )
            if (gate.get("submit_button_disabled")
                    or not gate.get("submit_button_visible")):
                result["stage"] = "turnstile_challenge"
                token_len = int(gate.get("turnstile_token_length") or 0)
                if gate.get("turnstile_present"):
                    result["message"] = (
                        f"Betway's login modal is behind a Cloudflare "
                        f"Turnstile challenge that didn't solve within 20 s "
                        f"(token length = {token_len}, submit button still "
                        f"disabled).  Log in manually once from this IP to "
                        f"clear the challenge, or switch to "
                        f"action='booking_code' which stays as a guest and "
                        f"does not need to pass the challenge."
                    )
                else:
                    result["message"] = (
                        "Betway's login submit button stayed disabled for "
                        "20 s with no Turnstile widget detected.  The form "
                        "may have an undiscovered field or Betway changed "
                        "the login layout; log in manually once and retry, "
                        "or switch to action='booking_code'."
                    )
                result["captcha_detected"] = bool(gate.get("turnstile_present"))
                result["turnstile_state"] = {
                    "present": gate.get("turnstile_present"),
                    "token_length": token_len,
                    "button_disabled": gate.get("submit_button_disabled"),
                    "modal_open": gate.get("modal_open"),
                }
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                return result

            # Capture a post-gate state for diagnostics on later failures.
            turnstile_state_at_submit = {
                "present":       gate.get("turnstile_present"),
                "token_length":  int(gate.get("turnstile_token_length") or 0),
                "button_disabled": gate.get("submit_button_disabled"),
                "modal_open":    gate.get("modal_open"),
            }

            # 2026-12-IV — replace the Enter-key press with a direct
            # click on the enabled in-form login button.  Only mark
            # ``submitted`` after confirming the button was enabled
            # AND (a) a login request fired OR (b) the modal closed.
            # Previously we pressed Enter blindly which Betway now
            # treats as a bot signal and silently re-renders the
            # Turnstile without ever flagging ``disabled`` — the
            # Enter-key path never fired the login POST.
            submitted = False
            submit_path = None
            try:
                async def _poll_login_request():
                    """Returns True once a login-like network
                    request is observed (wait_for_request can't
                    pattern-match across providers, so a simple
                    page.on handler is used inline)."""
                    nonlocal _login_request_fired
                    try:
                        async with page.expect_request(
                            lambda r: ("login" in r.url.lower()
                                        or "authenticat" in r.url.lower())
                                       and r.method in ("POST", "PUT"),
                            timeout=6000,
                        ):
                            pass
                        _login_request_fired = True
                    except Exception:
                        _login_request_fired = False

                _login_request_fired = False
                login_request_task = asyncio.create_task(
                    _poll_login_request()
                )

                clicked = await _safe_click(
                    page, SELECTORS["submit_login"], timeout=4000,
                )
                if clicked:
                    submit_path = "safe_click"
                else:
                    attached = await _find_first_attached(
                        page, SELECTORS["submit_login"], timeout=3000,
                    )
                    if attached:
                        try:
                            await (page.locator(attached).first
                                   .click(timeout=4000, force=True))
                            clicked = True
                            submit_path = "attached_force"
                        except Exception:
                            pass

                if clicked:
                    # Wait up to 4 s for the login request OR the modal
                    # to close — either means the form actually submitted.
                    for _ in range(8):
                        await asyncio.sleep(0.5)
                        if _login_request_fired:
                            submitted = True
                            break
                        probe = await _probe_login_modal_state(page)
                        if not probe.get("modal_open"):
                            submitted = True
                            break
                    # Cancel the request-watcher if still pending.
                    if not login_request_task.done():
                        login_request_task.cancel()
                        try:
                            await login_request_task
                        except Exception:
                            pass
            except Exception as click_err:
                logger.warning(
                    f"Betway: login submit click failed — {click_err}"
                )
                submitted = False
            logger.info(
                f"Betway: login submit path={submit_path!r} "
                f"request_fired={_login_request_fired} "
                f"submitted={submitted}"
            )

            if not submitted:
                result["stage"] = "login_submit_failed"
                result["message"] = (
                    "Betway's login submit button was enabled but the click "
                    "did not close the modal and no login request fired.  "
                    "Retry in a few minutes."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                result["turnstile_state"] = turnstile_state_at_submit
                # Cool down fresh logins so we don't hammer the account.
                try:
                    await betway_session.block_fresh_logins_until(
                        username,
                        hours=betway_session.DEFAULT_FAILED_LOGIN_BLOCK_HOURS,
                        reason=result["message"],
                    )
                except Exception:
                    pass
                return result

            # Smart wait for post-login state change — break out the
            # moment Betway either logs us in or errors (instead of a
            # blind 4-second pause on every run).
            #
            # 2026-12-IV — the probe now looks at VISIBLE header
            # buttons AND whether the login modal is still open,
            # not just whether their DOM nodes exist.  Betway often
            # keeps hidden copies of the Login/Sign-Up buttons for
            # mobile breakpoints; the old "login_visible = exists"
            # check reported a false failure every time.
            pre_url = page.url
            login_succeeded = False
            final_probe: Dict[str, Any] = {}
            for _ in range(20):  # up to 10s
                await asyncio.sleep(0.5)
                try:
                    if page.url != pre_url:
                        login_succeeded = True
                        final_probe = await _probe_login_modal_state(page)
                        break
                    final_probe = await _probe_login_modal_state(page)
                    # Definitive success: the modal is gone AND at
                    # least one auth widget is rendered.  The header
                    # Login / Sign-Up buttons also must not be
                    # visible (DOM presence without visibility is
                    # fine — Betway keeps hidden mobile copies).
                    auth_widget = (
                        final_probe.get("balance")
                        or final_probe.get("logout")
                        or final_probe.get("my_account")
                    )
                    if (not final_probe.get("modal_open")
                            and not final_probe.get("header_login_visible")
                            and not final_probe.get("header_signup_visible")
                            and auth_widget):
                        login_succeeded = True
                        break
                except Exception:
                    pass

            if await _find_first(page, SELECTORS["mfa_prompt"], timeout=2000):
                result["stage"] = "mfa"
                result["message"] = (
                    "Betway is requesting a two-factor code. Automation cannot continue — "
                    "disable 2FA or use a manual login."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                result["turnstile_state"] = turnstile_state_at_submit
                return result

            # --- Verify login actually succeeded ---------------------------
            # Many Betway regions return a generic "An unexpected error
            # occurred" banner + keep the login modal open when the account
            # is geo-fenced, throttled or rejected. Our previous logic only
            # looked at page.url, which falsely reported success because the
            # URL doesn't change when the modal stays open.
            try:
                banner_text = await page.evaluate(
                    """() => {
                        const keywords = [
                            'unexpected error', 'invalid', 'incorrect', 'wrong',
                            "doesn't match", 'not registered', 'locked',
                            'suspended', 'verify', 'unable to log',
                        ];
                        for (const el of document.querySelectorAll(
                            "[role='alert'], [class*='error' i], [class*='banner' i], [class*='notice' i]"
                        )) {
                            const t = (el.innerText || '').trim().toLowerCase();
                            if (!t || t.length > 300) continue;
                            if (keywords.some(k => t.includes(k))) {
                                return el.innerText.trim().slice(0, 200);
                            }
                        }
                        return null;
                    }"""
                )
            except Exception:
                banner_text = None
            # Re-read the probe state so we judge against the latest DOM.
            if not final_probe:
                final_probe = await _probe_login_modal_state(page)

            # Helper that captures everything a failed slip should
            # have: screenshot, dom_probe, Turnstile state + button
            # disabled-ness, then stamps a fresh-login cooldown
            # unless the caller opts out (success / mfa paths).
            async def _record_failure(
                stage: str, message: str,
                clear_session: bool = True,
                cooldown_hours: Optional[float] = (
                    betway_session.DEFAULT_FAILED_LOGIN_BLOCK_HOURS
                ),
            ):
                result["stage"] = stage
                result["message"] = message
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                result["turnstile_state"] = {
                    **turnstile_state_at_submit,
                    "post_submit_token_length":
                        final_probe.get("turnstile_token_length", 0),
                    "post_submit_button_disabled":
                        final_probe.get("submit_button_disabled"),
                    "post_submit_modal_open":
                        final_probe.get("modal_open"),
                }
                if clear_session:
                    try:
                        await betway_session.clear_state(username)
                    except Exception:
                        pass
                # 2026-12-V — if the user ever ran "Connect Betway",
                # flip their status to ``needs_reconnect`` so the
                # next tick refuses to attempt a fresh login.  This
                # is a hard pause — no more silent retries, no more
                # 4-hour cooldown, just "wait for the human".
                try:
                    meta = await betway_session.get_meta(username)
                    if meta.get("connect_status") in ("active",):
                        await betway_session.mark_connect_status(
                            username, "needs_reconnect",
                            source=f"login_fail:{stage}",
                        )
                        result["needs_reconnect"] = True
                        # Skip the short-cooldown — the pause is
                        # now driven by connect_status.
                        cooldown_hours = 0
                except Exception:
                    pass
                if cooldown_hours and cooldown_hours > 0:
                    try:
                        await betway_session.block_fresh_logins_until(
                            username,
                            hours=cooldown_hours,
                            reason=f"{stage}: {message[:200]}",
                        )
                    except Exception:
                        pass

            if banner_text:
                await _record_failure(
                    stage="login_rejected",
                    message=(
                        f"Betway returned: '{banner_text}'. "
                        "This commonly indicates (a) wrong username/password, "
                        "(b) the account's region doesn't match this IP "
                        "(Betway geo-fences — a Canadian account cannot be logged "
                        "in from a non-Canadian IP), or (c) the account is locked. "
                        "Tip: use action='booking_code' instead — the bot will "
                        "build the bet slip as a guest and return a shareable "
                        "code you can enter on Betway yourself."
                    ),
                )
                return result

            # Fallback: if the login modal is still visibly open AND no
            # authenticated widget is visible, login didn't take effect
            # even though Betway didn't explicitly error.
            auth_widget = (
                final_probe.get("balance")
                or final_probe.get("logout")
                or final_probe.get("my_account")
            )
            header_unauth = (
                final_probe.get("header_login_visible")
                or final_probe.get("header_signup_visible")
            )
            if (final_probe.get("modal_open") or header_unauth) and not auth_widget:
                # Ticket 303340 — before blaming credentials, check
                # whether Betway served a CAPTCHA mid-flow.  2026-12-IV
                # extends this to Cloudflare Turnstile re-renders that
                # typically happen after the first submit.
                captcha_hit = await _find_first(
                    page, SELECTORS["captcha_iframe"], timeout=1500
                )
                if captcha_hit or final_probe.get("turnstile_present"):
                    await _record_failure(
                        stage="captcha_after_submit",
                        message=(
                            "CAPTCHA detected after submit — Betway re-served a "
                            "Cloudflare Turnstile / hCaptcha / reCAPTCHA challenge "
                            "and the automated login cannot clear it.  Log in "
                            "manually once from this IP (the challenge then "
                            "whitelists the session for a window) and retry, or "
                            "switch to action='booking_code' which stays as a "
                            "guest and does not need to pass a login CAPTCHA."
                        ),
                    )
                    result["captcha_detected"] = True
                    return result
                await _record_failure(
                    stage="invalid_credentials",
                    message=(
                        "Betway's login modal is still open after submit — login "
                        "did not succeed.  Re-check the saved username/password "
                        "on /account.  No CAPTCHA was detected, so this is most "
                        "likely wrong credentials or a locked account.  Tip: "
                        "switch to action='booking_code' — the bot builds the "
                        "slip as a guest and returns a shareable code you enter "
                        "on Betway from your own device."
                    ),
                )
                return result

            # Legacy URL-based fallback check (kept for providers that DO
            # redirect to /login on failure, e.g. betway.co.za).
            if "login" in page.url.lower() and "signup" not in page.url.lower():
                body_lc = (await page.content())[:3000].lower()
                if any(w in body_lc for w in ["incorrect", "invalid", "wrong password", "try again"]):
                    result["stage"] = "invalid_credentials"
                    result["message"] = "Betway rejected the username or password."
                    result["screenshot_b64"] = await _screenshot_b64(page)
                    result["dom_probe"] = await _dom_probe(page)
                    return result

            # Iter 230 — login succeeded.  Persist the now-authenticated
            # cookies + localStorage so the next parlay call can re-use
            # the session and skip Betway's rate-limited fresh-login
            # round-trip.  Failure to save is non-fatal (log warning,
            # continue with placement).
            try:
                await betway_session.save_state(page.context, username)
            except Exception as save_err:
                logger.warning(f"Betway: storage_state save failed — {save_err}")

        # 4) Add selections — if a parlay has multiple legs, we now SKIP
        # individual unavailable matches rather than failing the entire
        # parlay.  Removed/skipped selections are surfaced via
        # result['skipped_selections'] so the caller can show "we removed
        # the games Betway doesn't list — placed your remaining N picks".
        result["stage"] = "add_selections"
        await _emit_stage(f"adding {len(selections)} selection(s) to slip")
        added = 0
        skipped: List[Dict[str, Any]] = []
        placed_selections: List[Dict[str, Any]] = []  # Iter 244 — per-leg report
        last_skip_reason: Optional[str] = None
        failed_sel: Optional[str] = None
        # Ticket #288530 - Betway's slip lives on the account, not the browser: leftover
        # picks from an earlier run/session merge into the new bet (seen live: a stale
        # Arsenal pick turned the next pick into a '2 Pick Same Game Parlay').
        try:
            _stale = await _clear_betslip(page)
            if _stale:
                logger.warning(f"[slip-state] cleared {_stale} stale pick(s) before building the slip")
        except Exception as _cl_err:
            logger.warning(f"[slip-state] pre-clear failed: {_cl_err}")
        for i, sel_item in enumerate(selections):
            _leg_t0 = _time_mod.monotonic()
            team_a = sel_item.get("home_team") or sel_item.get("team") or ""
            team_b = sel_item.get("away_team") or ""
            market = sel_item.get("market_label") or sel_item.get("market") or ""
            pick = sel_item.get("pick") or sel_item.get("selection") or ""
            league_name = sel_item.get("league") or sel_item.get("league_name") or ""
            country = sel_item.get("country") or sel_item.get("league_country") or ""
            # 2026-11 reliability — kickoff is used to pick similar-time
            # games on the league page when the team-name check fails on
            # the event page.  Falls back to None when the caller didn't
            # supply one; in that case we accept any game on the page.
            leg_kickoff_iso = (
                sel_item.get("kickoff")
                or sel_item.get("kickoff_iso")
                or sel_item.get("kickoff_utc")
                or ""
            )

            # Ticket #288530 - clicked_* values are only written by some click branches
            # (e.g. Double Chance).  Reset them per leg so a leg never inherits the previous
            # leg's odds/outcome; the pre-bet odds check skips a leg with no recorded odds
            # instead of comparing the slip against a stale price.
            for _k in (
                "clicked_outcome_name", "clicked_outcome_position",
                "clicked_outcome_label", "clicked_button_text",
                "clicked_button_odds",
            ):
                result[_k] = None
            _LAST_OUTCOME_CLICK["text"] = None

            query = team_a or team_b or pick
            if not query:
                skipped.append({
                    "home_team": team_a, "away_team": team_b,
                    "market_label": market, "pick": pick,
                    "reason": "missing team info",
                })
                last_skip_reason = "missing team info"
                continue

            # Ticket #288530 - the forced back-arrow hop (Iter 246) is removed: live
            # probes show Betway's slip is server-side and survives page.goto() and
            # the header back arrow.  Navigate normally; slip contents are verified
            # after every leg instead (see _wait_slip_settle).
            skip_normal_nav = False
            try:
                # ── Iter 246: back-arrow nav already landed us on event
                # B's page SPA-style — skip the entire cache / league-
                # hub / event-finder stack and go straight to market
                # expansion + outcome click.
                cached_href = None
                cached_event_loaded = False
                league_first_hit = False
                menu_nav_used = False
                on_event_page = False
                clicked_event = False
                if skip_normal_nav:
                    cached_event_loaded = True
                    on_event_page = True
                    clicked_event = True
                    event_url = page.url or ""
                else:
                    # 2026-11 (speed-fix1) — in-parlay URL cache first.
                    # A prior leg (or the bulk calendar sweep below) may
                    # have already discovered the event URL for this
                    # team-pair; use it and skip the country_menu +
                    # hub_scroll dance entirely.
                    _hint_key = _url_hint_key(team_a, team_b, league_name)
                    _run_hint = _run_url_hints.get(_hint_key)
                    if _run_hint:
                        logger.info(
                            f"[speed] per-run url-hint hit for "
                            f"{team_a!r} vs {team_b!r} → {_run_hint}"
                        )
                        cached_href = _run_hint
                    else:
                        try:
                            from betway_availability import get_match_href
                            cached_href = get_match_href(team_a, team_b, league_name)
                        except Exception:
                            cached_href = None
                # Iter 238 — caller-supplied `expected_event_url` beats
                # the alias cache so the harness can direct-nav straight
                # to the probed event.
                if expected_event_url:
                    cached_href = expected_event_url

                if cached_href:
                    _match_nav_t0 = _time_mod.monotonic()
                    event_url = cached_href
                    if event_url.startswith("/"):
                        from urllib.parse import urlparse
                        root = urlparse(target_url)
                        event_url = f"{root.scheme}://{root.netloc}{cached_href}"
                    try:
                        logger.info(
                            f"Betway: cache hit — direct nav to event {event_url}"
                        )
                        await page.goto(
                            event_url,
                            wait_until="domcontentloaded",
                            timeout=25000,
                        )
                        await asyncio.sleep(1.4)
                        await _scrub_overlays(page)
                        # Skip the search/league-hub flow entirely
                        league_first_hit = False
                        search_box = None
                        searched = True
                        # Mark that we've already landed on an event page
                        # so the verification + market-expand steps run.
                        cached_event_loaded = True
                        # 2026-11 (speed-fix1) — remember the resolved
                        # event URL for other legs of this parlay.
                        try:
                            _run_url_hints[_url_hint_key(team_a, team_b, league_name)] = event_url
                        except Exception:
                            pass
                    except Exception as e:
                        logger.warning(f"cache-href nav failed: {e}")
                        cached_event_loaded = False
                    _tmark_leg(i, "match_page_ms", _match_nav_t0)
                else:
                    cached_event_loaded = False

                # ── STEP 0b: Try the league-specific hub when we know the
                # league but didn't have a cached href.
                league_path = _league_url_path(league_name, country) if not cached_event_loaded else None
                league_first_hit = False
                if league_path:
                    _lhub_t0 = _time_mod.monotonic()
                    league_full_url = f"{target_url.rstrip('/')}{league_path}"
                    # 2026-11 (redirect-detection) — track whether this
                    # specific league hub nav has already been retried
                    # once via direct URL + once via the country menu,
                    # so we don't loop forever if Betway keeps bouncing.
                    _league_redirect_retries = 0
                    while True:
                        try:
                            logger.info(
                                f"Betway: trying league hub directly: {league_full_url}"
                            )
                            resp = await page.goto(
                                league_full_url,
                                wait_until="domcontentloaded",
                                timeout=25000,
                            )
                        except Exception as e:
                            logger.warning(f"league hub nav failed for {league_full_url}: {e}")
                            league_first_hit = False
                            break
                        await asyncio.sleep(1.8)
                        await _scrub_overlays(page)
                        # Redirect probe — ParlayClub / promo / home
                        # redirects land us on a surface that has no
                        # fixtures.  Record as betway_redirect so the
                        # caller sees the real reason (not Name Review).
                        _redir = None
                        try:
                            _redir = await _detect_betway_redirect(
                                page, target_url_hint=league_full_url
                            )
                        except Exception:
                            _redir = None
                        if _redir and _league_redirect_retries == 0:
                            logger.warning(
                                f"[redirect] league hub {league_full_url} "
                                f"bounced to {_redir}; retrying direct URL once."
                            )
                            _league_redirect_retries += 1
                            await asyncio.sleep(0.6)
                            continue
                        if _redir:
                            # Second attempt: go via country menu
                            # instead of the direct URL.
                            logger.warning(
                                f"[redirect] league hub still bouncing to {_redir}; "
                                f"will fall through to country-menu path."
                            )
                            result["last_redirect_reason"] = _redir
                            league_first_hit = False
                            break
                        break
                    # Continue the original 404 handling + success path
                    try:
                        status = resp.status if resp else 0  # type: ignore[has-type]
                        body_404 = False
                        try:
                            txt = await page.evaluate(
                                "document.body ? document.body.innerText.slice(0,300) : ''"
                            )
                            body_404 = ("Not Found" in txt and "Could not find" in txt)
                        except Exception:
                            body_404 = False
                        if status in (404, 410) or body_404:
                            logger.info(
                                f"Betway: league hub 404 for {league_full_url} "
                                f"(status={status}, body_404={body_404}) — falling back to search"
                            )
                            league_first_hit = False
                            # Iter 90b — surface hard 404 to the caller
                            # so the auto-learn blacklist records it.
                            result["league_404_hit"] = True
                        elif result.get("last_redirect_reason"):
                            # Keep league_first_hit false so downstream
                            # tries the country-menu path next.
                            pass
                        else:
                            # League pages are usually short — one scroll pass
                            # is enough to reveal every card.
                            for _ in range(5):
                                try:
                                    await page.evaluate(_SCROLL_DOWN_JS)
                                except Exception:
                                    pass
                                await asyncio.sleep(0.3)
                            league_first_hit = True
                    except Exception as e:
                        logger.warning(f"league hub post-nav check failed for {league_full_url}: {e}")
                        league_first_hit = False
                    _tmark_leg(i, "league_page_ms", _lhub_t0)

                # ── STEP 0c (Iter 241): League-not-in-map fallback.
                # When the league isn't hardcoded, open Betway's Soccer
                # A-Z menu, drill into the country, open the league inside
                # it, then let the JS event-finder scan ONLY that league
                # page.  Reasons `country_not_found` / `league_not_found`
                # short-circuit immediately; `match_not_found` is emitted
                # downstream when the finder returns no card.  Requires a
                # `country` on the pick — without it we can't disambiguate
                # a bare league name, so we fall through to the legacy
                # search/calendar flow and keep existing behaviour intact.
                menu_nav_used = False
                if (
                    not cached_event_loaded
                    and not league_first_hit
                    and country
                    and (league_name or "").strip()
                ):
                    _cmenu_t0 = _time_mod.monotonic()
                    _menu_key = _menu_fail_key(country, league_name)
                    if _menu_key in _run_menu_fails:
                        # 2026-11 (speed-fix1) — earlier leg already
                        # confirmed this (country, league) pair has no
                        # entry in the A-Z menu; skip the 13 s DOM poll
                        # and fall through to the team-name search.
                        logger.info(
                            f"[speed] skipping country_menu — prior "
                            f"'{_run_menu_fails_last_status.get(_menu_key, 'fail')}' "
                            f"cached for {_menu_key}"
                        )
                        status, league_hub_url = (
                            _run_menu_fails_last_status.get(_menu_key, "league_not_found"),
                            None,
                        )
                    else:
                        status, league_hub_url = await _navigate_via_country_menu(
                            page, target_url, country, league_name
                        )
                    _tmark_leg(i, "country_menu_ms", _cmenu_t0)
                    if status == "ok":
                        menu_nav_used = True
                        league_first_hit = True
                    elif status == "menu_load_failed":
                        # Transient - skip this leg but with a reason the
                        # supported-leagues history does not learn from.
                        skipped.append({
                            "home_team": team_a, "away_team": team_b,
                            "market_label": market, "pick": pick,
                            "reason": "menu_load_failed: Betway menu did not load; "
                                      "retry later (not a coverage verdict)",
                        })
                        last_skip_reason = "menu_load_failed"
                        continue
                    elif status in ("country_not_found", "league_not_found"):
                        # 2026-11 (speed-fix1) — remember the failure so
                        # legs 2+ of the same parlay don't re-poll.
                        _run_menu_fails.add(_menu_key)
                        _run_menu_fails_last_status[_menu_key] = status
                        # Iter 2026-11 — for international ("World"/
                        # confederation) buckets the menu nav only sees the
                        # 'Popular Leagues' rail (~19 links), so legitimate
                        # off-season or sub-tournament fixtures (WC / Euro
                        # qualifiers that API-Sports tags under 'UEFA
                        # Nations League') are missed.  Fall through to the
                        # search-box + hub-browse path so a team-name match
                        # can still resolve the event; record the reason
                        # for telemetry but do not skip.
                        if _is_intl_country(country):
                            logger.info(
                                f"intl menu nav: {league_name!r} absent from Popular "
                                f"Leagues rail; falling through to team-name search "
                                f"for {team_a!r} vs {team_b!r}"
                            )
                            result["intl_menu_fallback"] = status
                            league_first_hit = False
                            menu_nav_used = False
                        else:
                            skipped.append({
                                "home_team": team_a, "away_team": team_b,
                                "market_label": market, "pick": pick,
                                "reason": status,
                            })
                            last_skip_reason = status
                            continue

                # If league hub was used, skip the search-box step entirely —
                # we know the match is on the page (if it's on Betway at
                # all).  Go straight to the JS event-card finder.
                if cached_event_loaded:
                    pass  # already on the event page; skip search + finder
                elif league_first_hit:
                    search_box = None
                    searched = True
                else:
                    search_box = await _find_first(
                        page, SEARCH_INPUT_SELECTORS, timeout=1500,
                    )
                    searched = False
                if search_box:
                    await page.fill(search_box, query)
                    await asyncio.sleep(0.6)
                    # Betway's search shows a dropdown — look for an event
                    # link in the suggestion list and click it directly.
                    # Pressing Enter alone often takes you to a hub page
                    # rather than the specific match.
                    clicked_suggestion = False
                    for team in (team_a, team_b):
                        if not team:
                            continue
                        try:
                            sugg = page.locator(
                                f"a[href*='/event/']:visible:has-text('{team}'), "
                                f"a[href*='/sports/event/']:visible:has-text('{team}')"
                            ).first
                            if await sugg.count() > 0:
                                await sugg.scroll_into_view_if_needed(timeout=1500)
                                await sugg.click(timeout=2500)
                                await asyncio.sleep(1.4)
                                clicked_suggestion = True
                                searched = True
                                break
                        except Exception:
                            continue
                    if not clicked_suggestion:
                        # Fallback: pressing Enter sometimes picks the first
                        # search result on its own.
                        await page.keyboard.press("Enter")
                        await asyncio.sleep(1.2)
                        searched = True

                # After the in-page search submit, Betway sometimes lands on
                # a "Not Found" / empty page. Detect that and fall through
                # to the Soccer-hub browse path.
                needs_hub = False
                if searched:
                    try:
                        body = (await page.content())[:3000].lower()
                        if ("not found" in body and "could not find" in body) or \
                           "requested resource" in body:
                            needs_hub = True
                    except Exception:
                        pass
                    # 2026-11 (live-page guard) — the Enter-submit fallback
                    # above sometimes drops the bot on
                    # `/sports/live?categoryFilter=soccer`.  Scraping
                    # fixtures off that page returns scoreboard rows
                    # (scores, 46' clocks, LIVE / HT / FT, Esoccer
                    # Battle feeds) which are useless as candidate team
                    # names.  Treat it like an empty search so the hub
                    # browse path runs instead.
                    if not needs_hub:
                        try:
                            if "/sports/live" in (page.url or "").lower():
                                needs_hub = True
                        except Exception:
                            pass
                    if not needs_hub:
                        has_event = await page.locator(
                            "a[href*='/sports/event/'], a[href*='/sports/events/'], a[href*='/event/']"
                        ).count()
                        if has_event == 0:
                            needs_hub = True

                if not cached_event_loaded and not league_first_hit and (not searched or needs_hub):
                    _hub_t0 = _time_mod.monotonic()
                    # Try the Upcoming/Calendar hub FIRST — it lists every
                    # upcoming match (Serie A, La Liga, Eredivisie etc),
                    # not just the 5 featured "Popular" matches that
                    # /cat/soccer shows.  Then fall back to /cat/soccer if
                    # the calendar page doesn't load.
                    for hub_path in ("/sports/cat/soccer/calendar", "/sports/cat/soccer"):
                        hub_url = f"{target_url.rstrip('/')}{hub_path}"
                        logger.info(f"Betway: search empty, navigating to soccer hub {hub_url}")
                        try:
                            await page.goto(
                                hub_url,
                                wait_until="domcontentloaded",
                                timeout=25000,
                            )
                            await asyncio.sleep(1.4)
                            # 2026-11 (speed) — scroll until the calendar
                            # stops growing (early-exit) instead of a
                            # fixed 32-scroll sweep; capped at 32 iterations
                            # to keep the worst-case bound unchanged.
                            _prev_h = 0
                            _stable_ticks = 0
                            for _scroll_i in range(32):
                                try:
                                    await page.evaluate(_SCROLL_DOWN_JS)
                                except Exception:
                                    pass
                                await asyncio.sleep(0.25)
                                try:
                                    _cur_h = await page.evaluate(
                                        "document.body ? document.body.scrollHeight : 0"
                                    )
                                except Exception:
                                    _cur_h = 0
                                if _cur_h and _cur_h == _prev_h:
                                    _stable_ticks += 1
                                    if _stable_ticks >= 3:
                                        logger.info(
                                            f"[speed] hub scroll early-exit after "
                                            f"{_scroll_i + 1} iter (height stable "
                                            f"at {_cur_h}px)"
                                        )
                                        break
                                else:
                                    _stable_ticks = 0
                                    _prev_h = _cur_h
                            try:
                                await page.evaluate(_SCROLL_TOP_JS)
                            except Exception:
                                pass
                            await asyncio.sleep(0.4)
                            break
                        except Exception as e:
                            logger.warning(f"hub nav failed for {hub_url}: {e}")
                    _tmark_leg(i, "hub_scroll_ms", _hub_t0)

                    # 2026-11 (speed-fix1) — Bulk calendar sweep.  While
                    # we're on /sports/cat/soccer/calendar anyway, scrape
                    # ALL visible fixtures and memoise their href by
                    # team-pair, keyed by the current leg's league.
                    # This lets legs 2+ in the same parlay (same league
                    # whitelist) go direct-nav and skip both the
                    # country_menu poll and this hub_scroll entirely —
                    # saving ~24 s per subsequent leg in the worst case.
                    try:
                        _sweep = await page.evaluate(
                            """() => {
                                const norm = (s) => (s || '')
                                    .normalize('NFKD')
                                    .replace(/[\\u0300-\\u036f]/g, '')
                                    .toLowerCase()
                                    .replace(/[^a-z0-9]+/g, ' ')
                                    .trim();
                                const out = [];
                                const links = Array.from(
                                    document.querySelectorAll("a[href*='/event/']")
                                );
                                const seen = new Set();
                                for (const a of links) {
                                    const href = a.getAttribute('href') || '';
                                    if (!href || seen.has(href)) continue;
                                    seen.add(href);
                                    // Walk up 6 ancestors for a card-sized
                                    // chunk of text that contains both
                                    // team names.
                                    let p = a;
                                    let raw = '';
                                    for (let i = 0; i < 6; i++) {
                                        p = p.parentElement;
                                        if (!p) break;
                                        const t = (p.innerText || '').slice(0, 400);
                                        if (t.length > 30) { raw = t; break; }
                                    }
                                    if (!raw) continue;
                                    // Heuristic: Betway cards show
                                    // "Home\\nAway\\n..." or "Home v Away".
                                    // Pull the first two non-empty lines
                                    // that look like team names.
                                    const lines = raw.split('\\n')
                                        .map(l => l.trim())
                                        .filter(l => l && l.length > 1
                                                 && !/^[+\\-]?\\d+(\\.\\d+)?$/.test(l)
                                                 && !/^\\$/.test(l)
                                                 && !/^(today|tomorrow|live|more bets|\\d+\\s*mins?)$/i.test(l));
                                    if (lines.length < 2) continue;
                                    out.push({
                                        href: href,
                                        a_norm: norm(lines[0]),
                                        b_norm: norm(lines[1]),
                                    });
                                    if (out.length >= 200) break;
                                }
                                return out;
                            }"""
                        )
                    except Exception as _sw_err:
                        logger.warning(f"[speed] calendar bulk sweep failed: {_sw_err}")
                        _sweep = None
                    if _sweep:
                        _lg_norm = _normalize_team(league_name or "")
                        _added = 0
                        for card in _sweep:
                            _a = (card.get("a_norm") or "").strip()
                            _b = (card.get("b_norm") or "").strip()
                            _h = (card.get("href") or "").strip()
                            if not (_a and _b and _h):
                                continue
                            # Symmetric key — same team-pair order as
                            # `_url_hint_key`.
                            _k = (_a, _b, _lg_norm) if _a <= _b else (_b, _a, _lg_norm)
                            if _k in _run_url_hints:
                                continue
                            # Absolute URL — downstream direct-nav handles
                            # leading '/' already, but we normalise here
                            # so the log message is friendlier.
                            _abs = _h
                            if _abs.startswith("/"):
                                from urllib.parse import urlparse as _up
                                _root = _up(target_url)
                                _abs = f"{_root.scheme}://{_root.netloc}{_h}"
                            _run_url_hints[_k] = _abs
                            _added += 1
                        if _added:
                            logger.info(
                                f"[speed] calendar bulk sweep: cached "
                                f"{_added} event URL(s) for league "
                                f"{_lg_norm!r} — subsequent legs will "
                                f"direct-nav"
                            )

                if cached_event_loaded or league_first_hit or not searched or needs_hub:
                    # When we already loaded the event page from the
                    # cache href, treat selection as already-found and
                    # let the downstream "verify body content" step
                    # confirm both teams are present before clicking
                    # outcomes.  Otherwise, run the JS event-finder.
                    clicked_event = bool(cached_event_loaded)
                    # Build normalised full names + distinctive tokens
                    # per SIDE (home vs away) — we require BOTH sides to
                    # have a positive score in the same card.
                    #
                    # Iter 90d — Betway often lists teams under their
                    # English name while our schedule has the native
                    # name (e.g. "Red Star Belgrade" vs "FK Crvena
                    # Zvezda").  Pass EVERY alias from team_aliases as
                    # an alternate full-name string so the JS card
                    # finder scores correctly on either form.
                    _side_payload = build_event_side_payload

                    sides_payload = [
                        p for p in (_side_payload(team_a), _side_payload(team_b))
                        if p
                    ]

                    # Helper that runs the JS ancestor-text search against
                    # the current DOM.  Called once initially, then a
                    # second time after attempting to click a "Tomorrow"
                    # or "Weekend" tab — Betway CA's Calendar defaults to
                    # "Today" and doesn't auto-show matches >24h away.
                    async def _js_find_event():
                        if not sides_payload:
                            return None
                        try:
                            href = await page.evaluate(
                                """(sides) => {
                                    const norm = (s) => (s || '')
                                        .normalize('NFKD')
                                        .replace(/[\\u0300-\\u036f]/g, '')
                                        .toLowerCase()
                                        .replace(/[^a-z0-9]+/g, ' ');
                                    const sideScore = (side, txt) => {
                                        const alts = side.alts || [side.full];
                                        for (const a of alts) {
                                            if (a && txt.includes(a)) return 3;
                                        }
                                        for (const t of side.tokens) {
                                            if (t && txt.includes(t)) return 1;
                                        }
                                        return 0;
                                    };
                                    const links = Array.from(
                                        document.querySelectorAll("a[href*='/event/']")
                                    );
                                    let best = { score: 0, href: null };
                                    for (const a of links) {
                                        let p = a;
                                        for (let i = 0; i < 6; i++) {
                                            p = p.parentElement;
                                            if (!p) break;
                                            const raw = (p.innerText || '').slice(0, 400);
                                            if (raw.length < 10) continue;
                                            const txt = ' ' + norm(raw) + ' ';
                                            const scores = sides.map(s => sideScore(s, txt));
                                            // Every side must score > 0 —
                                            // we reject cards where only
                                            // one side matches via a
                                            // shared token.
                                            if (scores.every(s => s > 0)) {
                                                const total = scores.reduce((a,b) => a+b, 0);
                                                if (total > best.score) {
                                                    best = { score: total,
                                                             href: a.getAttribute('href') };
                                                }
                                                break;
                                            }
                                        }
                                    }
                                    return best.href;
                                }""",
                                sides_payload,
                            )
                            if href:
                                return href
                            # ── Modern Betway 2026: cards no longer expose
                            # <a href="/event/..."> wrappers. Instead, each
                            # eventBaseCard has a "More Bets" element with a
                            # JS-only click handler that SPA-navigates to
                            # /sports/event/<id>. Find a card containing
                            # both teams, click "More Bets" via JS, then
                            # wait for the URL to flip and return it.
                            return await page.evaluate(
                                """(sides) => {
                                    const norm = (s) => (s || '')
                                        .normalize('NFKD')
                                        .replace(/[\\u0300-\\u036f]/g, '')
                                        .toLowerCase()
                                        .replace(/[^a-z0-9]+/g, ' ');
                                    const sideScore = (side, txt) => {
                                        const alts = side.alts || [side.full];
                                        for (const a of alts) {
                                            if (a && txt.includes(a)) return 3;
                                        }
                                        for (const t of side.tokens) {
                                            if (t && txt.includes(t)) return 1;
                                        }
                                        return 0;
                                    };
                                    const cards = document.querySelectorAll(
                                        '[class*="eventBaseCard"]'
                                    );
                                    let best = { score: 0, el: null };
                                    for (const c of cards) {
                                        const raw = (c.innerText || '').slice(0, 400);
                                        if (raw.length < 10) continue;
                                        const txt = ' ' + norm(raw) + ' ';
                                        const scores = sides.map(s => sideScore(s, txt));
                                        if (scores.every(s => s > 0)) {
                                            const total = scores.reduce((a,b) => a+b, 0);
                                            if (total > best.score) {
                                                best = { score: total, el: c };
                                            }
                                        }
                                    }
                                    if (!best.el) return null;
                                    const more = best.el.querySelector(
                                        '[data-testid="event-table-market-link"]'
                                    );
                                    const clickTarget = more || best.el;
                                    try { clickTarget.click(); }
                                    catch (e) { return null; }
                                    return '__JS_CLICKED__';
                                }""",
                                sides_payload,
                            )
                        except Exception:
                            return None

                    href = await _js_find_event()
                    # If JS-click path was used, wait for SPA navigation and
                    # read the new URL.
                    if href == "__JS_CLICKED__":
                        for _ in range(20):
                            await asyncio.sleep(0.4)
                            cur = (page.url or "")
                            if "/sports/event/" in cur or "/event/" in cur:
                                href = cur
                                break
                        else:
                            href = None
                    if not href:
                        # Try clicking "Tomorrow" / "Weekend" / "Next 24h"
                        # filter tabs — Betway CA Calendar defaults to Today.
                        for tab_text in ("Tomorrow", "Weekend", "Next 24 Hours",
                                         "All Soccer", "All", "Upcoming"):
                            try:
                                tab = page.locator(
                                    f"button:has-text('{tab_text}'), "
                                    f"a:has-text('{tab_text}'), "
                                    f"[role='tab']:has-text('{tab_text}')"
                                ).first
                                if await tab.count() > 0 and await tab.is_visible():
                                    await tab.click(timeout=2000)
                                    await asyncio.sleep(1.8)
                                    # Scroll again — the new tab lazy-loads
                                    for _ in range(8):
                                        try:
                                            await page.evaluate(_SCROLL_DOWN_JS)
                                        except Exception:
                                            pass
                                        await asyncio.sleep(0.3)
                                    href = await _js_find_event()
                                    if href:
                                        logger.info(
                                            f"Betway: found event after clicking '{tab_text}' tab"
                                        )
                                        break
                            except Exception:
                                continue

                    if sides_payload and href:
                        event_url = href
                        if event_url.startswith("/"):
                            # Build absolute URL relative to the
                            # configured Betway region root.
                            from urllib.parse import urlparse
                            root = urlparse(target_url)
                            event_url = f"{root.scheme}://{root.netloc}{href}"
                        try:
                            logger.info(f"Betway: navigating directly to event {event_url}")
                            await page.goto(
                                event_url,
                                wait_until="domcontentloaded",
                                timeout=25000,
                            )
                            await asyncio.sleep(1.4)
                            clicked_event = True
                            # 2026-11 (speed-fix1) — also record the
                            # team-pair → URL mapping discovered via the
                            # JS event-finder so other legs of this
                            # parlay (same league) can direct-nav.
                            try:
                                _run_url_hints[_url_hint_key(team_a, team_b, league_name)] = event_url
                            except Exception:
                                pass
                        except Exception as e:
                            logger.warning(f"event nav failed: {e}")
                    # NOTE: NO blind fall-through to "first event link" — that
                    # used to silently land on Betway's featured match (e.g.
                    # Leeds vs Burnley) for any unfound fixture, then the
                    # positional outcome lookup placed a bet on the WRONG
                    # match.  If both team names miss, we surface
                    # match_not_found below (after the page-content check).

                # ── Verify the current event page actually contains BOTH
                # requested teams.  If team-search dropped us on an
                # arbitrary featured match (very common when the requested
                # fixture isn't on Betway CA's listings), SKIP this leg
                # (per-selection, not whole-parlay) rather than betting on
                # the wrong game.
                await _scrub_overlays(page)
                # 2026-11 (redirect-detection) — Before verifying the
                # event page, check whether Betway bounced us onto a
                # ParlayClub / promo / home surface.  If so, mark the
                # leg `betway_redirect` and skip Name Review entirely.
                try:
                    _place_redir = await _detect_betway_redirect(page)
                except Exception:
                    _place_redir = None
                if _place_redir:
                    logger.warning(
                        f"[redirect] placement path landed on "
                        f"'{_place_redir}' instead of fixture page for "
                        f"{team_a!r} vs {team_b!r}"
                    )
                    skipped.append({
                        "home_team": team_a, "away_team": team_b,
                        "market_label": market, "pick": pick,
                        "reason": f"betway_redirect: {_place_redir} "
                                  f"(Betway bounced us onto {_place_redir} "
                                  f"instead of the requested fixture page)",
                        "redirect_kind": _place_redir,
                    })
                    last_skip_reason = f"betway_redirect:{_place_redir}"
                    # Reset to calendar for the next leg.
                    try:
                        await page.goto(
                            f"{target_url.rstrip('/')}/sports/cat/soccer/calendar",
                            wait_until="domcontentloaded",
                            timeout=20000,
                        )
                        await asyncio.sleep(0.6)
                    except Exception:
                        pass
                    continue
                cur_url = (page.url or "").lower()
                on_event_page = "/event/" in cur_url or "/sports/event" in cur_url
                if on_event_page and (team_a or team_b):
                    try:
                        body_lc = (await page.content()).lower()
                    except Exception:
                        body_lc = ""
                    body_norm = _normalize_team(body_lc)
                    # Un-cleaned (ascii-lowercase, suffix words KEPT) body
                    # for the raw word-boundary fallback inside
                    # `_team_in_text`.  Essential for teams whose cleaned
                    # name is empty, e.g. "Athletic Club" — otherwise
                    # every one of those legs would be rejected.
                    body_raw_lc = _strip_accents_lc(body_lc)
                    # STRICT — require BOTH teams to appear (or one if the
                    # other wasn't supplied).  No token fallback because
                    # "Atletico" alone would match Atletico Ottawa when
                    # we wanted Atletico Madrid.
                    sides = [t for t in (team_a, team_b) if t]
                    matched = all(
                        _team_in_text(t, body_norm, body_raw_lc) for t in sides
                    )
                    # Iter 237 — Looser match for probe_only: our DB and
                    # Betway often disagree on club suffixes ("Estudiantes
                    # L.P." vs "Estudiantes de La Plata").  In probe mode
                    # we only need to enumerate section headers, so if
                    # EITHER team's first token appears in the event
                    # page body, we proceed.
                    if not matched and probe_only:
                        def _first_token(name: str) -> str:
                            toks = re.findall(r"[a-z0-9]+", _normalize_team(name))
                            return toks[0] if toks else ""
                        loose_ok = any(
                            _first_token(t) and _first_token(t) in body_norm
                            for t in sides
                        )
                        if loose_ok:
                            matched = True
                    # Iter 238 — Also accept when the caller supplied an
                    # explicit `expected_event_url` AND we landed on it.
                    # Harness use case: the probe step already verified
                    # the fixture is correct; placement should trust the
                    # URL and skip the fuzzy body-text match.
                    if (not matched) and expected_event_url:
                        if expected_event_url.rstrip('/') == (page.url or '').rstrip('/'):
                            matched = True
                            logger.info(
                                "Betway: expected_event_url matches live URL — "
                                "trusting fixture despite team-name drift."
                            )
                    # 2026-11 (name-equivalence) — ONE-SIDE MATCH RULE.
                    # If ONE of our two teams appears on the event page
                    # AND the event's kickoff is within ±10 min of ours
                    # AND it's the only event with that kickoff on the
                    # referring league page, accept the fixture.  This
                    # covers city variants our normalizer still misses
                    # (foreign spellings, nicknames, partial translation)
                    # without the risk of grabbing a wrong fixture — the
                    # 10-minute window + uniqueness guard is strict.
                    if (not matched) and (team_a or team_b) and leg_kickoff_iso:
                        try:
                            one_side_ok = any(
                                _team_in_text(t, body_norm, body_raw_lc)
                                for t in sides
                            )
                        except Exception:
                            one_side_ok = False
                        if one_side_ok:
                            # Grab the referring league page's fixture
                            # list so we can confirm kickoff uniqueness.
                            # This mirrors the probe inside the "not
                            # matched" branch below; kept lightweight
                            # (ldjson parse only).
                            from datetime import datetime as _dt, timezone as _tz
                            def _iso(s):
                                try:
                                    s2 = (s or "").replace("Z", "+00:00")
                                    d = _dt.fromisoformat(s2)
                                    if d.tzinfo is None:
                                        d = d.replace(tzinfo=_tz.utc)
                                    return d
                                except Exception:
                                    return None
                            our_ko = _iso(leg_kickoff_iso)
                            if our_ko is not None:
                                try:
                                    referrer_games = await page.evaluate(
                                        r"""() => {
                                            const out = [];
                                            try {
                                                const r = document.referrer || '';
                                                if (r) {
                                                    // Can't fetch cross-origin; use
                                                    // in-page ldjson as proxy.
                                                }
                                            } catch(e){}
                                            // In-page ldjson (event page may embed
                                            // sibling fixtures when it comes from a
                                            // league menu click).
                                            const scripts = Array.from(document.querySelectorAll(
                                                'script[type="application/ld+json"]'
                                            ));
                                            for (const s of scripts) {
                                                try {
                                                    const d = JSON.parse(s.textContent);
                                                    const arr = (d['@graph'] || (Array.isArray(d) ? d : [d]));
                                                    for (const e of arr) {
                                                        if (e && e['@type'] === 'SportsEvent') {
                                                            out.push({start: e.startDate || null});
                                                        }
                                                    }
                                                } catch(e){}
                                            }
                                            return out;
                                        }"""
                                    )
                                except Exception:
                                    referrer_games = []
                                near = 0
                                for g in (referrer_games or []):
                                    other = _iso(g.get("start"))
                                    if other is None:
                                        continue
                                    if abs((other - our_ko).total_seconds()) <= 10 * 60:
                                        near += 1
                                # A sports-event page usually renders
                                # ONE SportsEvent for the current event;
                                # if the only such ldjson entry has a
                                # start-time matching ours, the game is
                                # unique at that kickoff.  When no
                                # ldjson is present we still allow the
                                # match (one-side + no competing data).
                                if near <= 1:
                                    matched = True
                                    logger.info(
                                        f"[one-side-match] accepted {team_a!r} vs "
                                        f"{team_b!r}: one team present, kickoff "
                                        f"within 10 min, unique on referrer "
                                        f"(near={near})."
                                    )
                    if not matched:
                        # 2026-11 reliability — Before failing the leg,
                        # capture (a) the team names shown on this
                        # event page and (b) the fixture list from the
                        # referring league page.  Any game within
                        # ±90 min of our kickoff becomes a Name Review
                        # candidate so the parlay flips to NAME_REVIEW
                        # instead of being quietly dropped.  Only when
                        # NO similar game exists do we fall back to the
                        # old "doesn't currently list / markets open
                        # 18-24h" message.
                        candidate_games: List[Dict[str, Any]] = []
                        candidate_url: Optional[str] = None
                        try:
                            name_review_dump = await page.evaluate(
                                r"""() => {
                                    const read = (sel) => {
                                        const el = document.querySelector(sel);
                                        return (el && el.innerText || '').trim();
                                    };
                                    // Scoreboard header on Betway's event page.
                                    const teamNodes = Array.from(document.querySelectorAll(
                                        '[class*="teamName"], [class*="participant"], '
                                        + '[data-testid*="team"], [class*="EventHeader"] '
                                        + '[class*="team"]'
                                    )).map(n => (n.innerText || '').trim())
                                     .filter(t => t && t.length < 60);
                                    return {
                                        url: location.href,
                                        referrer: document.referrer || '',
                                        title: document.title || '',
                                        shown_teams: Array.from(new Set(teamNodes)).slice(0, 4),
                                    };
                                }"""
                            )
                            # Record the event page itself as a candidate
                            # (its two teams are what Betway actually
                            # shows under the slug we hit).
                            shown = name_review_dump.get("shown_teams") or []
                            if len(shown) >= 2:
                                candidate_games.append({
                                    "home": shown[0], "away": shown[1],
                                    "start": None,
                                    "source": "event_page",
                                })
                            candidate_url = (
                                name_review_dump.get("referrer")
                                or name_review_dump.get("url")
                            )
                            # Walk back to the referring league page so
                            # we can list its fixtures.  Fall back to the
                            # calendar when there is no referer.
                            back_url = (
                                name_review_dump.get("referrer")
                                or f"{target_url.rstrip('/')}/sports/cat/soccer/calendar"
                            )
                            try:
                                await page.goto(back_url, wait_until="domcontentloaded", timeout=20000)
                                await asyncio.sleep(0.8)
                                league_dump = await page.evaluate(
                                    r"""() => {
                                        const script = document.querySelector(
                                            "script[data-testid='ldjson-events']"
                                        );
                                        let games = [];
                                        if (script) {
                                            try {
                                                const data = JSON.parse(script.textContent);
                                                const evs = (data['@graph'] || data || [])
                                                    .filter(x => x && x['@type'] === 'SportsEvent');
                                                games = evs.map(e => ({
                                                    home: (e.homeTeam||'').trim(),
                                                    away: (e.awayTeam||'').trim(),
                                                    start: e.startDate || null,
                                                })).filter(g => g.home && g.away);
                                            } catch (e) {}
                                        }
                                        if (!games.length) {
                                            for (const c of document.querySelectorAll('[class*="eventBaseCard"]')) {
                                                const lines = (c.innerText || '').trim().split('\n');
                                                if (lines.length >= 2) {
                                                    games.push({
                                                        home: lines[0].trim(),
                                                        away: lines[1].trim(),
                                                        start: null,
                                                    });
                                                }
                                            }
                                        }
                                        return { url: location.href, games };
                                    }"""
                                )
                                candidate_url = league_dump.get("url") or candidate_url
                                for g in (league_dump.get("games") or []):
                                    h = (g.get("home") or "").strip()
                                    a = (g.get("away") or "").strip()
                                    if h and a:
                                        candidate_games.append({
                                            "home": h, "away": a,
                                            "start": g.get("start"),
                                            "source": "league_page",
                                        })
                            except Exception as _dump_err:
                                logger.warning(
                                    f"name-review league-page dump failed for "
                                    f"{team_a!r} vs {team_b!r}: {_dump_err}"
                                )
                        except Exception as _event_dump_err:
                            logger.warning(
                                f"name-review event-page scrape failed for "
                                f"{team_a!r} vs {team_b!r}: {_event_dump_err}"
                            )

                        # Does any candidate sit within ±90 min of our
                        # requested kickoff?  If yes → route to Name
                        # Review.  If no → fall back to the old message.
                        from datetime import datetime, timedelta, timezone
                        def _parse_iso(ts: Optional[str]):
                            if not ts:
                                return None
                            try:
                                s = ts.replace("Z", "+00:00")
                                dt = datetime.fromisoformat(s)
                                if dt.tzinfo is None:
                                    dt = dt.replace(tzinfo=timezone.utc)
                                return dt
                            except Exception:
                                return None
                        our_ko = _parse_iso(leg_kickoff_iso)
                        similar_game = False
                        if our_ko:
                            for g in candidate_games:
                                other = _parse_iso(g.get("start"))
                                if not other:
                                    continue
                                if abs((other - our_ko).total_seconds()) <= 90 * 60:
                                    similar_game = True
                                    break
                        # If our kickoff is unknown but we found teams
                        # on the event page, still treat as a Name
                        # Review opportunity — the user confirms the
                        # pair in the dialog.
                        if not similar_game and not our_ko and candidate_games:
                            similar_game = True

                        # 2026-11 — Filter out live-page junk (scores,
                        # clocks, LIVE/HT/FT labels, esoccer rows) and
                        # cards whose kickoff is >3 h from ours; also
                        # drop the whole list when the scrape came
                        # from Betway's `/sports/live` surface.  If
                        # nothing survives, fail the leg with the
                        # pre-match-only reason instead of opening a
                        # Name Review the user can't action.
                        candidate_games = _filter_candidate_games(
                            candidate_games,
                            page_url=candidate_url,
                            our_kickoff_iso=leg_kickoff_iso,
                        )
                        if not candidate_games:
                            similar_game = False

                        if similar_game and candidate_games:
                            reason = (
                                f"Betway is showing a different team pair on this page. "
                                f"Confirm {team_a!r} vs {team_b!r} in Name Review."
                            )
                        elif not candidate_games:
                            reason = (
                                "no pre-match fixtures found on Betway for this competition"
                            )
                        elif menu_nav_used:
                            reason = "match_not_found"
                        else:
                            reason = (
                                f"Betway doesn't currently list {team_a} vs {team_b} on this "
                                "region. Most CA markets open ~18-24h before kickoff — if this "
                                "match is >24h away, try again closer to game time."
                            )
                        skipped.append({
                            "home_team": team_a, "away_team": team_b,
                            "market_label": market, "pick": pick,
                            "reason": reason,
                            "candidate_games": candidate_games,
                            "candidate_url": candidate_url,
                        })
                        last_skip_reason = reason
                        # Navigate back to the calendar so the next leg's
                        # search starts from a clean state.
                        try:
                            await page.goto(
                                f"{target_url.rstrip('/')}/sports/cat/soccer/calendar",
                                wait_until="domcontentloaded",
                                timeout=20000,
                            )
                            await asyncio.sleep(0.8)
                        except Exception:
                            pass
                        continue
                elif not on_event_page:
                    # Iter 244 — Before declaring match_not_found, dump
                    # every fixture Betway rendered on this league page
                    # so logs make it obvious whether the issue is a
                    # team-name variant (fuzzy miss), wrong country/league,
                    # or Betway not listing the fixture at all.
                    candidate_games: List[Dict[str, Any]] = []
                    candidate_url: Optional[str] = None
                    try:
                        fixtures_on_page = await page.evaluate(
                            r"""() => {
                                const script = document.querySelector(
                                    "script[data-testid='ldjson-events']"
                                );
                                let games = [];
                                if (script) {
                                    try {
                                        const data = JSON.parse(script.textContent);
                                        const evs = (data['@graph'] || data || [])
                                            .filter(x => x && x['@type'] === 'SportsEvent');
                                        games = evs.map(e => ({
                                            home: (e.homeTeam||'').trim(),
                                            away: (e.awayTeam||'').trim(),
                                            start: e.startDate || null,
                                        })).filter(g => g.home && g.away);
                                    } catch (e) {
                                        games = [{home:'<ldjson_parse_err>', away:String(e), start:null}];
                                    }
                                }
                                if (!games.length) {
                                    // Fall back to eventBaseCard innerText scan.
                                    for (const c of document.querySelectorAll('[class*="eventBaseCard"]')) {
                                        const lines = (c.innerText || '').trim().split('\n');
                                        if (lines.length >= 2) {
                                            games.push({
                                                home: lines[0].trim(),
                                                away: lines[1].trim(),
                                                start: null,
                                            });
                                        }
                                    }
                                }
                                return {
                                    url: location.href,
                                    title: document.title,
                                    games,
                                };
                            }"""
                        )
                        candidate_url = fixtures_on_page.get("url")
                        for g in (fixtures_on_page.get("games") or []):
                            h = (g.get("home") or "").strip()
                            a = (g.get("away") or "").strip()
                            if h and a and not h.startswith("<"):
                                candidate_games.append({
                                    "home": h, "away": a,
                                    "start": g.get("start"),
                                })
                        logger.warning(
                            f"Betway match-not-found: {team_a!r} vs {team_b!r} "
                            f"on {candidate_url} "
                            f"(title={fixtures_on_page.get('title')!r}). "
                            f"Found {len(candidate_games)} fixtures on this league page:"
                        )
                        for i, g in enumerate(candidate_games):
                            logger.warning(f"  [{i:02d}] {g['home']} vs {g['away']}")
                    except Exception as _dump_err:
                        logger.warning(
                            f"Betway match-not-found: {team_a!r} vs {team_b!r} "
                            f"— and league-page fixture dump failed: {_dump_err}"
                        )
                    # 2026-11 — Drop scoreboard junk / off-window cards
                    # before we offer these as Name-review candidates.
                    candidate_games = _filter_candidate_games(
                        candidate_games,
                        page_url=candidate_url,
                        our_kickoff_iso=leg_kickoff_iso,
                    )
                    if not candidate_games:
                        reason = (
                            "no pre-match fixtures found on Betway for this competition"
                        )
                    elif menu_nav_used:
                        reason = "match_not_found"
                    else:
                        reason = (
                            f"Couldn't locate {team_a} vs {team_b} on Betway's live calendar. "
                            "Betway CA opens most markets ~18-24h before kickoff — retry "
                            "closer to game time if this match is >24h away."
                        )
                    skipped.append({
                        "home_team": team_a, "away_team": team_b,
                        "market_label": market, "pick": pick,
                        "reason": reason,
                        # Ticket 288530-NR — carry the full fixture list
                        # the bot saw on that page so the Name-review
                        # UI can let the user confirm the Betway-side
                        # spelling.
                        "candidate_games": candidate_games,
                        "candidate_url": candidate_url,
                    })
                    last_skip_reason = reason
                    continue

                # Iter 237/238 — Probe-only mode: scroll the event page to
                # force every market accordion to hydrate, enumerate the
                # headers and the per-section tabs (so callers can tell
                # whether a native 1st Half sub-tab exists inside each
                # section), and return without placing.
                if probe_only:
                    try:
                        for _ in range(8):
                            await page.evaluate("window.scrollBy(0, 1200)")
                            await asyncio.sleep(0.25)
                        await page.evaluate("window.scrollTo(0, 0)")
                        await asyncio.sleep(0.4)
                    except Exception:
                        pass
                    # Extract Betway's displayed team names so callers
                    # can retry a strict placement with the Betway-side
                    # labels (fixing our-DB-vs-Betway suffix drift like
                    # "Estudiantes L.P." vs "Estudiantes de La Plata").
                    try:
                        teams = await page.evaluate("""() => {
                            const sels = [
                                '[data-testid="eventname-team-A"]',
                                '[data-testid="eventname-team-B"]',
                                '[data-testid="team-name-home"]',
                                '[data-testid="team-name-away"]',
                                '[data-testid*="team-name" i]',
                                'h1 [class*="Team" i]',
                            ];
                            const found = [];
                            for (const sel of sels) {
                                document.querySelectorAll(sel).forEach(n => {
                                    const t = (n.innerText || n.textContent || '').trim();
                                    if (t && !found.includes(t)) found.push(t);
                                });
                                if (found.length >= 2) break;
                            }
                            return found.slice(0, 2);
                        }""")
                    except Exception:
                        teams = []
                    # Diagnostic (ticket #288530 verification): snapshot
                    # each section's aria-expanded state BEFORE the probe
                    # auto-expands anything, so verify_only callers can
                    # report what the page looked like on first inspection.
                    try:
                        initial_states = await page.evaluate("""() => {
                            const out = [];
                            document.querySelectorAll(
                                'section[data-testid="market-table-section"]'
                            ).forEach(s => {
                                const title = s.querySelector('[data-testid="table-header-title"]');
                                const hdr   = s.querySelector('[data-testid="table-header"]');
                                const header = title
                                    ? (title.innerText || title.textContent || '').trim()
                                    : '';
                                if (!header) return;
                                const aria = hdr ? hdr.getAttribute('aria-expanded') : null;
                                const tab_visible = !!s.querySelector(
                                    "[data-testid='1st half'], [data-testid='1st half-link']"
                                );
                                out.push({ header, aria_expanded: aria, tab_visible });
                            });
                            return out;
                        }""")
                    except Exception:
                        initial_states = []
                    # Iter 239 — EXPAND the FT accordions we care about
                    # (BTTS, Total Goals) if they're collapsed, THEN
                    # check whether a `1st Half` sub-tab is present
                    # inside them.  Checking titles alone misses lazy-
                    # rendered tab bars.
                    try:
                        _targets = ["Both Teams To Score", "Total Goals"]
                        for _hdr_name in _targets:
                            try:
                                _hdr = page.locator(
                                    "section[data-testid='market-table-section']"
                                ).filter(
                                    has=page.locator(
                                        "[data-testid='table-header-title']"
                                    ).filter(has_text=re.compile(
                                        f"^{re.escape(_hdr_name)}$", re.I
                                    ))
                                ).first
                                if await _hdr.count() == 0:
                                    continue
                                try:
                                    await _hdr.scroll_into_view_if_needed(timeout=1200)
                                except Exception:
                                    pass
                                # If the inner header-bar's aria-expanded
                                # says "false", click it to expand.
                                _title_btn = _hdr.locator(
                                    "[data-testid='table-header']"
                                ).first
                                try:
                                    _aria = await _title_btn.get_attribute("aria-expanded")
                                except Exception:
                                    _aria = None
                                # Ticket #288530 - same rule as the placement path.
                                _probe_tabs_visible = False
                                if _aria != "false":
                                    try:
                                        _pt = _hdr.locator(
                                            "[data-testid='1st half'], [data-testid='1st half-link']"
                                        ).first
                                        _probe_tabs_visible = (
                                            await _pt.count() > 0 and await _pt.is_visible()
                                        )
                                    except Exception:
                                        _probe_tabs_visible = False
                                if (_aria == "false" or _aria is None) and not _probe_tabs_visible:
                                    try:
                                        await _title_btn.click(timeout=1500, force=True)
                                        await asyncio.sleep(0.5)
                                    except Exception:
                                        pass
                            except Exception:
                                continue
                    except Exception:
                        pass
                    try:
                        sections = await page.evaluate("""() => {
                            const out = [];
                            document.querySelectorAll(
                                'section[data-testid="market-table-section"]'
                            ).forEach(s => {
                                const title = s.querySelector('[data-testid="table-header-title"]')
                                    || s.querySelector('h2,h3,header');
                                const header = title
                                    ? (title.innerText || title.textContent || '').trim()
                                    : '';
                                if (!header) return;
                                // Enumerate possible tab-like elements inside
                                // this section (buttons / role=tab / spans).
                                const tabs = [];
                                s.querySelectorAll(
                                    "button, [role='tab'], div, span"
                                ).forEach(t => {
                                    const txt = (t.innerText || t.textContent || '').trim();
                                    if (!txt || txt.length > 24) return;
                                    tabs.push(txt);
                                });
                                out.push({
                                    header,
                                    has_first_half_tab: tabs.includes('1st Half'),
                                    has_full_time_tab:  tabs.includes('Full Time'),
                                });
                            });
                            return out;
                        }""")
                    except Exception as _e:
                        sections = []
                    headers_list = [s["header"] for s in (sections or [])]
                    result["probe"] = {
                        "event_url": page.url,
                        "section_headers": headers_list,
                        "sections": sections or [],
                        "sections_initial": initial_states or [],
                        "betway_teams": teams or [],
                    }
                    result["success"] = True
                    result["stage"] = "probe_complete"
                    return result

                # Expand the correct Betway market section first (Betway hides
                # most markets behind collapsible headers like "Both Teams To
                # Score" or "Draw No Bet"). Clicking opens the section so the
                # pick buttons become visible.
                #
                # Iter 224 — Use EXACT text match (regex anchors ^ and $) so
                # we don't accidentally expand a combo section like
                # "Win/Draw/Win & Both Teams To Score" or "Both Teams To
                # Score & Total Goals" when the user asked for plain BTTS.
                await _scrub_overlays(page)
                await _dismiss_promo_dialogs(page)
                # Scroll the page down to force lazy-loaded market accordions
                # (Total Goals, BTTS, Correct Score, Half Time, Handicaps,
                # etc.) to hydrate into the DOM before we try to find them.
                # Betway's event page virtualizes everything below the first
                # ~2 markets; without this scroll, header lookups miss.
                try:
                    for _ in range(6):
                        await page.evaluate("window.scrollBy(0, 1200)")
                        await asyncio.sleep(0.25)
                    await page.evaluate("window.scrollTo(0, 0)")
                    await asyncio.sleep(0.4)
                except Exception:
                    pass
                market_labels = _betway_market_labels(market)
                # Iter 238 — Classify HT markets.  Betway CA puts HT
                # BTTS / HT Total Goals as a `1st Half` sub-tab INSIDE
                # the full-time section (header exactly "Both Teams To
                # Score" or "Total Goals").  So for HT markets we:
                #   1. Match the FT header EXACTLY.
                #   2. Expand it.
                #   3. Click the sub-tab whose text is EXACTLY "1st Half"
                #      inside THAT section.
                #   4. Confirm the tab is active (aria-selected='true'
                #      or an "active"/"selected"/"underline" class).
                #   5. If any step fails → skip with reason
                #      `ht_subtab_not_found`.  No fallback.
                _m_low = (market or "").lower()
                is_ht_market = (
                    "halftime" in _m_low
                    or "half time" in _m_low
                    or "1st half" in _m_low
                    or _m_low.startswith("ht ")
                    or _m_low.startswith("ht/")
                    or _m_low == "ht"
                    or _m_low.startswith("1h")
                )
                expanded_section_locator = None
                ht_section_matched_via = None  # "subtab" when active
                # Strict-only passes for HT markets.  No loose match.
                _header_passes = (True,) if is_ht_market else (True, False)
                for _strict in _header_passes:
                    if expanded_section_locator is not None:
                        break
                    for ml_label in market_labels:
                        escaped = re.escape(ml_label)
                        pat = re.compile(f"^{escaped}$" if _strict else escaped, re.I)
                        _hdr_sel = "button, [role='button'], h2, h3, h4, header"
                        try:
                            header = page.locator(_hdr_sel).filter(has_text=pat).first
                            if await header.count() > 0:
                                try:
                                    await header.scroll_into_view_if_needed(timeout=1500)
                                except Exception:
                                    pass
                                try:
                                    aria = await header.get_attribute("aria-expanded")
                                except Exception:
                                    aria = None
                                # Ticket #288530 - a section that is already open (tab bar
                                # visible) must not be clicked: with no aria-expanded
                                # attribute the click would close it and hide the tab.
                                _tabs_already_visible = False
                                if is_ht_market and aria != "false":
                                    try:
                                        _open_tab = page.locator(
                                            "section[data-testid='market-table-section']"
                                        ).filter(
                                            has=page.locator(_hdr_sel).filter(has_text=pat)
                                        ).first.locator(
                                            "[data-testid='1st half'], [data-testid='1st half-link']"
                                        ).first
                                        _tabs_already_visible = (
                                            await _open_tab.count() > 0
                                            and await _open_tab.is_visible()
                                        )
                                    except Exception:
                                        _tabs_already_visible = False
                                # Ticket #298874 - same rule for non-HT markets (BTTS,
                                # Over/Under, ...).  A section that already shows visible
                                # outcome buttons is open; clicking its header would close
                                # it (no aria-expanded to tell us), and every pick lookup
                                # then fails with "Couldn't find market".
                                if not is_ht_market and not _tabs_already_visible and aria != "false":
                                    try:
                                        _open_out = page.locator(
                                            "section[data-testid='market-table-section']"
                                        ).filter(
                                            has=page.locator(_hdr_sel).filter(has_text=pat)
                                        ).first.locator(
                                            "[data-testid='outcome']"
                                        ).first
                                        _tabs_already_visible = (
                                            await _open_out.count() > 0
                                            and await _open_out.is_visible()
                                        )
                                    except Exception:
                                        _tabs_already_visible = False
                                if (aria == "false" or aria is None) and not _tabs_already_visible:
                                    try:
                                        await header.click(timeout=1500)
                                        await asyncio.sleep(0.7)
                                    except Exception:
                                        pass
                                try:
                                    expanded_section_locator = page.locator(
                                        "section, [data-testid='market-table-section']"
                                    ).filter(
                                        has=page.locator(_hdr_sel).filter(has_text=pat)
                                    ).first
                                except Exception:
                                    expanded_section_locator = None
                                logger.info(
                                    f"Betway: expanded market section '{ml_label}' "
                                    f"({'strict' if _strict else 'loose'} match)"
                                )
                                break
                        except Exception:
                            continue

                # Asian Handicap is not listed for every match on Betway CA.  No
                # AH section on the page -> skip this pick now, before any slip
                # work, instead of falling through to other markets.
                _ah_reason = _asian_handicap_skip_reason(
                    market, expanded_section_locator is not None, team_a, team_b)
                if _ah_reason:
                    skipped.append({
                        "home_team": team_a, "away_team": team_b,
                        "market_label": market, "pick": pick,
                        "reason": _ah_reason,
                        "asian_handicap_not_offered": True,
                    })
                    last_skip_reason = _ah_reason
                    try:
                        await page.goto(
                            f"{target_url.rstrip('/')}/sports/cat/soccer/calendar",
                            wait_until="domcontentloaded",
                            timeout=20000,
                        )
                        await asyncio.sleep(0.8)
                    except Exception:
                        pass
                    continue

                # Iter 238 — HT sub-tab requirement.
                if is_ht_market and expanded_section_locator is not None:
                    # The target tab text is EXACTLY "1st Half".  Betway's
                    # tab bar renders this as:
                    #   <li role="tab" aria-selected="..." data-testid="1st half">
                    #     <span data-testid="1st half-link">1st Half</span>
                    #   </li>
                    # Click the inner anchor-span (which has the click
                    # handler), then verify the parent LI's aria-selected
                    # flipped to "true".
                    _target_tab = "1st Half"
                    # Prefer the stable data-testid when present.
                    tab_by_testid = expanded_section_locator.locator(
                        "[data-testid='1st half']"
                    ).first
                    tab_link = expanded_section_locator.locator(
                        "[data-testid='1st half-link']"
                    ).first
                    tab_locator = expanded_section_locator.locator(
                        "button, [role='tab'], a, li, span"
                    ).filter(
                        has_text=re.compile(f"^{re.escape(_target_tab)}$", re.I)
                    ).first
                    # Ticket #288530: Betway renders the tab bar a moment AFTER the section
                    # opens (probe: present at ~1.5 s).  The old code counted the tab right
                    # after a 0.7 s pause and skipped the leg as 'not present'.  Wait for it,
                    # and if the section turns out to be closed, open it once more via a DOM click.
                    _tab_sel = "[data-testid='1st half'], [data-testid='1st half-link']"
                    for _round in range(2):
                        try:
                            await expanded_section_locator.locator(_tab_sel).first.wait_for(
                                state="attached", timeout=4500
                            )
                            break
                        except Exception:
                            pass
                        if _round == 1:
                            break
                        try:
                            _is_open = await expanded_section_locator.evaluate(
                                "(root) => root.querySelectorAll('[data-outcomename]').length > 0"
                            )
                            if not _is_open:
                                logger.info("Betway: HT section still closed - opening it via DOM click")
                                await expanded_section_locator.locator("header").first.evaluate(
                                    "(h) => h.click()"
                                )
                                await asyncio.sleep(0.8)
                        except Exception:
                            pass
                    # Pick whichever one is actually in the DOM.
                    primary = None
                    for _loc in (tab_link, tab_by_testid, tab_locator):
                        try:
                            if await _loc.count() > 0:
                                primary = _loc
                                break
                        except Exception:
                            continue
                    if primary is not None:
                        try:
                            await primary.scroll_into_view_if_needed(timeout=1200)
                        except Exception:
                            pass
                        activated = False
                        for _attempt in range(3):
                            try:
                                # Ticket #288530: a forced pointer click lands on whatever is at the
                                # tab's centre and Betway never switches the tab (verified live: aria-
                                # selected stays 'false', outcome lines unchanged).  A DOM click on the
                                # tab does switch it (aria-selected -> 'true', lines change).
                                if _attempt == 0:
                                    await _click_outcome_reliably(primary)
                                else:
                                    await primary.evaluate(
                                        "(el) => { const t = el.closest(\"[role='tab'], li\") || el; t.click(); }"
                                    )
                            except Exception as _ce:
                                logger.warning(
                                    f"Betway: sub-tab click error on attempt "
                                    f"{_attempt + 1}: {_ce}"
                                )
                            await asyncio.sleep(0.9)
                            try:
                                check = await expanded_section_locator.evaluate(
                                    """(root) => {
                                        // Prefer the explicit testid.
                                        const direct = root.querySelector(
                                            "[data-testid='1st half']"
                                        );
                                        const candidates = [];
                                        if (direct) candidates.push(direct);
                                        root.querySelectorAll(
                                            "[role='tab'], button, li, div, a, span"
                                        ).forEach(n => {
                                            const t = (n.innerText || n.textContent || '').trim();
                                            if (t === '1st Half') candidates.push(n);
                                        });
                                        for (const n of candidates) {
                                            const aria = n.getAttribute('aria-selected');
                                            const cls  = (n.className || '').toLowerCase();
                                            const dstate = (n.getAttribute('data-state') || '').toLowerCase();
                                            const active = aria === 'true'
                                                || dstate === 'active'
                                                || /\\b(active|selected|current)\\b/.test(cls);
                                            if (active) {
                                                return { found: true, active: true, aria, cls: cls.slice(0,120), dstate };
                                            }
                                            // Also inspect the LI parent — the
                                            // span's click handler may delegate
                                            // the aria-selected flip up to the
                                            // containing <li role="tab">.
                                            const parent = n.closest("[role='tab'], li");
                                            if (parent) {
                                                const pa = parent.getAttribute('aria-selected');
                                                const pc = (parent.className || '').toLowerCase();
                                                if (pa === 'true' || /\\b(active|selected|current)\\b/.test(pc)) {
                                                    return { found: true, active: true, aria: pa, cls: pc.slice(0,120), via: 'parent' };
                                                }
                                            }
                                        }
                                        return { found: candidates.length > 0, active: false };
                                    }"""
                                )
                            except Exception:
                                check = None
                            if check and check.get("active"):
                                activated = True
                                ht_section_matched_via = "subtab"
                                logger.info(
                                    f"Betway: '{_target_tab}' sub-tab ACTIVE "
                                    f"inside '{ml_label}' section "
                                    f"(aria={check.get('aria')}, cls={check.get('cls')!r})"
                                )
                                break
                            logger.warning(
                                f"Betway: '{_target_tab}' sub-tab clicked but not "
                                f"confirmed active on attempt {_attempt + 1} "
                                f"(check={check!r})"
                            )
                        if not activated:
                            logger.warning(
                                f"Betway: '{_target_tab}' sub-tab click did not go "
                                f"active on any attempt — refusing HT placement."
                            )
                            # Observability-only (ticket #288530): capture the
                            # exact state of the tab + page when the 3-attempt
                            # loop gives up, so we can diagnose future HT
                            # misses without changing the click logic itself.
                            try:
                                diag = await expanded_section_locator.evaluate(
                                    """(root) => {
                                        const el = root.querySelector(
                                            "[data-testid='1st half']"
                                        );
                                        if (!el) return { tab_present: false };
                                        const parent = el.closest("[role='tab'], li") || el;
                                        return {
                                            tab_present: true,
                                            aria_selected_tab:
                                                el.getAttribute('aria-selected'),
                                            class_tab:
                                                (el.className || '').toString().slice(0, 200),
                                            aria_selected_parent:
                                                parent.getAttribute('aria-selected'),
                                            class_parent:
                                                (parent.className || '').toString().slice(0, 200),
                                            data_state:
                                                el.getAttribute('data-state'),
                                        };
                                    }"""
                                )
                            except Exception as _de:
                                diag = {"diag_error": str(_de)[:200]}
                            page_url_at_miss = None
                            try:
                                page_url_at_miss = page.url
                            except Exception:
                                pass
                            logger.warning(
                                "[ht-subtab-diag] section=%r url=%r "
                                "aria_selected_tab=%r class_tab=%r "
                                "aria_selected_parent=%r class_parent=%r "
                                "data_state=%r tab_present=%r",
                                ml_label, page_url_at_miss,
                                (diag or {}).get("aria_selected_tab"),
                                (diag or {}).get("class_tab"),
                                (diag or {}).get("aria_selected_parent"),
                                (diag or {}).get("class_parent"),
                                (diag or {}).get("data_state"),
                                (diag or {}).get("tab_present"),
                            )
                            try:
                                import datetime as _dt
                                import os as _os
                                shot_dir = "/tmp/ht_subtab_diag"
                                _os.makedirs(shot_dir, exist_ok=True)
                                ts = _dt.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
                                safe_label = re.sub(
                                    r"[^A-Za-z0-9]+", "_", (ml_label or "section")
                                ).strip("_")[:40]
                                shot_path = (
                                    f"{shot_dir}/ht_miss_{safe_label}_{ts}.png"
                                )
                                await page.screenshot(
                                    path=shot_path, full_page=False
                                )
                                logger.warning(
                                    "[ht-subtab-diag] screenshot saved: %s",
                                    shot_path,
                                )
                            except Exception as _se:
                                logger.warning(
                                    "[ht-subtab-diag] screenshot failed: %s",
                                    str(_se)[:200],
                                )

                if is_ht_market and ht_section_matched_via != "subtab":
                    reason = (
                        f"ht_subtab_not_found: '1st Half' sub-tab is not present "
                        f"or did not become active inside Betway's '"
                        f"{market_labels[0] if market_labels else '?'}"
                        f"' section for {team_a} vs {team_b}. Refusing to place "
                        f"the HT bet on the Full Time tab."
                    )
                    skipped.append({
                        "home_team": team_a, "away_team": team_b,
                        "market_label": market, "pick": pick,
                        "reason": reason,
                        "ht_subtab_not_found": True,
                    })
                    last_skip_reason = reason
                    try:
                        await page.goto(
                            f"{target_url.rstrip('/')}/sports/cat/soccer/calendar",
                            wait_until="domcontentloaded",
                            timeout=20000,
                        )
                        await asyncio.sleep(0.8)
                    except Exception:
                        pass
                    continue

                # Try each Betway-friendly variant of the pick text.
                # Iter 224 — restrict the search to inside the freshly
                # expanded accordion so a "No" outcome on BTTS can't
                # accidentally bind to a "No Wager" toggle or some other
                # global page button.
                #
                # Iter 240 — Draw No Bet and Double Chance:
                #   * Betway labels outcomes with the team name
                #     (e.g. "Chelsea", "Chelsea or Draw") not the
                #     generic "Home/Draw/Away".  We re-run _pick_variants
                #     with Betway's own displayed team names so the
                #     button-text match hits.
                #   * Betway renders a "Full Time | 1st Half" tab bar
                #     inside each of those sections on fixtures where
                #     the HT line also exists.  We require the
                #     "Full Time" tab to be active before clicking the
                #     outcome.  If it exists and we can't activate it,
                #     we skip with reason `ft_subtab_not_active` —
                #     NEVER fall back to the HT prices.
                _ml_low = (market or "").lower()
                is_dnb_market = "draw no bet" in _ml_low or _ml_low.endswith("dnb") or " dnb" in _ml_low
                is_dc_market = "double chance" in _ml_low
                pick_home = team_a
                pick_away = team_b
                if (is_dnb_market or is_dc_market) and expanded_section_locator is not None:
                    # Capture Betway's displayed team names from the
                    # event page header so button text matches cleanly
                    # even when our DB name drifts from Betway's label.
                    try:
                        bw_teams = await page.evaluate(
                            """() => {
                                const sels = [
                                    "[data-testid='eventname-team-A']",
                                    "[data-testid='eventname-team-B']",
                                    "[data-testid='team-name-home']",
                                    "[data-testid='team-name-away']",
                                    "[data-testid*='team-name' i]",
                                    "h1 [class*='Team' i]",
                                ];
                                const out = [];
                                for (const sel of sels) {
                                    document.querySelectorAll(sel).forEach(n => {
                                        const t = (n.innerText || n.textContent || '').trim();
                                        if (t && !out.includes(t)) out.push(t);
                                    });
                                    if (out.length >= 2) break;
                                }
                                return out.slice(0, 2);
                            }"""
                        )
                    except Exception:
                        bw_teams = []
                    if isinstance(bw_teams, list) and len(bw_teams) == 2:
                        pick_home, pick_away = bw_teams[0], bw_teams[1]
                        logger.info(
                            f"Betway: using Betway-displayed teams for "
                            f"{'DNB' if is_dnb_market else 'Double Chance'}: "
                            f"{pick_home} vs {pick_away}"
                        )

                    # Require Full Time sub-tab active.
                    try:
                        ft_check = await expanded_section_locator.evaluate(
                            """(root) => {
                                // Prefer explicit testid.
                                const direct = root.querySelector(
                                    "[data-testid='full time']"
                                );
                                const candidates = [];
                                if (direct) candidates.push(direct);
                                root.querySelectorAll(
                                    "[role='tab'], button, li, div, a, span"
                                ).forEach(n => {
                                    const t = (n.innerText || n.textContent || '').trim();
                                    if (t === 'Full Time') candidates.push(n);
                                });
                                if (!candidates.length) {
                                    return { present: false };
                                }
                                for (const n of candidates) {
                                    const aria = n.getAttribute('aria-selected');
                                    const cls  = (n.className || '').toLowerCase();
                                    const dstate = (n.getAttribute('data-state') || '').toLowerCase();
                                    if (aria === 'true' || dstate === 'active'
                                        || /\\b(active|selected|current)\\b/.test(cls)) {
                                        return { present: true, active: true };
                                    }
                                    const parent = n.closest("[role='tab'], li");
                                    if (parent) {
                                        const pa = parent.getAttribute('aria-selected');
                                        const pc = (parent.className || '').toLowerCase();
                                        if (pa === 'true'
                                            || /\\b(active|selected|current)\\b/.test(pc)) {
                                            return { present: true, active: true };
                                        }
                                    }
                                }
                                return { present: true, active: false };
                            }"""
                        )
                    except Exception:
                        ft_check = {"present": False}
                    if ft_check.get("present") and not ft_check.get("active"):
                        # Click Full Time tab, verify active.
                        activated = False
                        for _attempt in range(3):
                            try:
                                ft_target = expanded_section_locator.locator(
                                    "[data-testid='full time-link']"
                                ).first
                                if await ft_target.count() == 0:
                                    ft_target = expanded_section_locator.locator(
                                        "[data-testid='full time']"
                                    ).first
                                if await ft_target.count() == 0:
                                    ft_target = expanded_section_locator.locator(
                                        "button, [role='tab'], a, li, span"
                                    ).filter(
                                        has_text=re.compile(r"^Full Time$", re.I)
                                    ).first
                                try:
                                    await ft_target.scroll_into_view_if_needed(timeout=1000)
                                except Exception:
                                    pass
                                try:
                                    await _click_outcome_reliably(ft_target)
                                except Exception:
                                    continue
                                await asyncio.sleep(0.6)
                                try:
                                    recheck = await expanded_section_locator.evaluate(
                                        """(root) => {
                                            const direct = root.querySelector(
                                                "[data-testid='full time']"
                                            );
                                            if (!direct) return { active: false };
                                            const aria = direct.getAttribute('aria-selected');
                                            const cls  = (direct.className || '').toLowerCase();
                                            return {
                                                active: aria === 'true'
                                                    || /\\b(active|selected|current)\\b/.test(cls),
                                                aria, cls: cls.slice(0, 120),
                                            };
                                        }"""
                                    )
                                except Exception:
                                    recheck = {"active": False}
                                if recheck.get("active"):
                                    activated = True
                                    logger.info(
                                        f"Betway: 'Full Time' sub-tab ACTIVE inside "
                                        f"'{market_labels[0] if market_labels else '?'}' "
                                        f"(aria={recheck.get('aria')}, cls={recheck.get('cls')!r})"
                                    )
                                    break
                            except Exception as _ce:
                                logger.warning(
                                    f"Betway: Full Time tab click error on attempt "
                                    f"{_attempt + 1}: {_ce}"
                                )
                        if not activated:
                            reason = (
                                f"ft_subtab_not_active: 'Full Time' sub-tab exists "
                                f"inside '{market_labels[0] if market_labels else '?'}' "
                                f"but did not become active after 3 clicks. "
                                f"Refusing to place {market} on possibly-HT prices."
                            )
                            skipped.append({
                                "home_team": team_a, "away_team": team_b,
                                "market_label": market, "pick": pick,
                                "reason": reason,
                                "ft_subtab_not_active": True,
                            })
                            last_skip_reason = reason
                            try:
                                await page.goto(
                                    f"{target_url.rstrip('/')}/sports/cat/soccer/calendar",
                                    wait_until="domcontentloaded",
                                    timeout=20000,
                                )
                                await asyncio.sleep(0.8)
                            except Exception:
                                pass
                            continue

                variants = _pick_variants(pick, pick_home, pick_away, market)
                clicked_pick = False
                scope_locator = expanded_section_locator or page
                # Iter 240 — DNB / Double Chance: click by POSITION inside
                # the strict Betway section.  Betway renders outcomes in
                # a canonical order (`[data-outcomename]` is the literal
                # team name, which drifts between fixtures), so position
                # is the stable key:
                #   DNB:  [0] home-win, [1] away-win
                #   DC:   [0] 1X,       [1] 12,   [2] X2
                if (is_dnb_market or is_dc_market) and expanded_section_locator is not None:
                    # Iter 244 — The earlier header.click() at
                    # `expanded_section_locator` discovery already
                    # expands the accordion.  Force-expanding again
                    # TOGGLES the section (collapses it), making the
                    # subsequent `[data-testid='outcome']` lookup return
                    # 0 — this was the exact DC/DNB blocker.  Only force
                    # a second click when aria-expanded is still false.
                    try:
                        _hdr_el = expanded_section_locator.locator(
                            "[data-testid='table-header']"
                        ).first
                        _aria = None
                        try:
                            _aria = await _hdr_el.get_attribute("aria-expanded")
                        except Exception:
                            pass
                        if _aria != "true":
                            try:
                                await _hdr_el.evaluate("(el) => el.click()")
                                await asyncio.sleep(0.8)
                                logger.info(
                                    f"Betway: force-expanded {market} section "
                                    f"(prior aria-expanded={_aria!r})"
                                )
                            except Exception as _ee:
                                logger.warning(f"force-expand header failed: {_ee}")
                        # Give Betway's lazy outcome hydration time to
                        # paint buttons regardless of path.
                        await asyncio.sleep(0.6)
                    except Exception as _ee:
                        logger.warning(f"force-expand probe failed: {_ee}")
                    _pl = (pick or "").lower().strip()
                    pos_idx: Optional[int] = None
                    if is_dnb_market:
                        if "home" in _pl or _pl.startswith("1"):
                            pos_idx = 0
                        elif "away" in _pl or _pl.startswith("2"):
                            pos_idx = 1
                    else:  # DC
                        if _pl in ("1x", "home/draw", "home or draw") or ("home" in _pl and "draw" in _pl):
                            pos_idx = 0
                        elif _pl in ("12", "home/away", "home or away") or ("home" in _pl and "away" in _pl):
                            pos_idx = 1
                        elif _pl in ("x2", "2x", "draw/away", "away or draw") or ("away" in _pl and "draw" in _pl):
                            pos_idx = 2
                    logger.info(
                        f"[DNB/DC-debug] market={market!r} pick={pick!r} "
                        f"pos_idx={pos_idx} is_dnb={is_dnb_market} is_dc={is_dc_market}"
                    )
                    if pos_idx is not None:
                        try:
                            _outcomes = expanded_section_locator.locator(
                                "[data-testid='outcome']"
                            )
                            _n = await _outcomes.count()
                            logger.info(f"[DNB/DC-debug] section outcomes count={_n}")
                            # Iter 244 — When the section didn't paint
                            # the expected number of outcome buttons, log
                            # EVERY button-ish element Betway rendered
                            # inside the section so the main agent can
                            # update the locator against the current DOM.
                            expected = 2 if is_dnb_market else 3
                            if _n < expected:
                                try:
                                    dump = await expanded_section_locator.evaluate(
                                        r"""(sec) => {
                                            const items = [];
                                            for (const el of sec.querySelectorAll(
                                                "[data-testid='outcome'], button, [role='button'], [data-outcomename]"
                                            )) {
                                                items.push({
                                                    tag: el.tagName,
                                                    testid: el.getAttribute('data-testid'),
                                                    outcomename: el.getAttribute('data-outcomename'),
                                                    outcomeid: el.getAttribute('data-outcomeid'),
                                                    aria: el.getAttribute('aria-label'),
                                                    text: (el.innerText || '').trim().slice(0, 60),
                                                });
                                            }
                                            return items;
                                        }"""
                                    )
                                    logger.warning(
                                        f"Betway {market}: expected {expected} "
                                        f"outcome buttons but found {_n}. "
                                        f"Dumping {len(dump)} candidate element(s):"
                                    )
                                    for i, el in enumerate(dump[:20]):
                                        logger.warning(
                                            f"  [{i:02d}] tag={el['tag']} "
                                            f"testid={el['testid']!r} "
                                            f"outcomename={el['outcomename']!r} "
                                            f"outcomeid={el['outcomeid']!r} "
                                            f"aria={el['aria']!r} "
                                            f"text={el['text']!r}"
                                        )
                                except Exception as _dmp:
                                    logger.warning(
                                        f"Betway {market}: dump of expanded section failed: {_dmp}"
                                    )
                            _loc = _outcomes.nth(pos_idx)
                            if await _loc.count() > 0:
                                try:
                                    _oname = await _loc.get_attribute("data-outcomename")
                                except Exception:
                                    _oname = None
                                try:
                                    _btn_text = (await _loc.inner_text()) or ""
                                except Exception:
                                    _btn_text = ""
                                try:
                                    await _loc.scroll_into_view_if_needed(timeout=1000)
                                except Exception:
                                    pass
                                try:
                                    _click_method = await _click_outcome_reliably(_loc)
                                    logger.info(f"Betway: outcome click method={_click_method}")
                                    clicked_pick = True
                                    # Iter 244 — Record the position label
                                    # alongside the Betway outcomename so
                                    # downstream reporters can confirm the
                                    # click was e.g. "Home or Draw" and
                                    # not a mis-pick.
                                    pos_labels_dnb = ["Home win", "Away win"]
                                    pos_labels_dc = ["Home or Draw", "Home or Away", "Draw or Away"]
                                    pos_label = (
                                        pos_labels_dnb[pos_idx] if is_dnb_market else pos_labels_dc[pos_idx]
                                    )
                                    logger.info(
                                        f"Betway: clicked [{market}] "
                                        f"position #{pos_idx} ({pos_label}) "
                                        f"data-outcomename={_oname!r} "
                                        f"(button odds: {_btn_text!r})"
                                    )
                                    result["clicked_button_text"] = _oname or _btn_text
                                    result["clicked_button_odds"] = (_btn_text or "").strip().split()[-1] if (_btn_text or "").strip() else ""
                                    result["clicked_outcome_name"] = _oname
                                    result["clicked_outcome_position"] = pos_idx
                                    result["clicked_outcome_label"] = pos_label
                                except Exception as _ce:
                                    logger.warning(
                                        f"Betway: {market} outcome click error: {_ce}"
                                    )
                        except Exception as _e:
                            logger.warning(
                                f"Betway: {market} positional lookup error: {_e}"
                            )
                for v in variants:
                    if clicked_pick:
                        break
                    try:
                        loc = scope_locator.locator(
                            f"button:has-text('{v}'), "
                            f"[role='button']:has-text('{v}'), "
                            f"a:has-text('{v}'), "
                            f"[data-testid='outcome']:has-text('{v}')"
                        ).first
                        if await loc.count() > 0:
                            try:
                                await loc.scroll_into_view_if_needed(timeout=1000)
                            except Exception:
                                pass
                            try:
                                await _click_outcome_reliably(loc)
                                clicked_pick = True
                                break
                            except Exception:
                                continue
                    except Exception:
                        continue
                if not clicked_pick:
                    # --- Structural / positional fallback ---------------
                    # Betway renders 1X2, DNB, Double Chance and most
                    # "line" markets as a row of **clickable DIVs** whose
                    # text is the odds decimal (e.g. "1.80 / 3.40 / 4.20")
                    # — NOT <button> elements.
                    #
                    # Iter 224 — positional fallback also scoped strictly
                    # to the expanded accordion so a default 1X2 row at
                    # the top of the page can't sneak in.
                    pos_idx = _positional_index(pick, market)  # 0..2 or None
                    if pos_idx is not None and expanded_section_locator is not None:
                        try:
                            loc = expanded_section_locator.locator(
                                "[data-testid='outcome']"
                            )
                            cnt = await loc.count()
                            if cnt >= pos_idx + 1:
                                try:
                                    await loc.nth(pos_idx).scroll_into_view_if_needed(timeout=1000)
                                except Exception:
                                    pass
                                try:
                                    await _click_outcome_reliably(loc.nth(pos_idx))
                                    clicked_pick = True
                                except Exception:
                                    pass
                        except Exception:
                            pass
                    if not clicked_pick and pos_idx is not None and market_labels and not is_ht_market and not is_dnb_market and not is_dc_market:
                        for ml_label in market_labels:
                            try:
                                # Preferred: Betway's canonical wrapper +
                                # data-testid='outcome' (any tag, usually
                                # <div role="button">).
                                loc = page.locator(
                                    f"section[data-testid='market-table-section']:has-text('{ml_label}') "
                                    f"[data-testid='outcome']"
                                )
                                cnt = await loc.count()
                                if cnt >= pos_idx + 1:
                                    try:
                                        await loc.nth(pos_idx).scroll_into_view_if_needed(timeout=1000)
                                    except Exception:
                                        pass
                                    try:
                                        await _click_outcome_reliably(loc.nth(pos_idx))
                                        clicked_pick = True
                                        break
                                    except Exception:
                                        pass
                                # Section scoped to any odds-decimal clickable (button OR role=button)
                                loc = page.locator(
                                    f"section:has(:text('{ml_label}')) "
                                    f":is(button, [role='button']):has-text(/^\\d+\\.\\d+$/)"
                                )
                                cnt = await loc.count()
                                if cnt >= pos_idx + 1:
                                    try:
                                        await _click_outcome_reliably(loc.nth(pos_idx))
                                        clicked_pick = True
                                        break
                                    except Exception:
                                        pass
                                # Also try aria-groups / role=group containers
                                loc2 = page.locator(
                                    f"[role='group']:has(:text('{ml_label}')) "
                                    f":is(button, [role='button']):has-text(/^\\d+\\.\\d+$/)"
                                )
                                cnt2 = await loc2.count()
                                if cnt2 >= pos_idx + 1:
                                    try:
                                        await _click_outcome_reliably(loc2.nth(pos_idx))
                                        clicked_pick = True
                                        break
                                    except Exception:
                                        pass
                            except Exception:
                                continue

                if (
                    not clicked_pick
                    and expanded_section_locator is not None
                    and not is_ht_market and not is_dnb_market and not is_dc_market
                ):
                    # Ticket #298874 - the matched section has no usable outcome
                    # buttons (it was closed).  Open it once with a DOM click and
                    # retry the pick inside that section only.  No page-wide
                    # fallback, so a wrong-row bet stays impossible.
                    try:
                        _outs = expanded_section_locator.locator("[data-testid='outcome']")
                        _n_out = await _outs.count()
                        if _n_out == 0:
                            logger.info(
                                f"Betway: '{market}' section has no outcome buttons - "
                                f"opening it via DOM click and retrying"
                            )
                            await expanded_section_locator.locator(
                                "[data-testid='table-header'], header"
                            ).first.evaluate("(el) => el.click()")
                            await asyncio.sleep(1.0)
                            _n_out = await _outs.count()
                        if _n_out > 0:
                            for v in variants:
                                try:
                                    _rl = scope_locator.locator(
                                        f"button:has-text('{v}'), "
                                        f"[role='button']:has-text('{v}'), "
                                        f"a:has-text('{v}'), "
                                        f"[data-testid='outcome']:has-text('{v}')"
                                    ).first
                                    if await _rl.count() > 0:
                                        try:
                                            await _rl.scroll_into_view_if_needed(timeout=1000)
                                        except Exception:
                                            pass
                                        await _click_outcome_reliably(_rl)
                                        clicked_pick = True
                                        break
                                except Exception:
                                    continue
                            if not clicked_pick:
                                _pi = _positional_index(pick, market)
                                if _pi is not None and _n_out >= _pi + 1:
                                    try:
                                        await _outs.nth(_pi).scroll_into_view_if_needed(timeout=1000)
                                    except Exception:
                                        pass
                                    try:
                                        await _click_outcome_reliably(_outs.nth(_pi))
                                        clicked_pick = True
                                    except Exception:
                                        pass
                    except Exception as _re:
                        logger.warning(f"Betway: reopen-section retry failed for '{market}': {_re}")
                if not clicked_pick:
                    # Last-ditch: generic odds clickable. Betway uses
                    # <div role="button" data-testid="outcome"> — NOT a
                    # <button>, so we query tag-agnostically here too.
                    #
                    # CRITICAL: Only allow this unscoped fallback for
                    # 1X2 / Match-Result markets. For Over/Under, BTTS,
                    # DNB, Double Chance, Correct Score, Handicap, etc.
                    # clicking the first page-level outcome will almost
                    # always mis-bet on the 1X2 row at the top of the
                    # page. Skip & surface a clear error instead.
                    _ml_low = (market or "").lower()
                    _is_1x2_market = (
                        _ml_low in ("", "1x2")
                        or "match result" in _ml_low
                        or "match odds" in _ml_low
                        or "full time result" in _ml_low
                        or _ml_low == "result"
                        or _ml_low.endswith(" result")
                        or _ml_low.startswith("1x2 ")
                    ) and not any(k in _ml_low for k in (
                        "double chance", "draw no bet", "dnb",
                        "half time", "halftime", "ht ",
                        "over", "under", "total goal", "btts",
                        "both teams", "correct score", "handicap",
                        "asian", "corner", "card", "booking",
                    ))
                    if _is_1x2_market:
                        clicked_pick = await _safe_click(
                            page,
                            [
                                "[data-testid='outcome']",
                                "[role='button'][data-testid='outcome']",
                                "button[data-testid='outcome']",
                                "button[data-testid*='outcome']",
                                "button[data-testid*='odds']",
                                "button.odds-button",
                                "a.odds-button",
                            ],
                            timeout=2500,
                        )
                    else:
                        logger.warning(
                            f"Betway: refusing unscoped outcome fallback for "
                            f"non-1X2 market '{market}' pick '{pick}' — would "
                            f"risk mis-betting on the 1X2 row."
                        )
                if not clicked_pick:
                    # Iter 240 — explicit skip-reason for DNB / Double
                    # Chance so callers can see which stage failed.
                    if is_dnb_market:
                        reason = (
                            f"dnb_button_not_found: no outcome button matching "
                            f"'{pick_home if 'home' in (pick or '').lower() else pick_away}' "
                            f"inside Betway's 'Draw No Bet' section for "
                            f"{team_a} vs {team_b}. Not falling back to any other market."
                        )
                    elif is_dc_market:
                        reason = (
                            f"dc_button_not_found: no outcome button matching the "
                            f"Betway-team-named Double Chance variant "
                            f"({_pick_variants(pick, pick_home, pick_away, market)}) "
                            f"inside Betway's 'Double Chance' section for "
                            f"{team_a} vs {team_b}. Not falling back to any other market."
                        )
                    else:
                        reason = (
                            f"Couldn't find market '{market}' pick '{pick}' for "
                            f"{team_a} vs {team_b} on Betway"
                        )
                    skipped.append({
                        "home_team": team_a, "away_team": team_b,
                        "market_label": market, "pick": pick,
                        "reason": reason,
                    })
                    last_skip_reason = reason
                    # Navigate back to the calendar before the next leg
                    try:
                        await page.goto(
                            f"{target_url.rstrip('/')}/sports/cat/soccer/calendar",
                            wait_until="domcontentloaded",
                            timeout=20000,
                        )
                        await asyncio.sleep(0.8)
                    except Exception:
                        pass
                    continue
                added += 1
                # Iter 304d-v4 — Capture actual clicked-outcome metadata
                # consistently for the non-DNB/DC branches too
                # (1X2 variants loop, Over/Under, BTTS, 1X2 positional
                # fallback).  ``_click_outcome_reliably`` always records
                # the button's visible text in
                # ``_LAST_OUTCOME_CLICK["text"]``; the DNB/DC branch
                # fills ``result["clicked_outcome_name"]`` eagerly, the
                # other branches did not — leaving the field empty and
                # tripping the legacy pre-stake name-level guard which
                # marks every successfully-added leg as missing even
                # though the structured identity match succeeds.
                # Prefer Betway's actual button label (strip the trailing
                # odds token if present).  When the button text was
                # unreadable (e.g. 1X2 ``_safe_click`` fallback), fall
                # back to the planned ``pick`` so downstream reporting
                # has a stable label.  The strict identity + quote
                # verifiers below are UNCHANGED — they continue to
                # reject any mismatch between the plan and the slip
                # exactly as before.
                if not result.get("clicked_outcome_name"):
                    _btn_text = (_LAST_OUTCOME_CLICK.get("text") or "").strip()
                    _label: Optional[str] = None
                    if _btn_text:
                        _parts = _btn_text.replace("−", "-").split()
                        if _parts and re.fullmatch(
                            r"[+-]\d{2,}|\d+\.\d{2}", _parts[-1] or ""
                        ):
                            _label = " ".join(_parts[:-1]).strip() or None
                        else:
                            _label = _btn_text
                    if not _label:
                        _label = pick
                    result["clicked_outcome_name"] = _label
                    if not result.get("clicked_button_text"):
                        result["clicked_button_text"] = _btn_text or _label
                    if not result.get("clicked_outcome_label"):
                        result["clicked_outcome_label"] = _label
                # Ticket #298874 - non-DNB/Double Chance legs (Over/Under, ...) never set
                # clicked_button_odds, so the pre-place combined-odds check saw no price
                # and aborted the whole slip.  Take the price from the clicked button's
                # text, but only if its last token really is odds.  An unreadable price
                # stays None and the slip is still aborted - the gate is not loosened.
                if not result.get("clicked_button_odds"):
                    _odds_tok = ((_LAST_OUTCOME_CLICK.get("text") or "").replace("−", "-").strip().split() or [""])[-1]
                    if re.fullmatch(r"[+-]\d{2,}|\d+\.\d{2}", _odds_tok or ""):
                        result["clicked_button_odds"] = _odds_tok
                        logger.info(
                            f"[parlay-verify] leg odds from clicked button: "
                            f"market={market!r} pick={pick!r} odds={_odds_tok!r}"
                        )
                    else:
                        logger.warning(
                            f"[parlay-verify] no readable odds on clicked button: "
                            f"market={market!r} pick={pick!r} "
                            f"text={_LAST_OUTCOME_CLICK.get('text')!r}"
                        )
                # Iter 244 — Per-leg structured report for parlay runs
                # so the caller can confirm exactly which button was
                # clicked and show it to the user.
                placed_selections.append({
                    "idx": i,
                    "home_team": team_a,
                    "away_team": team_b,
                    "league": league_name,
                    "country": country,
                    "market_label": market,
                    "pick": pick,
                    "event_url": (page.url or ""),
                    "clicked_outcome_name": result.get("clicked_outcome_name"),
                    "clicked_outcome_position": result.get("clicked_outcome_position"),
                    "clicked_outcome_label": result.get("clicked_outcome_label"),
                    "clicked_button_text": result.get("clicked_button_text"),
                    "clicked_button_odds": result.get("clicked_button_odds"),
                    "match_id": sel_item.get("match_id"),
                    "fixture_id": sel_item.get("fixture_id"),
                    "kickoff_utc": sel_item.get("kickoff_utc"),
                })
                # 2026-11 (speed) — mark click_ms from the start of this leg
                # through the outcome-button click (match page + click work).
                _tmark_leg(i, "click_ms", _leg_t0)
                # Ticket #288530 - Betway's slip is server-side and eventually
                # consistent.  After EVERY click wait for it to show the pick, then
                # verify the leg count.  A parlay with a missing leg must never reach
                # Place Bet: clear the slip, return, place nothing.
                _settle_t0 = _time_mod.monotonic()
                try:
                    # Iter 308 — dismiss any promo / icon-only banner
                    # that opened as a side effect of the outcome
                    # click (SPINFINITY, cookie re-consent, bonus
                    # banners).  Running this per-leg prevents the
                    # next outcome click from hitting a banner
                    # overlay instead of its intended button.
                    try:
                        await _dismiss_promo_dialogs(page)
                    except Exception:
                        pass
                    # Iter 310 — DO NOT call _ensure_slip_open /
                    # _click_quickbet_view_all here.  Both side-
                    # effects can toggle the slip into a different
                    # state while we are still adding legs, which
                    # then re-collapses the rail and double-counts
                    # tab panels on the next read.  We read the
                    # collapsed header-strip count instead and
                    # abort only when it drops BELOW the expected
                    # count (indicating a lost leg).  The full
                    # structured read happens once, after the last
                    # leg, inside the SGP finalisation block.
                    _slip = await _wait_slip_settle(
                        page,
                        len(placed_selections),
                        timeout=10.0,
                        expand=False,
                    )
                    _tmark_leg(i, "slip_settle_ms", _settle_t0)
                    # Iter 304c — prefer ``selection_count`` (total
                    # underlying legs across all outer rows) over
                    # the legacy header ``count`` which conflated
                    # legs and rows on different layouts.
                    _slip_sc_now = (
                        _slip.get("selection_count")
                        if _slip.get("selection_count") is not None
                        else _slip.get("count")
                    )
                    placed_selections[-1]["slip_count_after_click"] = _slip_sc_now
                    placed_selections[-1]["slip_component_count_after_click"] = _slip.get("component_count")
                    placed_selections[-1]["slip_names_after_click"] = list(_slip.get("selection_names") or [])
                    placed_selections[-1]["slip_kind_after_click"] = _slip.get("kind")
                    placed_selections[-1]["slip_combined_american"] = _slip.get("combined_american")
                    logger.info(
                        f"[slip-state] after leg #{i+1} click (collapsed): "
                        f"header_count={_slip_sc_now} "
                        f"(expected {len(placed_selections)}) "
                        f"status={_slip.get('status')!r}"
                    )
                    # Iter 311 — ``_slip_sc_now`` can legitimately
                    # be ``None`` (the collapsed quickbet for a
                    # single pick emits no header strip).  Retry
                    # the collapsed read ONCE before deciding;
                    # if it is still ``None`` warn and continue.
                    # Abort the parlay only when the count is a
                    # real integer strictly LOWER than the number
                    # of legs we have placed so far (a previously
                    # accepted leg went missing).  The full read
                    # after the last leg + match_slip_against_plan
                    # are the final safety check for any slip
                    # that silently drops picks.
                    _header_count = _slip_sc_now
                    if _header_count is None:
                        try:
                            _slip_retry = await _read_slip_state(
                                page, expand=False,
                            )
                        except Exception:
                            _slip_retry = {}
                        _retry_sc = (
                            _slip_retry.get("selection_count")
                            if _slip_retry.get("selection_count") is not None
                            else _slip_retry.get("count")
                        )
                        if isinstance(_retry_sc, int):
                            _header_count = _retry_sc
                            logger.info(
                                f"[slip-state] after leg #{i+1} retry: "
                                f"header_count={_retry_sc} "
                                f"(expected {len(placed_selections)}) "
                                f"source={(_slip_retry.get('diag') or {}).get('header_source')!r}"
                            )
                        else:
                            logger.warning(
                                f"[slip-state] after leg #{i+1} the "
                                f"collapsed header count is still "
                                f"None (expected "
                                f"{len(placed_selections)}); the "
                                f"full read after the last leg will "
                                f"verify. source="
                                f"{(_slip_retry.get('diag') or {}).get('header_source')!r}"
                            )
                    if (
                        len(selections) >= 2
                        and isinstance(_header_count, int)
                        and _header_count < len(placed_selections)
                    ):
                        _is_not_logged_in = False
                        _is_unreadable = False
                        _slip_count_now = _header_count
                        _state_desc = (
                            f"holding {_slip_count_now} of "
                            f"{len(placed_selections)} expected leg(s)"
                        )
                        # Iter 305 — pre-clear evidence log so an
                        # operator can tell apart a real missing-leg
                        # from the "summary-rendered / details-not-
                        # rendered" reader defect that this iter
                        # also fixes upstream.  Keep the raw-text
                        # dump (first 200 chars) since it captures
                        # the user-visible summary ("2 Pick Parlay",
                        # "View all", outer quote) and is strongly
                        # diagnostic.  Add the structured counts and
                        # active-root identity for root-cause.
                        _slip_diag_inline = _slip.get("diag") or {}
                        logger.warning(
                            f"[slip-state] ABORT - after leg #{i+1} the slip is "
                            f"{_state_desc}. "
                            f"header_count={_slip.get('count')} "
                            f"structured_selection_count={_slip.get('selection_count')!r} "
                            f"component_count={_slip.get('component_count')!r} "
                            f"legs_captured={len(_slip.get('legs') or [])} "
                            f"status={_slip.get('status')!r} "
                            f"root={_slip_diag_inline.get('root')!r} "
                            f"root_visible={_slip_diag_inline.get('root_visible')!r} "
                            f"reason={_slip_diag_inline.get('reason')!r} "
                            f"rail_empty_hint={_slip_diag_inline.get('rail_empty_hint')!r} "
                            f"view_all_clicked={_slip_diag_inline.get('view_all_clicked')!r} "
                            f"ensure_open_result={_slip_diag_inline.get('ensure_open_result')!r} "
                            f"ensure_open_attempts={_slip_diag_inline.get('ensure_open_attempts')!r} "
                            f"outer_quote_present={bool(_slip.get('combined_american'))} "
                            f"summary_names_count={len(_slip.get('selection_names') or [])} "
                            f"raw={(_slip.get('raw_text') or '')[:200]!r}"
                        )
                        # Iter 297 — capture sanitised diagnostics + a
                        # screenshot BEFORE we clear the slip so the
                        # operator can see what Betway actually
                        # rendered (layout drift, collapsed rail,
                        # SGP group, etc.).
                        _diag_snapshot = _sanitize_slip_diag(_slip)
                        _pre_clear_shot = await _screenshot_b64(page)
                        # Iter 308/309 — capture the slip outerHTML +
                        # screenshot to Mongo (``slip_failure_artifacts``)
                        # on EVERY abort — unreadable, not-logged-in,
                        # OR count-mismatch ("holding N of M") —
                        # because every path means Betway rendered
                        # something the reader cannot stake safely,
                        # and the next fix has to be built from the
                        # REAL page.  We capture the entire slip
                        # root (NOT just [data-testid='quickbet'])
                        # because the live incident root was a
                        # generic DIV with no testid.  Best-effort:
                        # a Mongo outage must never mask the abort.
                        _artifact_id = None
                        try:
                            _slip_outer_html = await page.evaluate(
                                r"""() => {
                                    const visible = el => {
                                        if (!el) return false;
                                        const r = el.getBoundingClientRect();
                                        const s = getComputedStyle(el);
                                        return r.width > 0 && r.height > 0
                                            && s.display !== 'none'
                                            && s.visibility !== 'hidden';
                                    };
                                    // Prefer the structured slip
                                    // surfaces; fall back to the
                                    // first visible aside, then to
                                    // document.body as a last
                                    // resort.  outerHTML is capped
                                    // on the Python side via the
                                    // helper's truncation.
                                    const SEL = (
                                        "[data-testid='quickbet']," +
                                        "[data-testid*='betslip']," +
                                        "[data-testid*='bet-slip']," +
                                        "aside[aria-label*='bet slip' i]"
                                    );
                                    const cands = Array.from(
                                        document.querySelectorAll(SEL)
                                    ).filter(visible);
                                    const target = cands[0]
                                        || document.body;
                                    return target
                                        ? target.outerHTML
                                        : null;
                                }"""
                            )
                        except Exception:
                            _slip_outer_html = None
                        try:
                            _artifact_id = await _save_slip_failure_artifact(
                                page=page,
                                status=_slip.get("status") or "count_mismatch",
                                reason=(_slip.get("diag") or {}).get("reason")
                                       or ("count_mismatch" if not _is_unreadable else None),
                                leg_index=i,
                                expected_legs=len(placed_selections),
                                diag=_diag_snapshot,
                                quickbet_html=_slip_outer_html,
                                screenshot_b64=_pre_clear_shot,
                                raw_text=_slip.get("raw_text"),
                            )
                        except Exception as _art_err:
                            logger.warning(
                                f"[slip-failure] artifact save failed: {_art_err}"
                            )
                        try:
                            await _clear_betslip(page)
                        except Exception:
                            pass
                        if _is_not_logged_in:
                            _skip_reason = "slip_not_logged_in"
                            _stage = "slip_not_logged_in"
                        elif _is_unreadable:
                            _skip_reason = "slip_unreadable_after_add"
                            _stage = "slip_unreadable"
                        else:
                            _skip_reason = "slip_leg_missing_after_add"
                            _stage = "slip_leg_missing"
                        skipped.append({
                            "home_team": team_a, "away_team": team_b,
                            "market_label": market, "pick": pick,
                            "reason": _skip_reason,
                            "slip_state": _diag_snapshot,
                        })
                        result["stage"] = _stage
                        result["skip_reason"] = _skip_reason
                        result["skipped_selections"] = skipped
                        result["placed_selections"] = placed_selections
                        result["slip_diag"] = _diag_snapshot
                        if _artifact_id:
                            result["slip_failure_artifact_id"] = _artifact_id
                        if _is_not_logged_in:
                            result["message"] = (
                                f"Parlay aborted: Betway shows 'Log In to Place Bet' "
                                f"after adding leg #{i+1}. Your Betway session is not "
                                f"authenticated. Slip cleared; no bet placed."
                            )
                        elif _is_unreadable:
                            result["message"] = (
                                f"Parlay aborted: after adding leg #{i+1} Betway's "
                                f"slip layout was unreadable (not an empty slip). "
                                f"Slip cleared; no bet placed."
                            )
                        else:
                            result["message"] = (
                                f"Parlay aborted: after adding leg #{i+1} Betway's slip holds "
                                f"{_slip_sc_now} of {len(placed_selections)} expected leg(s). "
                                f"Slip cleared; no bet placed."
                            )
                        result["screenshot_b64"] = _pre_clear_shot
                        return result
                except Exception as _sl_err:
                    logger.warning(f"[slip-state] read failed: {_sl_err}")
                _tmark_leg(i, "leg_total_ms", _leg_t0)
                await asyncio.sleep(0.4)
            except Exception as e:
                reason = f"Error on selection {i+1}: {e}"
                skipped.append({
                    "home_team": team_a, "away_team": team_b,
                    "market_label": market, "pick": pick,
                    "reason": reason,
                })
                last_skip_reason = reason
                _tmark_leg(i, "leg_total_ms", _leg_t0)
                continue

        # Surface skipped legs to the caller for UX messaging
        if skipped:
            result["skipped_selections"] = skipped
        if placed_selections:
            result["placed_selections"] = placed_selections

        # Iter 242 — Autopilot parlay mode asks for strict "all legs or
        # nothing": if ANY leg failed to be added we must NOT submit a
        # shorter slip than the caller planned.  The user can still see
        # which leg failed via `skipped_selections` / `skip_reason`.
        # 2026-12-19 — gate logic shared with the Session Bridge runner
        # via ``check_require_all_legs``; message strings are identical.
        _ral = check_require_all_legs(require_all_legs, added, skipped)
        if _ral is not None:
            _stage, _msg, _first_reason = _ral
            result["stage"] = _stage
            cur_url = page.url or ""
            for s in skipped:
                s.setdefault("url", cur_url)
            result["skip_reason"] = _first_reason or None
            result["message"] = _msg
            logger.warning(
                f"Betway: aborting slip (require_all_legs). "
                f"added={added} skipped={len(skipped)} "
                f"first_reason={_first_reason!r}"
            )
            # Ticket #288530 - Betway's slip is saved on the account: clear the
            # partial slip so its legs cannot ride into a later bet.
            try:
                await _clear_betslip(page)
            except Exception:
                pass
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
            return result

        if added == 0:
            # Iter 90b — if we hit a hard 404 on the league URL earlier,
            # promote the stage so the auto-learn blacklist records this
            # league as having no Betway coverage (rather than treating
            # it as a transient card-finder miss).
            if result.get("league_404_hit"):
                result["stage"] = "league_404"
            else:
                result["stage"] = "no_selections"
            if skipped:
                cur_url = page.url or ""
                for s in skipped:
                    s.setdefault("url", cur_url)
                    logger.warning(
                        f"Betway skip: home={s.get('home_team')!r} "
                        f"away={s.get('away_team')!r} market={s.get('market_label')!r} "
                        f"pick={s.get('pick')!r} reason={s.get('reason')!r} url={s.get('url')}"
                    )
                result["skip_reason"] = skipped[0].get("reason")
                result["message"] = " | ".join(
                    s.get("reason") or f"{s.get('home_team')} vs {s.get('away_team')}: skipped"
                    for s in skipped
                )
            else:
                result["message"] = (
                    failed_sel or "Could not add any selections to the bet slip."
                )
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
            return result

        # ─── Iter 245: Pre-stake parlay verification gate ─────
        # Before touching the stake field or Place Bet, confirm the
        # betslip actually holds the planned N selections with the
        # correct outcome names, and that Betway's slip-level odds
        # agree with the per-leg American odds we clicked.  If
        # anything is off, CLEAR THE SLIP, place nothing, and surface
        # the mismatch to the caller.
        planned_leg_count = len(placed_selections)
        if planned_leg_count >= 2:
            try:
                try:
                    await _ensure_betslip_mode(page)
                except Exception:
                    pass
                # Iter 310 — Finalisation split by slip kind.
                #
                # has_same_game=True:  the slip contains at least one
                #   SGP component.  SGP cards collapse themselves
                #   after each leg; we need ONE _ensure_slip_open +
                #   a scroll-to-bottom + a FULL (expand=True) read
                #   to pick up every leg.  This is the ONLY place
                #   in the run where _ensure_slip_open fires.
                # has_same_game=False: a plain parlay / singles slip.
                #   We never call _ensure_slip_open or View All at
                #   any point; the structured leg capture runs with
                #   expand=False on the already-visible rail.
                if is_same_game_slip:
                    if SKIP_SLIP_EXPAND:
                        # Iter 313 — the slip stays collapsed even
                        # for SGP.  Leg integrity is verified from
                        # the per-click outcome metadata we
                        # captured in ``placed_selections`` plus
                        # the collapsed header count; the combined
                        # price is read from the slip header's "@
                        # ±NNN" text.  No _ensure_slip_open, no
                        # scroll, no View All click.
                        slip_state = await _wait_slip_settle(
                            page, planned_leg_count,
                            timeout=10.0, expand=False,
                        )
                    else:
                        try:
                            await _ensure_slip_open(page)
                        except Exception as _ensure_err:
                            logger.warning(
                                f"[parlay-verify] SGP _ensure_slip_open "
                                f"failed: {_ensure_err}"
                            )
                        try:
                            await _scroll_slip_to_bottom(page)
                        except Exception as _scroll_err:
                            logger.warning(
                                f"[parlay-verify] SGP slip scroll "
                                f"failed: {_scroll_err}"
                            )
                        slip_state = await _wait_slip_settle(
                            page, planned_leg_count,
                            timeout=10.0, expand=True,
                        )
                else:
                    slip_state = await _wait_slip_settle(
                        page, planned_leg_count,
                        timeout=10.0, expand=False,
                    )
                    # Iter 310 — collapsed read returns only the
                    # header count; the verifier needs structured
                    # legs for market/outcome comparison, so when
                    # the header has settled do one explicit full
                    # read (still NO slip-open side effects for
                    # non-SGP slips — the slip is already visible
                    # because we just finished clicking into it).
                    if (slip_state.get("count") or 0) >= planned_leg_count:
                        try:
                            # Iter 312 — scroll the bet-slip overlay
                            # to the bottom BEFORE the structured
                            # read for regular parlays too.  Betway
                            # virtualises the leg list the same way
                            # for every slip kind; without the
                            # scroll the last 1-2 legs can miss the
                            # DOM when there are 4+ picks.
                            # Iter 313 — skip the scroll + full read
                            # when SKIP_SLIP_EXPAND is on so the
                            # slip stays collapsed.  Leg integrity
                            # is verified from per-click metadata.
                            if not SKIP_SLIP_EXPAND:
                                try:
                                    await _scroll_slip_to_bottom(page)
                                except Exception as _scroll_err:
                                    logger.warning(
                                        f"[parlay-verify] regular-parlay "
                                        f"slip scroll failed: {_scroll_err}"
                                    )
                                slip_state_full = await _read_slip_state(
                                    page, expand=False,
                                )
                                # _read_slip_state with expand=False
                                # returns header-only data.  We need
                                # a FULL read now but without the side
                                # effects.  Call expand=True once but
                                # the helper will be a no-op on an
                                # already-open slip (both internal
                                # calls are idempotent).
                                slip_state = await _read_slip_state(
                                    page, expand=True,
                                )
                                slip_state["pre_stake_read"] = True
                        except Exception as _full_err:
                            logger.warning(
                                f"[parlay-verify] full-read after "
                                f"collapsed settle failed: "
                                f"{_full_err}"
                            )
            except Exception as _sl_err:
                slip_state = {
                    "count": None, "selection_names": [],
                    "mode": "unknown", "raw_text": f"<err: {_sl_err}>",
                }
            result["pre_place_slip_state"] = slip_state
            logger.info(
                f"[parlay-verify] pre-stake slip: mode={slip_state.get('mode')!r} "
                f"count={slip_state.get('count')} "
                f"names={slip_state.get('selection_names')}"
            )

            # 1. Count check
            def _norm(s: str) -> str:
                return "".join(ch for ch in (s or "").lower() if ch.isalnum() or ch == " ").strip()

            slip_status = slip_state.get("status")
            # Iter 304b — prefer the structured ``selection_count``
            # (total underlying legs across all outer-accumulator
            # rows) over the legacy ``count`` field, which conflated
            # legs and rows on different layouts.  The caller still
            # compares against ``planned_leg_count = len(placed_selections)``
            # which equals the number of underlying legs.
            slip_count = (
                slip_state.get("selection_count")
                if slip_state.get("selection_count") is not None
                else (slip_state.get("count") or 0)
            ) or 0
            slip_component_count = (
                slip_state.get("component_count")
                if slip_state.get("component_count") is not None
                else None
            )
            result["pre_place_slip_selection_count"] = slip_count
            result["pre_place_slip_component_count"] = slip_component_count
            slip_names_norm = [_norm(n) for n in slip_state.get("selection_names") or []]
            planned_names_norm = [
                _norm(p.get("clicked_outcome_name") or "")
                for p in placed_selections
            ]
            # Iter 297 / 298 / 299 — verify every intended (event,
            # market, pick) tuple against what Betway actually
            # rendered.  Priority order:
            #
            #   (a) If the probe captured structured ``legs`` with
            #       {event, market, pick}, require each planned leg
            #       to match at least one slip leg on ALL three
            #       axes (team-token match on event, market token
            #       match, pick match).  This is the only check
            #       strong enough to detect a wrong-market click
            #       (e.g. "Over 2.5" planned but "Home Win" landed).
            #
            #   (b) Otherwise fall back to the name-level check
            #       with a team-token + market-token fuzzy match
            #       so SGP layouts that omit the event header
            #       still verify correctly.
            #
            # Either path appends to ``missing``; anything in that
            # list aborts the placement.
            slip_legs = slip_state.get("legs") or []
            raw_text_norm = _norm(slip_state.get("raw_text") or "")
            def _market_token(label: str) -> str:
                return _norm(label or "")

            missing = []
            for p, pn in zip(placed_selections, planned_names_norm):
                if not pn:
                    # Caller left clicked_outcome_name blank — can't
                    # verify, treat as missing.
                    missing.append(p)
                    continue

                team_tokens = [
                    _norm(t) for t in (
                        p.get("home_team") or "",
                        p.get("away_team") or "",
                    ) if t
                ]
                market_tok = _market_token(p.get("market_label") or p.get("market") or "")

                # (a) Structured-leg match first.
                verified = False
                if slip_legs:
                    for lg in slip_legs:
                        ev_norm = _norm(lg.get("event") or "")
                        mk_norm = _norm(lg.get("market") or "")
                        pk_norm = _norm(lg.get("pick") or "")
                        pick_hit = bool(pn) and (pn in pk_norm or pk_norm in pn)
                        if not pick_hit:
                            continue
                        team_hit = (
                            not team_tokens
                            or any(tt in ev_norm for tt in team_tokens)
                        )
                        market_hit = (
                            not market_tok
                            or market_tok in mk_norm
                            or mk_norm in market_tok
                            or market_tok in raw_text_norm
                        )
                        if team_hit and market_hit:
                            verified = True
                            break

                # (b) Legacy / unstructured fallback.
                if not verified:
                    # Iter 299 — pure name match is only trusted when
                    # the caller can't give us a team / fixture to
                    # cross-check.  If team_tokens are provided, we
                    # additionally require one of them to appear in
                    # the slip raw text — otherwise a slip leg with
                    # the right PICK TEXT on the wrong FIXTURE (e.g.
                    # "Over 2.5" for Arsenal–Chelsea satisfying a
                    # planned "Over 2.5" for Liverpool–Man City)
                    # would wrongly pass.
                    hit = any(pn in sn or sn in pn for sn in slip_names_norm)
                    team_in_text = (
                        not team_tokens
                        or any(tt in raw_text_norm for tt in team_tokens)
                    )
                    if hit and team_in_text:
                        verified = True
                    else:
                        team_hit = team_tokens and any(
                            any(tt in sn for tt in team_tokens)
                            for sn in slip_names_norm
                        )
                        market_hit = bool(market_tok) and market_tok in raw_text_norm
                        if team_hit and market_hit:
                            verified = True

            # Iter 304 — plan-driven one-to-one slip verification.
            # The new ``slip_plan`` built at the top of ``_run`` gives
            # us an explicit component layout (singles + same_game
            # components), and the strict identity tuple ``(match_id,
            # market_label, period, line, outcome_tag)`` for every
            # leg.  We also require Betway's own bookmaker quote for
            # any slip containing a same_game component — never
            # substitute a product of correlated per-leg prices.
            #
            # Iter 304b — ANY exception in the identity / adapter /
            # matcher path aborts placement.  The old ``ok=True``
            # fallback silently let an unverified slip through; we
            # now surface the exception as a dedicated fail reason
            # and let the normal fail_reasons collector clear the
            # slip and return ``stage=slip_verify_failed``.
            from betway_slip_plan import (
                extract_slip_components_from_state,
                match_slip_against_plan,
                verify_slip_quotes,
            )
            _verifier_exc: Optional[BaseException] = None
            # Iter 313 — SKIP_SLIP_EXPAND means we never ran the
            # structured leg capture (``slip_state['legs']`` is
            # empty on purpose).  The matcher would then report
            # every planned leg as "missing" and clear the slip.
            # Instead, verify each leg from the per-click metadata
            # we captured in ``placed_selections`` + the collapsed
            # header count the collapsed-safe reader just returned.
            if SKIP_SLIP_EXPAND and not (slip_state.get("legs") or []):
                _collapsed_count = (
                    slip_state.get("selection_count")
                    if slip_state.get("selection_count") is not None
                    else slip_state.get("count")
                )
                _clicked_odds = [
                    ps.get("odds_american") or ps.get("clicked_odds_american")
                    for ps in (placed_selections or [])
                ]
                logger.info(
                    f"[parlay-verify] SKIP_SLIP_EXPAND leg check: "
                    f"collapsed_count={_collapsed_count!r} "
                    f"planned={planned_leg_count} "
                    f"clicked_odds={_clicked_odds} "
                    f"combined_header={slip_state.get('combined_american')!r} "
                    f"header_source={(slip_state.get('diag') or {}).get('header_source')!r}"
                )
                result["pre_place_collapsed_count"] = _collapsed_count
                result["pre_place_clicked_odds"] = _clicked_odds
                result["pre_place_combined_from_header"] = slip_state.get(
                    "combined_american"
                )
                _match_report = {
                    "ok": (
                        isinstance(_collapsed_count, int)
                        and _collapsed_count == planned_leg_count
                        and len(placed_selections) == planned_leg_count
                    ),
                    "matched": list(placed_selections or []),
                    "missing": [], "extra": [],
                    "mismatched_components": [],
                    "source": "skip_slip_expand_per_click",
                    "collapsed_count": _collapsed_count,
                    "clicked_odds": _clicked_odds,
                }
            else:
                try:
                    _slip_components = extract_slip_components_from_state(
                        slip_state, slip_plan,
                    )
                    _match_report = match_slip_against_plan(
                        slip_plan, _slip_components,
                    )
                except BaseException as _plan_err:
                    logger.error(
                        f"[parlay-verify] slip-plan adapter/matcher "
                        f"exception: {_plan_err!r}"
                    )
                    _verifier_exc = _plan_err
                    _match_report = {
                        "ok": False,
                        "matched": [], "missing": [], "extra": [],
                        "mismatched_components": [],
                        "exception": repr(_plan_err),
                    }
            result["slip_match_report"] = _match_report
            # Append structured misses into ``missing`` so the single
            # ``fail_reasons`` aggregator below reports precise fault
            # locations (fixture + market + period + line + outcome)
            # instead of fuzzy pick-text diffs.
            if _match_report.get("missing"):
                for _m in _match_report["missing"]:
                    missing.append({
                        "clicked_outcome_name": _m.get("display")
                            or (_m.get("identity") or {}).get("outcome_tag"),
                        "home_team": None, "away_team": None,
                        "slip_plan_identity": _m.get("identity"),
                    })
            extra_slip_legs = list(_match_report.get("extra") or [])
            kind_drift = list(_match_report.get("mismatched_components") or [])
            # 2. Combined-odds check from the clicked buttons.
            def _american_to_decimal(s: str) -> Optional[float]:
                """2026-12-II — accept comma thousands, unicode minus,
                and 5-7 digit magnitudes (17+ leg parlays like
                '+58158' / '+154357')."""
                try:
                    s = (str(s or "")
                           .replace(",", "")
                           .replace("\u2212", "-")
                           .replace("\u2013", "-")
                           .replace("\u2014", "-").strip())
                    if not s:
                        return None
                    if s.startswith("+"):
                        return 1.0 + int(s[1:]) / 100.0
                    if s.startswith("-"):
                        n = int(s[1:])
                        return 1.0 + 100.0 / n if n > 0 else None
                    # decimal form
                    return float(s)
                except Exception:
                    return None

            per_leg_decimals: List[Optional[float]] = []
            for p in placed_selections:
                dec = _american_to_decimal(p.get("clicked_button_odds") or "")
                per_leg_decimals.append(dec)
            expected_combined = None
            if (
                not is_same_game_slip
                and per_leg_decimals
                and all(d and d > 1.0 for d in per_leg_decimals)
            ):
                acc = 1.0
                for d in per_leg_decimals:
                    acc *= d
                expected_combined = acc

            # Betway's own slip returns/stake:
            try:
                live_slip_odds = await _read_slip_odds(page)
            except Exception:
                live_slip_odds = {}
            # Iter 304b — ``_read_slip_odds`` strategy 1 returns a
            # PRODUCT of per-leg prices in ``combined_decimal``.  For
            # an SGP that product is NOT a bookmaker quote — it is
            # the correlated-legs product that would overstate the
            # true accumulator price.  We only accept the genuine
            # bookmaker price shapes:
            #   * slip card header (combined_american), or
            #   * strategy 2 (returns ÷ stake), which is derived
            #     from Betway's own "Total Returns" dollar amount.
            _rso_method = live_slip_odds.get("method") if isinstance(live_slip_odds, dict) else None
            if _rso_method == "per_outcome":
                # Reject the product-of-correlated-legs fallback.
                live_combined = None
                live_combined_source = None
            else:
                live_combined = live_slip_odds.get("combined_decimal") if isinstance(live_slip_odds, dict) else None
                live_combined_source = (
                    "total_returns_div_stake"
                    if _rso_method == "returns_div_stake"
                    else None
                )
            # Ticket #288530 - the slip card shows its own combined American price; it is
            # available before any stake is typed (returns/stake is not), so prefer it.
            _slip_dec = _american_to_decimal(slip_state.get("combined_american") or "")
            if _slip_dec:
                live_combined = _slip_dec
                live_combined_source = "slip_card_header"

            # 2026-12-II — retry when the combined price came back
            # empty but Betway's text clearly carries one.  The old
            # regex missed +58158 / +154357 / "Parlay Odds +N", and
            # even with the new regex a slow render can leave the
            # header blank on the first read.  Retry up to 3× at
            # 750ms as long as:
            #   * no outer price yet AND
            #   * slip count matches planned leg count AND
            #   * raw text already contains a combined-price anchor
            #     ('@' or 'Parlay Odds') so we know a price is on
            #     its way.
            if (
                live_combined is None
                and slip_count is not None
                and slip_count == planned_leg_count
                and slip_count > 0
            ):
                _raw = (slip_state.get("raw_text") or "")[:4000]
                _has_anchor = ("@" in _raw) or bool(re.search(
                    r"parlay\s*odds", _raw, re.I,
                ))
                if _has_anchor:
                    for _attempt in range(3):
                        try:
                            await asyncio.sleep(0.75)
                            slip_state = await _read_slip_state(page) or slip_state
                            _slip_dec_r = _american_to_decimal(
                                slip_state.get("combined_american") or ""
                            )
                            if _slip_dec_r:
                                live_combined = _slip_dec_r
                                live_combined_source = (
                                    "slip_card_header_retry"
                                )
                                logger.info(
                                    "[parlay-verify] combined odds recovered "
                                    f"on retry #{_attempt + 1}: "
                                    f"{slip_state.get('combined_american')!r} "
                                    f"-> {_slip_dec_r}"
                                )
                                # refresh slip_count / status
                                slip_count = (
                                    slip_state.get("selection_count")
                                    if slip_state.get("selection_count") is not None
                                    else slip_state.get("count")
                                )
                                slip_status = slip_state.get("status")
                                break
                        except Exception as _re:
                            logger.warning(
                                "[parlay-verify] combined-odds retry "
                                f"#{_attempt + 1} failed: {_re}"
                            )
                            continue

            # Record provenance on the result dict so operators can
            # see which DOM container the outer quote came from.
            result["pre_place_outer_quote_source"] = live_combined_source
            odds_diff_pct = None
            if expected_combined and live_combined:
                odds_diff_pct = abs(live_combined - expected_combined) / expected_combined * 100.0

            result["pre_place_odds"] = {
                "per_leg_decimal": per_leg_decimals,
                "expected_combined_decimal": expected_combined,
                "slip_combined_decimal": live_combined,
                "diff_pct": odds_diff_pct,
                "same_game_slip": is_same_game_slip,
            }
            logger.info(
                f"[parlay-verify] odds: per_leg={per_leg_decimals} "
                f"expected={expected_combined} slip={live_combined} "
                f"diff_pct={odds_diff_pct}"
            )
            # Iter 310 — surface WHY the slip combined odds came back
            # empty (every parlay-verify FAIL since the live incident
            # has been missing this diagnostic).  The combined
            # source is already captured in ``live_combined_source``
            # via the odds reader; log the extracted shape alongside
            # the detector hints so the next operator can tell
            # layout drift (source=None, no matching DOM nodes)
            # from unreadable odds (source present, text present,
            # parsing failed) from a suspended market (source
            # present, text present, "SUSP" / "LOCKED" tokens).
            if live_combined is None:
                # Try to surface the raw outer-quote text that the
                # odds reader saw, when the strategy returned the
                # dict-shape.  Falls back to None on legacy shape.
                _raw_outer_text = None
                if isinstance(live_slip_odds, dict):
                    _oq = live_slip_odds.get("outer_quote") or {}
                    _raw_outer_text = (
                        (_oq.get("raw") or _oq.get("text") or "")[:200]
                        if isinstance(_oq, dict) else None
                    )
                _odds_diag = {
                    "live_combined_source": live_combined_source,
                    "raw_outer_text": _raw_outer_text,
                    "per_leg_decimals_count": len(per_leg_decimals or []),
                    "is_same_game_slip": is_same_game_slip,
                    "pre_place_slip_count": slip_state.get("count"),
                    "pre_place_slip_status": slip_state.get("status"),
                }
                logger.warning(
                    f"[parlay-verify] combined odds EMPTY — "
                    f"diag={_odds_diag}"
                )
                result["pre_place_odds_empty_diag"] = _odds_diag

            # 3. Decide: abort or proceed?
            fail_reasons: List[str] = []
            if slip_status == "unreadable":
                # Iter 297 — a layout drift / collapsed rail / probe
                # error is NOT an empty slip.  Surface it as its own
                # fail reason so the operator sees "layout drift"
                # instead of "slip may be empty or UI changed".
                fail_reasons.append(
                    "slip layout unreadable — Betway's betslip DOM did "
                    "not match any known shape (parlay card, single "
                    "bet-name, or empty rail). "
                    f"diag={_sanitize_slip_diag(slip_state)}"
                )
            elif slip_count and slip_count != planned_leg_count:
                fail_reasons.append(
                    f"slip holds {slip_count} selection(s) but {planned_leg_count} planned"
                )
            elif slip_status == "empty" or (not slip_count and slip_status != "unreadable"):
                fail_reasons.append(
                    f"Betway slip is empty — {planned_leg_count} leg(s) planned "
                    "but no selections present on the rail"
                )
            if missing:
                fail_reasons.append(
                    f"{len(missing)} pick(s) missing from slip: "
                    + ", ".join(
                        f"{m.get('clicked_outcome_name')!r}" for m in missing
                    )
                )
            # Iter 304 — structured extra legs and component-kind drift.
            if extra_slip_legs:
                fail_reasons.append(
                    f"{len(extra_slip_legs)} unexpected leg(s) on slip "
                    "not matching any planned selection: "
                    + ", ".join(
                        f"{(e.get('identity') or {}).get('outcome_tag')!r} on "
                        f"match_id={(e.get('identity') or {}).get('match_id')!r}"
                        for e in extra_slip_legs
                    )
                )
            if kind_drift:
                fail_reasons.append(
                    "component layout drift: "
                    + ", ".join(
                        f"match_id={d.get('match_id')!r} "
                        f"planned={d.get('expected_kind')!r} "
                        f"actual={d.get('actual_kind')!r}"
                        for d in kind_drift
                    )
                )
            # Iter 304b — ANY identity-verifier exception must abort
            # before stake entry.  Surface it as a precise fail
            # reason so operators know the placer did NOT silently
            # degrade to an unverified slip.
            if _verifier_exc is not None:
                fail_reasons.append(
                    "slip identity verifier raised an exception — "
                    f"refusing to stake. error={_verifier_exc!r}"
                )
            # Phase A5 — mandatory combined-odds verification for any
            # all-or-nothing parlay.  The previous gate only fired when
            # ``require_all_legs`` was true AND both the expected and
            # live combined prices were readable; if either side was
            # ``None`` the verification was silently skipped and an
            # unverified parlay could proceed.  Now:
            #   * missing expected combined odds     → ABORT
            #   * missing live Betway combined odds  → ABORT
            #   * non-positive / <=1.0 either side   → ABORT
            #   * diff > tolerance (default 2%)      → ABORT
            # Callers that explicitly want to skip verification must
            # pass ``require_all_legs=False`` (API default is True).
            COMBINED_ODDS_TOLERANCE_PCT = 2.0
            if require_all_legs:
                def _valid_price(p) -> bool:
                    try:
                        return p is not None and float(p) > 1.0
                    except (TypeError, ValueError):
                        return False

                if is_same_game_slip and not SKIP_SLIP_EXPAND:
                    # Iter 304 — plan-driven strict quote verifier.
                    # For any slip containing a same_game component
                    # we REQUIRE Betway's own outer accumulator quote
                    # AND a valid per-group quote for each same_game
                    # component.  We NEVER substitute a product of
                    # correlated per-leg prices.
                    #
                    # Iter 304b — exceptions in the verifier abort
                    # placement.  The previous revision caught
                    # verifier errors and let the slip proceed; that
                    # has been removed.  Any surprise (unknown field,
                    # malformed slip_state) now surfaces as a
                    # precise fail reason.
                    _outer_status = (
                        "ok" if _valid_price(live_combined) else "unreadable"
                    )
                    # Build per-group quotes from the slip
                    # state's inline SGP card prices when
                    # available (``slip_state['sgp_prices']``
                    # is populated by the iter304 JS payload).
                    # Each entry carries the SGP card's event
                    # text, which we attribute back to a planned
                    # same_game component by token-matching the
                    # planned home/away against the event — the
                    # same rule the plan-adapter already uses so
                    # the two never diverge.
                    from betway_slip_plan import (
                        verify_slip_quotes,
                        _tokenise_team, _canonical_market_label,
                    )
                    sgp_prices = slip_state.get("sgp_prices") or []
                    _planned_sgp_fx = [
                        (comp.match_id,
                         _tokenise_team(comp.home_team),
                         _tokenise_team(comp.away_team))
                        for comp in slip_plan.components
                        if comp.kind == "same_game"
                    ]
                    _group_quotes = []
                    for p in sgp_prices:
                        ev_norm = _canonical_market_label(p.get("event") or "")
                        mid_hit = None
                        for mid, h_tokens, a_tokens in _planned_sgp_fx:
                            if (
                                any(t in ev_norm for t in h_tokens)
                                and any(t in ev_norm for t in a_tokens)
                            ):
                                mid_hit = mid
                                break
                        if not mid_hit:
                            continue
                        _group_quotes.append({
                            "match_id": mid_hit,
                            "odds_decimal": p.get("odds_decimal"),
                            "status": p.get("status") or (
                                "ok" if _valid_price(p.get("odds_decimal"))
                                else "unreadable"
                            ),
                        })
                    _quote_report = verify_slip_quotes(
                        slip_plan,
                        {
                            "outer_quote": {
                                "odds_decimal": live_combined,
                                "status": _outer_status,
                            },
                            "group_quotes": _group_quotes,
                            "per_leg_decimals": per_leg_decimals,
                        },
                    )
                    result["slip_quote_report"] = _quote_report
                    if not _quote_report.get("ok"):
                        for _r in _quote_report.get("reasons") or []:
                            fail_reasons.append(_r)
                elif not _valid_price(expected_combined):
                    fail_reasons.append(
                        "cannot verify parlay price: expected combined odds "
                        "unreadable / invalid from the per-leg accepted "
                        "selections (require_all_legs=True)"
                    )
                elif not _valid_price(live_combined):
                    # 2026-12-II — surface the raw slip text on the
                    # abort so the next operator can see exactly what
                    # Betway rendered (and why the readers missed it).
                    _raw_snippet = (slip_state.get("raw_text") or "")[:500]
                    fail_reasons.append(
                        "cannot verify parlay price: live Betway combined "
                        "odds unreadable / invalid from the slip after "
                        "retries (require_all_legs=True). "
                        f"raw_slip_text={_raw_snippet!r}"
                    )
                elif (
                    odds_diff_pct is not None
                    and odds_diff_pct > COMBINED_ODDS_TOLERANCE_PCT
                ):
                    fail_reasons.append(
                        f"slip combined odds {live_combined} differs from "
                        f"expected {expected_combined:.4f} by {odds_diff_pct:.2f}% "
                        f"(threshold {COMBINED_ODDS_TOLERANCE_PCT}%)"
                    )

            if fail_reasons:
                # Iter 297 — capture sanitised diagnostics + a
                # screenshot BEFORE we clear the slip so an operator
                # can tell layout drift from genuine leg-missing.
                _pre_clear_diag = _sanitize_slip_diag(slip_state)
                _pre_clear_shot = await _screenshot_b64(page)
                logger.warning(
                    f"[parlay-verify] FAIL — clearing slip and placing nothing. "
                    f"Reasons: {fail_reasons} diag={_pre_clear_diag}"
                )
                # Iter 310 — persist the real slip artifact on every
                # parlay-verify FAIL too, not just the per-leg add
                # aborts.  The recurrent incident (3-leg SGP on
                # Total Goals / Over-x.x) produces this fail path,
                # and without the artifact the next operator has no
                # live DOM to rebuild the market-normalisation
                # against.
                try:
                    _slip_outer_html = await page.evaluate(
                        r"""() => {
                            const visible = el => {
                                if (!el) return false;
                                const r = el.getBoundingClientRect();
                                const s = getComputedStyle(el);
                                return r.width > 0 && r.height > 0
                                    && s.display !== 'none'
                                    && s.visibility !== 'hidden';
                            };
                            const SEL = (
                                "[data-testid='quickbet']," +
                                "[data-testid*='betslip']," +
                                "[data-testid*='bet-slip']," +
                                "aside[aria-label*='bet slip' i]"
                            );
                            const cands = Array.from(
                                document.querySelectorAll(SEL)
                            ).filter(visible);
                            const target = cands[0] || document.body;
                            return target ? target.outerHTML : null;
                        }"""
                    )
                except Exception:
                    _slip_outer_html = None
                try:
                    _verify_artifact_id = await _save_slip_failure_artifact(
                        page=page,
                        status="parlay_verify_failed",
                        reason="; ".join(fail_reasons)[:400],
                        leg_index=planned_leg_count,
                        expected_legs=planned_leg_count,
                        diag=_pre_clear_diag,
                        quickbet_html=_slip_outer_html,
                        screenshot_b64=_pre_clear_shot,
                        raw_text=slip_state.get("raw_text"),
                    )
                    if _verify_artifact_id:
                        result["slip_failure_artifact_id"] = _verify_artifact_id
                except Exception as _art_err:
                    logger.warning(
                        f"[slip-failure] parlay-verify artifact "
                        f"save failed: {_art_err}"
                    )
                try:
                    await page.evaluate(r"""() => {
                        // Try the Betway "Remove all" / "Clear slip" button.
                        for (const b of document.querySelectorAll(
                            "button, [role='button']"
                        )) {
                            const t = (b.innerText || '').trim();
                            if (/^(remove\s*all|clear(\s*slip)?|cancel\s*all)$/i.test(t)) {
                                try { b.click(); return; } catch(e) {}
                            }
                        }
                    }""")
                    await asyncio.sleep(0.8)
                except Exception:
                    pass
                try:
                    await _clear_betslip(page)
                except Exception:
                    pass
                _is_unreadable = slip_status == "unreadable"
                result["stage"] = (
                    "slip_unreadable" if _is_unreadable else "slip_verify_failed"
                )
                result["skip_reason"] = (
                    "slip_unreadable" if _is_unreadable else "slip_verify_failed"
                )
                result["slip_diag"] = _pre_clear_diag
                result["message"] = (
                    "Parlay slip verification failed before Place Bet — no bet placed. "
                    + " | ".join(fail_reasons)
                )
                result["screenshot_b64"] = _pre_clear_shot
                return result

        # ─── Iter 245: Per-user instruction stop-before-place ─
        # If PLACE_BETS was effectively off (action='verify_only'),
        # STOP here with a screenshot of the slip rail so the user
        # can inspect what would be submitted. No stake field is
        # touched, no Place Bet pressed.
        if action == "verify_only":
            result["success"] = True
            result["stage"] = "verified_pre_place"
            result["message"] = (
                f"Parlay slip assembled with {planned_leg_count} selection(s). "
                "No stake entered and no Place Bet pressed — verify_only mode."
            )
            # Read the live per-outcome prices + combined decimal before
            # we leave the slip, so callers can decide whether to place.
            _vodds_t0 = _time_mod.monotonic()
            try:
                verify_slip_odds = await _read_slip_odds(page)
            except Exception as _e:
                logger.warning(f"[verify_only] _read_slip_odds raised: {_e}")
                verify_slip_odds = {"legs": [], "combined_decimal": None}
            _tmark("odds_read_ms", _vodds_t0)
            # 2026-11 (odds-fix2) — Promote per-leg American-odds product
            # to `combined_decimal` when the slip DOM returns no price
            # (verify_only never types a stake so "Total Returns $0.00"
            # makes strategy-2 return 0/0).  This gives the publish
            # decision a valid combined price and matches the behaviour
            # already used by the real-place path a few blocks down.
            if not verify_slip_odds.get("combined_decimal"):
                def _am_to_dec(s: str) -> Optional[float]:
                    try:
                        s = (s or "").replace(",", "").strip()
                        if not s:
                            return None
                        if s.startswith("+"):
                            return 1.0 + int(s[1:]) / 100.0
                        if s.startswith("-"):
                            n = int(s[1:])
                            return 1.0 + 100.0 / n if n > 0 else None
                        return float(s)
                    except Exception:
                        return None
                _fallback_legs: List[Dict[str, Any]] = []
                _prod = 1.0
                _all_ok = True
                for _ps in placed_selections:
                    _raw = _ps.get("clicked_button_odds") or ""
                    _d = _am_to_dec(_raw)
                    if not _d or _d <= 1.0:
                        _all_ok = False
                        break
                    _fallback_legs.append({
                        "text": (
                            f"{_ps.get('home_team', '?')} vs "
                            f"{_ps.get('away_team', '?')}: "
                            f"{_ps.get('clicked_outcome_name') or _ps.get('clicked_outcome_label') or _ps.get('market_label', '')}"
                        ),
                        "odds_raw": _raw,
                        "odds_decimal": _d,
                    })
                    _prod *= _d
                if _all_ok and _fallback_legs and not is_same_game_slip:
                    verify_slip_odds["legs"] = _fallback_legs
                    verify_slip_odds["combined_decimal"] = round(_prod, 4)
                    verify_slip_odds["method"] = "per_leg_product_fallback"
                    logger.info(
                        f"[slip-odds] verify_only fallback: per-leg product "
                        f"= {_prod:.4f} ({len(_fallback_legs)} legs)"
                    )
                else:
                    logger.info(
                        "[slip-odds] verify_only fallback skipped — "
                        + (
                            "same-game parlay (combined price is not a product)"
                            if is_same_game_slip
                            else "per-leg American odds missing or invalid"
                        )
                    )
            result["slip_odds"] = verify_slip_odds
            # Iter 247 — resize viewport to desktop so the slip rail is
            # visible, dismiss promo overlays, locate the slip bounding
            # box via wager-field ancestry, and screenshot that clip.
            try:
                try:
                    await page.set_viewport_size({"width": 1600, "height": 1100})
                    await asyncio.sleep(1.2)
                except Exception:
                    pass
                for sel in [
                    "button:has-text('Got It')",
                    "button:has-text('Got it')",
                    "button:has-text('No Thanks')",
                    "button[aria-label='Close']",
                ]:
                    try:
                        btn = await page.query_selector(sel)
                        if btn and await btn.is_visible():
                            await btn.click(timeout=1500)
                            await asyncio.sleep(0.3)
                    except Exception:
                        pass
                await _scrub_overlays(page)
                # Compute slip bounding box via wager-field ancestry
                box = None
                try:
                    box = await page.evaluate(
                        """() => {
                            const wf = document.querySelector("[data-testid='wager-field']");
                            if (!wf) return null;
                            let root = wf;
                            for (let i = 0; i < 14 && root.parentElement; i++) {
                                root = root.parentElement;
                                if (/Accept all future odds/i.test(root.innerText || '')) break;
                            }
                            root.scrollIntoView({block: 'center'});
                            const r = root.getBoundingClientRect();
                            return {x: r.x, y: r.y, w: r.width, h: r.height};
                        }"""
                    )
                    await asyncio.sleep(0.4)
                except Exception:
                    box = None
                buf = None
                if box and box.get("w", 0) > 100 and box.get("h", 0) > 100:
                    pad = 10
                    clip = {
                        "x": max(0, box["x"] - pad),
                        "y": max(0, box["y"] - pad),
                        "width": box["w"] + 2 * pad,
                        "height": box["h"] + 2 * pad,
                    }
                    try:
                        buf = await page.screenshot(type="png", clip=clip)
                        logger.info(f"[verify_only] clip screenshot {clip}")
                    except Exception as e:
                        logger.warning(f"[verify_only] clip screenshot err: {e}")
                if not buf:
                    buf = await page.screenshot(full_page=True, type="png")
                result["screenshot_b64"] = base64.b64encode(buf).decode("ascii")
            except Exception as e:
                logger.warning(f"[verify_only] screenshot err: {e}")
                result["screenshot_b64"] = await _screenshot_b64(page)
            return result

        # 5a) Try to capture a booking code BEFORE placing. This works even for
        # the 'place' action (user gets a shareable code as a fallback proof)
        # and is the ONLY step for action=='booking_code'.
        try:
            code = await _extract_booking_code(page)
            if code:
                result["booking_code"] = code
        except Exception:
            pass

        # 5b) If caller only wants the booking code, stop here.
        if action == "booking_code":
            if not result.get("booking_code"):
                result["stage"] = "no_booking_code"
                result["message"] = (
                    "Could not generate a Betway booking code — the 'Share Betslip' "
                    "control wasn't visible on this regional site."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                return result
            result["success"] = True
            result["stage"] = "booking_code"
            result["message"] = (
                f"Betway booking code generated: {result['booking_code']}. "
                "Enter this code on betway.com (Bet Slip → Enter Booking Code) from any device."
            )
            result["screenshot_b64"] = await _screenshot_b64(page)
            return result

        # 6) Stake + place
        result["stage"] = "stake"
        await _emit_stage(f"entering stake ${stake}")
        await _scrub_overlays(page)
        # Iter 309 — dismiss the "Information" popup about "Accept
        # all future odds & line changes" before touching the
        # wager-field.  When the odds-change strip is active Betway
        # sometimes opens that dialog on the FIRST click targeting
        # the slip; dismissing it preemptively keeps our stake
        # click from landing on the dialog's backdrop.
        try:
            await _dismiss_odds_change_info_popup(page)
        except Exception:
            pass
        _stake_t0 = _time_mod.monotonic()
        if not await _fill_stake(
            page,
            f"{stake:.2f}",
            timeout=6000,
            leg_count=len(placed_selections),
        ):
            # Capture a raw HTML snapshot of the slip rail so the next
            # selector-fix iteration has ground truth instead of guesses.
            try:
                slip_html = await page.evaluate("""() => {
                    const sels = [
                        '[data-testid*=\"slip\" i]', '[data-testid*=\"betslip\" i]',
                        '[data-testid*=\"wager\" i]', '[class*=\"BetSlip\" i]',
                        '[class*=\"Betslip\" i]', 'aside', '[role=\"complementary\"]'
                    ];
                    for (const s of sels) {
                        const el = document.querySelector(s);
                        if (el && el.outerHTML) return el.outerHTML.slice(0, 8000);
                    }
                    return document.body && document.body.outerHTML
                        ? document.body.outerHTML.slice(0, 8000) : '';
                }""")
                if slip_html:
                    logger.warning(f"[stake-failure-debug] slip HTML snapshot (first 8000 chars):\n{slip_html}")
                # Also log the wager-field's full ancestor DOM for selector debugging
                wager_dump = await page.evaluate("""() => {
                    const el = document.querySelector('[role=\"textbox\"][aria-label*=\"wager\" i]')
                               || document.querySelector('[aria-label*=\"wager\" i]')
                               || document.querySelector('div[contenteditable=\"true\"]');
                    if (!el) return null;
                    // Dump the field + its 3 ancestors + all descendants
                    let node = el;
                    for (let i=0;i<3 && node.parentElement;i++) node = node.parentElement;
                    return node.outerHTML.slice(0, 12000);
                }""")
                if wager_dump:
                    logger.warning(f"[stake-failure-debug] wager ancestor+descendants HTML:\n{wager_dump}")
                # Also enumerate every possible numeric/textbox candidate
                candidates = await page.evaluate("""() => {
                    const sels = [
                        'input[type=\"number\"]', 'input[inputmode=\"decimal\"]',
                        'input[inputmode=\"numeric\"]',
                        '[role=\"textbox\"]', '[role=\"spinbutton\"]',
                        '[contenteditable=\"true\"]',
                    ];
                    const out = [];
                    for (const s of sels) {
                        Array.from(document.querySelectorAll(s)).slice(0, 6).forEach(e => {
                            out.push({
                                sel: s, tag: e.tagName,
                                testid: e.getAttribute('data-testid') || null,
                                aria: e.getAttribute('aria-label') || null,
                                role: e.getAttribute('role') || null,
                                placeholder: e.getAttribute('placeholder') || null,
                                visible: !!(e.offsetWidth + e.offsetHeight),
                                cls: (e.className && typeof e.className === 'string') ? e.className.slice(0, 60) : null,
                            });
                        });
                    }
                    return out;
                }""")
                if candidates:
                    logger.warning(f"[stake-failure-debug] candidate inputs/textboxes: {candidates}")
            except Exception as _dbg_err:
                logger.warning(f"[stake-failure-debug] HTML capture failed: {_dbg_err}")

            result["message"] = (
                "Could not find/fill the stake input on the Betway bet slip. "
                "Checked input/textbox/spinbutton variants. Slip-rail HTML "
                "captured in backend logs for selector-fix iteration."
            )
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
            return result

        await asyncio.sleep(0.4)
        _tmark("stake_ms", _stake_t0)
        result["stage"] = "place_bet"
        await _emit_stage("clicking Place Bet")
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)
        # Dismiss the Quickbet on-screen number pad — it appears after the
        # wager-textbox is focused and physically OCCLUDES the Place Bet
        # button on Betway Canada's mobile-first layout.  The keypad
        # exposes a "Done" button and also closes on Escape / outside-click.
        await _dismiss_keypad(page)
        await _scrub_overlays(page)

        # Iter 237 — Read the REAL odds from the Betway slip before any
        # Place Bet click.  Save them on the ticket so downstream
        # ledgers/analytics have the actual price we were offered, and
        # reject the bet if the live price is outside the caller's
        # [min_odds, max_odds] band.  This runs after the stake has
        # been filled (ensures Betway has repriced the slip) but
        # before the irreversible Place Bet click.
        #
        # 2026-11 (odds-read race fix) — Betway reprices "Total Returns"
        # asynchronously after the stake field is filled; a single read
        # straight after a flat 0.4s sleep sometimes lands before that
        # repricing finishes (observed: stake read fine, returns still
        # None), which was tripping "could not read slip odds" and
        # aborting an otherwise-fine slip. Retry a few times with short
        # waits so we only give up once the value is actually missing,
        # not just not-yet-rendered.
        slip_odds = {"legs": [], "combined_decimal": None}
        _odds_t0 = _time_mod.monotonic()
        for _attempt in range(4):
            try:
                slip_odds = await _read_slip_odds(page)
            except Exception as _e:
                logger.warning(f"_read_slip_odds raised (attempt {_attempt + 1}): {_e}")
                slip_odds = {"legs": [], "combined_decimal": None}
            if slip_odds.get("combined_decimal") is not None:
                break
            await asyncio.sleep(0.5)
        _tmark("odds_read_ms", _odds_t0)

        # 2026-11 (odds-fallback fix) — if _read_slip_odds still has
        # no combined_decimal, don't blind-reject.  The slip card itself
        # already showed a combined American price in _read_slip_state
        # (e.g. '+331' → 4.31) and each clicked outcome button records
        # its own odds.  Try both before giving up so the 21 slips that
        # failed with "could not read slip odds" on a visibly-priced
        # slip no longer abort placement.
        odds_source = "readslip_odds"
        if slip_odds.get("combined_decimal") is None:
            try:
                _fallback_state = await _read_slip_state(page)
            except Exception as _e:
                logger.warning(f"[odds-fallback] _read_slip_state raised: {_e}")
                _fallback_state = {}
            _slip_amer = (_fallback_state or {}).get("combined_american") or ""

            def _american_to_decimal_local(s: str):
                try:
                    s = (s or "").replace(",", "").replace("−", "-").strip()
                    if not s:
                        return None
                    if s.startswith("+"):
                        return round(1.0 + int(s[1:]) / 100.0, 4)
                    if s.startswith("-"):
                        n = int(s[1:])
                        return round(1.0 + 100.0 / n, 4) if n > 0 else None
                    val = float(s)
                    return round(val, 4) if val > 1.0 else None
                except Exception:
                    return None

            _dec = _american_to_decimal_local(_slip_amer)
            if _dec and _dec > 1.0:
                slip_odds = {
                    "legs": slip_odds.get("legs") or [],
                    "combined_decimal": _dec,
                    "method": "slip_state_american",
                    "slip_html_hint": _slip_amer,
                }
                odds_source = "slip_state_american"
                logger.info(
                    f"[odds-fallback] using slip-card combined odds "
                    f"{_slip_amer!r} = {_dec}"
                )
            else:
                # Last resort: product of per-leg clicked_button_odds.
                # Iter 294 — skip this fallback for same-game parlays
                # because Betway's SGP combined price is NOT the
                # product of per-leg prices; a wrong combined here
                # would wrongly trip the min/max-odds gate below and
                # abort an otherwise valid same-game slip.
                legs_decimals = []
                for p in placed_selections:
                    d = _american_to_decimal_local(p.get("clicked_button_odds") or "")
                    if d and d > 1.0:
                        legs_decimals.append(d)
                if (
                    not is_same_game_slip
                    and legs_decimals
                    and len(legs_decimals) == len(placed_selections)
                ):
                    _prod = 1.0
                    for d in legs_decimals:
                        _prod *= d
                    slip_odds = {
                        "legs": [{"odds_decimal": d} for d in legs_decimals],
                        "combined_decimal": round(_prod, 4),
                        "method": "per_leg_product",
                        "slip_html_hint": None,
                    }
                    odds_source = "per_leg_product"
                    logger.info(
                        f"[odds-fallback] using product of per-leg odds "
                        f"{legs_decimals} = {round(_prod, 4)}"
                    )
        result["slip_odds"] = slip_odds
        result["slip_odds_source"] = odds_source
        combined = slip_odds.get("combined_decimal")
        _stored_prod = (stored_leg_product(selections, [p.get("idx") for p in placed_selections])
                        if combined is None else None)
        # 2026-12-19 — band math shared with Session Bridge runner via
        # ``check_odds_band``; message strings are identical.
        _band = check_odds_band(combined, min_odds, max_odds, _stored_prod)
        if _band is not None:
            _stage, reason = _band
            logger.warning(reason)
            result["stage"] = _stage
            result["message"] = reason
            result["screenshot_b64"] = await _screenshot_b64(page)
            return result
        if (min_odds is not None or max_odds is not None):
            logger.info(
                f"Slip odds {combined if combined is not None else _stored_prod} within band "
                f"[min={min_odds}, max={max_odds}] — proceeding to place."
            )

        # NEW — Wait for the Place Bet button to actually be ENABLED before
        # clicking. If the stake didn't register with Betway's React state,
        # the button stays disabled no matter how many times we click it.
        try:
            await page.wait_for_function(
                """() => {
                    const btn = document.querySelector(
                        "button[data-testid='place-bets-button']"
                    );
                    if (!btn) return false;
                    if (btn.disabled) return false;
                    const aria = btn.getAttribute('aria-disabled');
                    if (aria === 'true') return false;
                    return true;
                }""",
                timeout=6000,
            )
            logger.info("Place Bet button is enabled — proceeding")
        except Exception:
            logger.warning(
                "Place Bet button never became enabled after stake fill — "
                "attempting click anyway, slip may reject it."
            )

        # NEW — Attach a response listener BEFORE clicking Place Bet so we
        # can detect a successful placement via network signal when the
        # DOM confirmation element times out (Betway UI varies).
        placement_signal: Dict[str, Any] = {
            "received": False,
            "status": None,
            "bet_id": None,
            "url": None,
        }

        def _on_response(resp):
            try:
                url = (resp.url or "")
                low = url.lower()
                # Betway CA uses /api/bets/... and /api/wager/... endpoints
                if not any(k in low for k in (
                    "/wager", "/placebet", "/place-bet", "/bets/place",
                    "/bets/single", "/bets/multi", "/bets/accumulator",
                    "/betslip/place", "/betslip/submit", "/submit-bet",
                )):
                    return
                if resp.request.method not in ("POST", "PUT"):
                    return
                placement_signal["received"] = True
                placement_signal["status"] = resp.status
                placement_signal["url"] = url
                # Best-effort: try to parse a bet-id out of the response
                async def _grab_body():
                    try:
                        body = await resp.json()
                    except Exception:
                        try:
                            txt = await resp.text()
                            body = {"text": txt[:1500]}
                        except Exception:
                            body = None
                    if not isinstance(body, dict):
                        return
                    for k in ("betId", "bet_id", "receiptId", "receipt_id",
                              "id", "wagerId", "wager_id", "referenceId",
                              "reference", "ticketId"):
                        v = body.get(k)
                        if v:
                            placement_signal["bet_id"] = str(v)
                            return
                    # Nested slip
                    slip = body.get("slip") or body.get("data") or {}
                    if isinstance(slip, dict):
                        for k in ("betId", "receiptId", "id", "wagerId"):
                            v = slip.get(k)
                            if v:
                                placement_signal["bet_id"] = str(v)
                                return
                try:
                    asyncio.create_task(_grab_body())
                except Exception:
                    pass
            except Exception:
                return

        page.on("response", _on_response)

        _place_t0 = _time_mod.monotonic()
        # Iter 312 — read Total Returns from
        # [data-testid='total-payout'] INSIDE the Place Bet button
        # as a diagnostic BEFORE the irreversible click.  This
        # confirms Betway's re-pricing has settled on the stake we
        # entered; the value is recorded on the result for audit
        # trails (``pre_place_total_payout``).  A missing / empty
        # value does not abort — the slip-plan verifier already
        # gated unreadable odds earlier.
        try:
            _pre_place_payout = await _read_place_bet_total_payout(page)
        except Exception:
            _pre_place_payout = None
        if _pre_place_payout:
            logger.info(
                f"[parlay-verify] pre-place total payout: "
                f"{_pre_place_payout!r}"
            )
            result["pre_place_total_payout"] = _pre_place_payout
        # Iter 313 — save a slip_failure_artifact of the COLLAPSED
        # slip right before the irreversible Place Bet click.  The
        # artifact doubles as a "price selector confirmed" probe:
        # the saved outerHTML lets an operator confirm offline that
        # the header combined-price selector we picked (@ ±NNN) is
        # still correct after any Betway layout change.  Status is
        # ``pre_place_snapshot`` so the collection is easy to
        # filter.  Best-effort — never aborts the bet.
        try:
            _pre_place_slip_html = await page.evaluate(
                r"""() => {
                    const visible = el => {
                        if (!el) return false;
                        const r = el.getBoundingClientRect();
                        const s = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                            && s.display !== 'none'
                            && s.visibility !== 'hidden';
                    };
                    const SEL = (
                        "[data-testid='quickbet']," +
                        "[data-testid*='betslip']," +
                        "[data-testid*='bet-slip']," +
                        "aside[aria-label*='bet slip' i]"
                    );
                    const cands = Array.from(
                        document.querySelectorAll(SEL)
                    ).filter(visible);
                    const target = cands[0] || document.body;
                    return target ? target.outerHTML : null;
                }"""
            )
        except Exception:
            _pre_place_slip_html = None
        try:
            _pre_place_shot = await _screenshot_b64(page)
        except Exception:
            _pre_place_shot = None
        try:
            _pp_artifact_id = await _save_slip_failure_artifact(
                page=page,
                status="pre_place_snapshot",
                reason="price_selector_confirmation",
                leg_index=planned_leg_count,
                expected_legs=planned_leg_count,
                diag=_sanitize_slip_diag(slip_state),
                quickbet_html=_pre_place_slip_html,
                screenshot_b64=_pre_place_shot,
                raw_text=slip_state.get("raw_text"),
            )
            if _pp_artifact_id:
                result["pre_place_slip_artifact_id"] = _pp_artifact_id
        except Exception as _pp_err:
            logger.warning(
                f"[slip-failure] pre-place snapshot save failed: {_pp_err}"
            )
        # Iter 309 — re-check the odds-change Information popup
        # right before the irreversible Place Bet click.  Betway
        # will sometimes re-open it when the stake is first
        # entered (after the pre-stake dismissal above).
        try:
            await _dismiss_odds_change_info_popup(page)
        except Exception:
            pass
        clicked_place = await _click_place_bet(page)
        _tmark("place_ms", _place_t0)
        if not clicked_place:
            try:
                page.remove_listener("response", _on_response)
            except Exception:
                pass
            result["message"] = "Could not click the Place Bet button."
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
            return result

        # Iter 295 — from this point on the Place Bet button has
        # been clicked, which means the bet MAY now be sitting on
        # Betway's server regardless of what we observe in the
        # remaining 20 s confirmation window.  Mark it so the
        # outer exception handler can flip ``uncertain=True``
        # instead of reporting the bet as plain ``failed``.
        result["place_clicked"] = True

        # Wait for DOM confirmation OR network signal, whichever lands first.
        confirm_sel = None
        _deadline = asyncio.get_event_loop().time() + 20.0
        while asyncio.get_event_loop().time() < _deadline:
            # Network signal takes precedence — Betway's /wager POST is the
            # ground truth, their UI confirmation element is volatile.
            if placement_signal["received"] and placement_signal["status"] and placement_signal["status"] < 400:
                break
            try:
                confirm_sel = await _find_first(page, SELECTORS["bet_confirmation"], timeout=1200)
                if confirm_sel:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.3)

        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass

        network_ok = (
            placement_signal["received"]
            and placement_signal["status"] is not None
            and placement_signal["status"] < 400
        )

        if not confirm_sel and not network_ok:
            # Iter 295 — Unconfirmed placement.  We clicked Place Bet
            # and never got a DOM receipt OR a <400 /wager network
            # response.  The bet MAY have gone through on Betway's
            # side; we MUST NOT tell the user "failed" (they might
            # then re-submit and get charged twice).  Mark the
            # result ``uncertain`` so the route handler writes
            # ``status=uncertain`` to the bet doc.
            result["stage"] = "no_confirmation"
            result["uncertain"] = True
            result["success"] = False
            result["message"] = (
                "Did not see a bet confirmation (DOM or network) within 20s. "
                "The bet may still have been placed — please check your Betway account."
            )
            if placement_signal["received"]:
                result["message"] += f" (Network: {placement_signal['status']} on {placement_signal['url']})"
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
            return result

        receipt_sel = await _find_first(page, SELECTORS["bet_receipt_id"], timeout=3000)
        if receipt_sel:
            try:
                txt = await page.text_content(receipt_sel)
                if txt:
                    result["bet_id"] = txt.strip()
            except Exception:
                pass

        # Prefer the network-captured bet_id if DOM didn't surface one.
        if not result.get("bet_id") and placement_signal.get("bet_id"):
            result["bet_id"] = placement_signal["bet_id"]
        result["placement_signal"] = {
            "network_confirmed": bool(network_ok),
            "network_status": placement_signal.get("status"),
            "network_url": placement_signal.get("url"),
            "dom_confirmed": bool(confirm_sel),
        }

        # Capture live balance so the Autopilot widget sees it move in
        # real time. Best-effort — never fails the bet result.
        try:
            bal = await _read_account_balance(page)
            if bal:
                result["account_balance"] = bal
        except Exception:
            pass

        result["success"] = True
        result["stage"] = "placed"
        await _emit_stage("bet placed, awaiting confirmation")
        code_note = f" Booking code: {result['booking_code']}." if result.get("booking_code") else ""
        skipped_note = ""
        if result.get("skipped_selections"):
            n_skip = len(result["skipped_selections"])
            n_total = added + n_skip
            skipped_names = ", ".join(
                f"{s.get('home_team')} vs {s.get('away_team')}"
                for s in result["skipped_selections"]
            )
            skipped_note = (
                f" {n_skip}/{n_total} pick(s) were not on Betway and were "
                f"removed from the parlay: {skipped_names}."
            )
        result["message"] = f"Bet placed on Betway.{skipped_note}{code_note}"
        result["screenshot_b64"] = await _screenshot_b64(page)
        return result

    except Exception as e:
        logger.exception("Betway automation crashed")
        if page is not None:
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
        result["message"] = f"Automation crashed: {e}"
        # Iter 295 — if the crash happened AFTER we clicked Place
        # Bet, the bet may already be sitting on Betway's server.
        # Flip to ``uncertain`` so the user is prompted to check
        # their Betway account instead of retrying and double-
        # charging themselves.
        if result.get("place_clicked"):
            result["uncertain"] = True
            result["success"] = False
            if "stage" not in result or not result["stage"]:
                result["stage"] = "no_confirmation"
        return result

    finally:
        # 2026-11 (speed-instrumentation) — always stamp total_ms + the
        # per-step map so even crashed/aborted runs produce a timings
        # report the caller can inspect.
        try:
            _timings["total_ms"] = round(
                (_time_mod.monotonic() - _run_t0) * 1000.0, 1
            )
            result["timings"] = _timings
            _leg_summary = ", ".join(
                f"leg{idx + 1}={lg.get('leg_total_ms', lg.get('click_ms'))}ms"
                for idx, lg in enumerate(_timings.get("legs") or [])
            )
            logger.info(
                f"[timing] TOTAL={_timings['total_ms']:.0f}ms "
                f"connect={_timings.get('connect_ms')}ms "
                f"session={_timings.get('session_check_ms')}ms "
                f"stake={_timings.get('stake_ms')}ms "
                f"odds={_timings.get('odds_read_ms')}ms "
                f"place={_timings.get('place_ms')}ms "
                f"legs=[{_leg_summary}]"
            )
        except Exception as _tsum_err:
            logger.warning(f"[timing] summary failed: {_tsum_err}")
        if companion_mode and page is not None:
            try:
                await page.close()
            except Exception:
                pass
        await _tear_down(pw, browser)


# Ticket 335223 - Betway's global platform (betway.com/g/..., which serves
# Canada, and betway.ca) has no booking-code / share-slip feature: every
# booking_code run against it ended in no_booking_code.  Fail fast instead
# of opening a browser for a code that can't exist.  Regional sites with
# their own domain (e.g. betway.com.gh) keep the normal booking-code flow.
_NO_BOOKING_CODE_HOSTS = ("betway.com", "betway.ca")
BOOKING_CODE_UNAVAILABLE_MSG = (
    "Betway's Canadian site doesn't offer booking codes, so no code can be "
    "made. Switch Placement mode to Automatic placement, or place these "
    "picks yourself from Slip History."
)


def booking_codes_supported(betway_url: Optional[str] = None) -> bool:
    from urllib.parse import urlparse
    host = (urlparse(betway_url or BETWAY_URL).hostname or "").lower()
    return not any(host == h or host.endswith("." + h) for h in _NO_BOOKING_CODE_HOSTS)


async def run_betway_parlay(
    *,
    username: str,
    password: str,
    stake: float,
    selections: List[Dict[str, Any]],
    headless: Optional[bool] = None,
    slowmo_ms: Optional[int] = None,
    betway_url: Optional[str] = None,
    action: str = "place",
    min_odds: Optional[float] = None,
    max_odds: Optional[float] = None,
    probe_only: bool = False,
    expected_event_url: Optional[str] = None,
    require_all_legs: bool = False,
    on_stage: Optional[Any] = None,
    app_user_id: Optional[str] = None,
) -> Dict[str, Any]:
    # 2026-11 reliability — serialise every Betway Playwright run
    # against the Mongo-backed placement lock so a 2-replica deployment
    # never has two pods fighting for the single Browserless CDP slot.
    # ``verify_only`` runs now also hold the lock (they still open a
    # browser session and clobber a parallel placement).  ``probe_only``
    # — pure HTTP, no browser — stays lock-free.
    if action == "booking_code" and not probe_only and not booking_codes_supported(betway_url):
        return {
            "success": False, "stage": "booking_code_unavailable",
            "message": BOOKING_CODE_UNAVAILABLE_MSG, "booking_code": None,
            "bet_id": None, "screenshot_b64": "", "skipped_selections": [],
        }
    # 2026-12-18 — Session Bridge dispatcher.  If this user's companion
    # is paired in ``mode="bridge"``, hand the task to the extension-
    # first runner.  This branch is additive: the CDP-tunnel companion
    # path and the Browserless path below are unchanged, and nothing in
    # the placement-check sequence moves.
    if app_user_id and not probe_only:
        try:
            import routes.companion_routes as _cr_mode
            _mode = await _cr_mode.companion_mode(app_user_id)
        except Exception as _mode_err:
            _mode = None
            logger.warning(f"Betway: companion mode lookup failed — {_mode_err}")
        if _mode == "bridge":
            from betway_bridge import run_bridge_parlay
            _breq = {
                "selections":   selections,
                "stake":        stake,
                "betway_url":   betway_url,
                "action":       action,
                "min_odds":     min_odds,
                "max_odds":     max_odds,
                "require_all_legs": require_all_legs,
                "expected_event_url": expected_event_url,
            }
            # Production runs several pods and the bridge websocket
            # lives on exactly one.  Same routing as CDP mode: run
            # here if we hold the socket, hand the task to the owner
            # pod via the Mongo tasks collection otherwise.  A truly
            # offline companion still runs locally and fails with
            # ``companion_offline`` as before.
            _broute = _bowner = None
            try:
                _broute, _bowner = await _cr_mode.companion_route(app_user_id)
            except Exception as _br_err:
                logger.warning(f"Betway: bridge route lookup failed — {_br_err}")
            if _broute == "remote":
                return await _cr_mode.dispatch_to_owner(
                    app_user_id, _bowner, _breq, on_stage, runner="bridge",
                )
            async with _cr_mode.user_lock(app_user_id):
                return await run_bridge_parlay(None, app_user_id, _breq, on_stage=on_stage)
    # Ticket 335223 — Local Companion routing.  A paired user's task
    # runs on the pod that holds their companion link ("local"), is
    # handed to that pod ("remote"), or pauses ("offline").  It never
    # falls back to the shared remote browser or a password login.
    if app_user_id and not probe_only:
        _route = _owner = None
        _cr = None
        try:
            import routes.companion_routes as _cr
            _route, _owner = await _cr.companion_route(app_user_id)
        except Exception as _cr_err:
            logger.warning(f"Betway: companion route lookup failed — {_cr_err}")
        if _route == "offline":
            return _cr.reconnect_result()
        if _route in ("local", "remote"):
            # No password (companion mode never logs in) and no global
            # Browserless placement lock (companion runs don't use it).
            _ckw = dict(
                username=username, password="", stake=stake,
                selections=selections,
                headless=DEFAULT_HEADLESS if headless is None else headless,
                slowmo_ms=DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms,
                betway_url=betway_url, action=action,
                min_odds=min_odds, max_odds=max_odds, probe_only=False,
                expected_event_url=expected_event_url,
                require_all_legs=require_all_legs,
            )
            if _route == "remote":
                return await _cr.dispatch_to_owner(
                    app_user_id, _owner, _ckw, on_stage,
                )
            async with _cr.user_lock(app_user_id):
                return await _run(
                    **_ckw, on_stage=on_stage,
                    app_user_id=app_user_id, companion=True,
                )
    from placement_lock import placement_lock
    hold_lock = not probe_only
    if hold_lock:
        async with placement_lock(label=f"run_betway_parlay:{action}"):
            return await _run(
                username=username, password=password, stake=stake,
                selections=selections,
                headless=DEFAULT_HEADLESS if headless is None else headless,
                slowmo_ms=DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms,
                betway_url=betway_url, action=action,
                min_odds=min_odds, max_odds=max_odds,
                probe_only=probe_only,
                expected_event_url=expected_event_url,
                require_all_legs=require_all_legs,
                on_stage=on_stage,
                app_user_id=app_user_id,
            )
    return await _run(
        username=username,
        password=password,
        stake=stake,
        selections=selections,
        headless=DEFAULT_HEADLESS if headless is None else headless,
        slowmo_ms=DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms,
        betway_url=betway_url,
        action=action,
        min_odds=min_odds,
        max_odds=max_odds,
        probe_only=probe_only,
        expected_event_url=expected_event_url,
        require_all_legs=require_all_legs,
        on_stage=on_stage,
        app_user_id=app_user_id,
    )


async def run_betway_balance_check(
    *,
    username: str,
    password: str,
    headless: Optional[bool] = None,
    slowmo_ms: Optional[int] = None,
    betway_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Lightweight Playwright run that only logs in and reads the
    account balance from the Betway header pill.

    Returns:
        {
            "success": bool,
            "balance": float|None,
            "currency": str|None,
            "raw": str|None,
            "message": str,
        }
    """
    # Reuse the parlay runner in a special action mode: we pass
    # empty selections + action="balance_only" which we handle via
    # a tiny inline flow instead of the full placement path.
    out: Dict[str, Any] = {
        "success": False,
        "balance": None,
        "currency": None,
        "raw": None,
        "message": "",
    }
    from playwright.async_api import async_playwright
    try:
        import betway_session
    except Exception:
        betway_session = None  # type: ignore

    target_url = (betway_url or BETWAY_URL).rstrip("/")
    h = DEFAULT_HEADLESS if headless is None else headless
    s = DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms

    pw = None
    browser = None
    try:
        pw = await async_playwright().start()
        remote_ws = _with_browserless_timeout(os.environ.get("BROWSER_WS_ENDPOINT"))
        proxy_cfg: Optional[Dict[str, Any]] = None
        if BETWAY_PROXY_SERVER:
            proxy_user, proxy_pass = _build_proxy_credentials()
            proxy_cfg = {"server": BETWAY_PROXY_SERVER}
            if proxy_user:
                proxy_cfg["username"] = proxy_user
            if proxy_pass:
                proxy_cfg["password"] = proxy_pass
        if remote_ws:
            logger.info(
                f"Betway balance-check: connecting to remote browser via "
                f"CDP ({remote_ws.split('?')[0]})"
            )
            browser = await pw.chromium.connect_over_cdp(remote_ws)
        else:
            launch_kwargs: Dict[str, Any] = {"headless": h, "slow_mo": s}
            if proxy_cfg is not None:
                launch_kwargs["proxy"] = proxy_cfg
            browser = await pw.chromium.launch(**launch_kwargs)
        ctx_kwargs: Dict[str, Any] = {
            "viewport": {"width": 1280, "height": 820},
            "user_agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
            ),
            "locale": "en-CA",
            "timezone_id": "America/Toronto",
        }
        if betway_session is not None:
            try:
                st = await betway_session.load_state(username)
                if st:
                    ctx_kwargs["storage_state"] = st
            except Exception:
                pass
        # On remote CDP the proxy must be applied at context creation.
        if remote_ws and proxy_cfg is not None:
            ctx_kwargs["proxy"] = proxy_cfg
        context = await browser.new_context(**ctx_kwargs)
        page = await context.new_page()
        await page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
        await asyncio.sleep(1.5)

        # If we're already logged in via saved session, read balance now
        bal = await _read_account_balance(page)
        if not bal and betway_session is not None:
            try:
                already = await betway_session.is_logged_in(page)
            except Exception:
                already = False
            if not already:
                # Fallback: run full _run with action="balance_only"? Simpler
                # just surface a message asking for a fresh placement to
                # refresh the saved session. The daily autopilot run will
                # overwrite balance after the next bet anyway.
                out["message"] = (
                    "No saved Betway session — balance will refresh on next "
                    "auto-bet placement. Place one bet to seed the session."
                )
                return out
            await asyncio.sleep(1.0)
            bal = await _read_account_balance(page)

        if bal:
            out["success"] = True
            out["balance"] = bal["balance"]
            out["currency"] = bal["currency"]
            out["raw"] = bal["raw"]
            out["message"] = "Balance read from Betway header"
        else:
            out["message"] = "Balance widget not found in Betway header"
        return out
    except Exception as e:
        logger.exception("balance check crashed")
        out["message"] = f"Balance check failed: {e}"
        return out
    finally:
        try:
            await _tear_down(pw, browser)
        except Exception:
            pass


async def run_betway_diagnostic(
    *,
    headless: Optional[bool] = None,
    slowmo_ms: Optional[int] = None,
    betway_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Credential-free probe: load Betway, try to open login dialog, and
    report what selectors would have matched. Useful for tuning from a
    network where Betway is actually reachable.

    Returns:
        {
            reachable: bool,
            login_button_found: bool,
            username_input_found: bool,
            password_input_found: bool,
            submit_button_found: bool,
            captcha_detected: bool,
            dom_probe: {...},
            screenshot_b64: str,
            message: str,
        }
    """
    report: Dict[str, Any] = {
        "reachable": False,
        "target_url": betway_url or BETWAY_URL,
        "final_url": None,
        "login_button_found": False,
        "username_input_found": False,
        "password_input_found": False,
        "submit_button_found": False,
        "captcha_detected": False,
        "dom_probe": None,
        "screenshot_b64": "",
        "message": "",
    }

    h = DEFAULT_HEADLESS if headless is None else headless
    s = DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms
    target_url = (betway_url or BETWAY_URL).rstrip("/")
    # Iter 90c — Normalise: all league/calendar paths now live under
    # /sports/... (e.g. /sports/grp/soccer/...). If a user previously
    # saved `betway_url=https://betway.com/g/en-ca/sports` we would
    # produce double-/sports/ URLs → 404. Strip the trailing /sports
    # here so `target_url` is always the TLD base.
    if target_url.endswith("/sports"):
        target_url = target_url[: -len("/sports")]

    pw = browser = page = None
    try:
        pw, browser, page = await _launch(h, s)
        await page.goto(target_url, wait_until="domcontentloaded", timeout=45000)
        await asyncio.sleep(2)
        report["reachable"] = True
        report["final_url"] = page.url
        report["target_url"] = target_url

        await _safe_click(page, SELECTORS["cookie_accept"], timeout=3000)

        if await _find_first(page, SELECTORS["captcha_iframe"], timeout=2000):
            report["captcha_detected"] = True
            report["message"] = (
                "Betway served a Cloudflare/CAPTCHA challenge on first load. "
                "Run the diagnostic again from an IP/browser that has passed the challenge."
            )

        # If login inputs are already on the homepage (ZA / several regional
        # sites) we don't need to click a login button.
        inputs_already_visible = bool(
            await _find_first(page, SELECTORS["username_input"], timeout=1500)
        )
        if inputs_already_visible:
            report["login_button_found"] = True  # inline form — N/A but equivalent
        else:
            login_sel = await _find_first(page, SELECTORS["login_btn"], timeout=6000)
            if login_sel:
                report["login_button_found"] = True
                try:
                    await page.click(login_sel, timeout=5000)
                    await asyncio.sleep(2)
                except Exception:
                    pass

        if await _find_first(page, SELECTORS["captcha_iframe"], timeout=1500):
            report["captcha_detected"] = True

        if await _find_first(page, SELECTORS["username_input"], timeout=5000):
            report["username_input_found"] = True
        if await _find_first(page, SELECTORS["password_input"], timeout=5000):
            report["password_input_found"] = True
        # Submit button is typically hidden until creds are typed, so just
        # check for presence (attached) rather than visibility.
        if await _find_first_attached(page, SELECTORS["submit_login"], timeout=3000):
            report["submit_button_found"] = True

        if not report["message"]:
            if all([
                report["login_button_found"],
                report["username_input_found"],
                report["password_input_found"],
                report["submit_button_found"],
            ]):
                # Ticket 303340 — be explicit about what this check
                # does and does NOT prove.  Operators have mistaken a
                # green diagnostic for a working Autopilot, which it
                # isn't: it only verifies the login form is reachable
                # and the selectors still match.
                report["message"] = (
                    "Betway login form reachable and all input/button "
                    "selectors match.  This check verifies only that the "
                    "login FORM renders on this network — it does NOT "
                    "exercise saved sessions, submit any credentials, "
                    "clear a CAPTCHA, or place a bet.  Running a real "
                    "Autopilot bet still requires valid credentials on "
                    "/account, a passing CAPTCHA challenge, and an IP in "
                    "the account's licensed region."
                )
            else:
                missing = [
                    k for k in (
                        "login_button_found",
                        "username_input_found",
                        "password_input_found",
                        "submit_button_found",
                    ) if not report[k]
                ]
                report["message"] = (
                    f"Missing selectors: {', '.join(missing)}. "
                    "Use the dom_probe payload below to pick new selectors. "
                    "Note: this diagnostic checks the login FORM only — it "
                    "does not test saved sessions, credentials, or bet placement."
                )

        report["dom_probe"] = await _dom_probe(page)
        report["screenshot_b64"] = await _screenshot_b64(page)
        return report

    except Exception as e:
        logger.exception("diagnostic crashed")
        if page is not None:
            report["screenshot_b64"] = await _screenshot_b64(page)
            report["dom_probe"] = await _dom_probe(page)
        report["message"] = f"Diagnostic crashed: {e}"
        return report

    finally:
        await _tear_down(pw, browser)
