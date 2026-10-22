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
import base64
import logging
import os
import sys
import re
import unicodedata
import uuid
from typing import Dict, Any, List, Optional, Tuple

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
    r"FC|F\.C\.|CF|C\.F\.|FK|F\.K\.|SC|S\.C\.|AC|A\.C\.|"
    r"AS|A\.S\.|BC|BB|BK|"
    r"United|Utd|City|Town|Club|Sport(s|ing)?|Athletic|"
    r"Calcio|Society|Borough|Reserves?|II|III"
    r")\b\.?",
    flags=re.IGNORECASE,
)


def _normalize_team(name: str) -> str:
    """Lowercase, strip diacritics, drop common club suffixes/prefixes,
    collapse whitespace.  Used purely for fuzzy matching against
    Betway's listing text — never displayed to the user."""
    if not name:
        return ""
    # Strip accents: "Beşiktaş" → "Besiktas", "São Paulo" → "Sao Paulo"
    n = unicodedata.normalize("NFKD", name)
    n = "".join(c for c in n if not unicodedata.combining(c))
    n = n.lower()
    # Drop common club suffixes / generic words
    n = _TEAM_SUFFIXES.sub(" ", n)
    # Collapse non-alphanumeric to single space
    n = re.sub(r"[^a-z0-9]+", " ", n).strip()
    return n


def _team_in_text(team: str, text_lc_normalised: str) -> bool:
    """Return True if the FULL normalised team name appears in the page
    text.  We deliberately do NOT fall back to individual tokens here —
    "Atletico" alone matches BOTH Atletico Madrid and Atletico Ottawa,
    so tokens cause disastrous wrong-match bets.  Use `_score_card_for_match`
    when you need a multi-team check against a specific card."""
    norm = _normalize_team(team)
    if not norm:
        return False
    if norm in text_lc_normalised:
        return True
    # Alias-aware fallback: the source data might say "PSG" while the
    # event page reads "Paris Saint Germain" (or vice-versa).  Also
    # check the canonical form.
    try:
        from team_aliases import canonical_team, _basic_norm
        canon = canonical_team(team)
        if canon and canon in text_lc_normalised:
            return True
        bn = _basic_norm(team)
        if bn and bn in text_lc_normalised:
            return True
    except Exception:
        pass
    return False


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
    "pro league":          "/sports/grp/soccer/belgium/pro-league",
    "belgian pro league":  "/sports/grp/soccer/belgium/pro-league",
    "scottish premiership": "/sports/grp/soccer/scotland/premiership",
    "premiership":         "/sports/grp/soccer/scotland/premiership",
    "2 bundesliga":        "/sports/grp/soccer/germany/2-bundesliga",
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
    "j league":            "/sports/grp/soccer/japan/j-league",          # Betway CA: pre-season gap — URL kept
    "j1 league":           "/sports/grp/soccer/japan/j-league",
    "meiji yasuda j1 league": "/sports/grp/soccer/japan/j-league",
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
    "saudi pro league":    "/sports/grp/soccer/saudi-arabia/professional-league",
    "saudi professional league": "/sports/grp/soccer/saudi-arabia/professional-league",
    "roshn saudi league":  "/sports/grp/soccer/saudi-arabia/professional-league",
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
        "2 bundesliga": "/sports/grp/soccer/germany/2-bundesliga",
        "2. bundesliga": "/sports/grp/soccer/germany/2-bundesliga",
    },
    "france": {
        "ligue 1": "/sports/grp/soccer/france/ligue-1",
        "ligue 2": "/sports/grp/soccer/france/ligue-2",
    },
    "scotland": {
        "premiership": "/sports/grp/soccer/scotland/premiership",
    },
}


# Iter 90c — In-memory dynamic league URL map populated by the Betway
# catalog crawler (`betway_availability._discover_betway_leagues`).
# When `_league_url_path` can't find a hard-coded hit, it consults
# this map so newly-discovered Betway leagues (e.g. "Copa do Brasil
# U20", "Paulista U20") work immediately without hardcoding each one.
# Keys are normalised league names (via `_normalize_team`).
DYNAMIC_LEAGUE_URL_MAP: Dict[str, str] = {}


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
        for key, _ in mp.items():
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
    # Global exact hit
    if norm in _LEAGUE_URL_MAP:
        return _LEAGUE_URL_MAP[norm]
    # Dynamic exact hit — catches freshly discovered leagues.
    if norm in DYNAMIC_LEAGUE_URL_MAP:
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
    if m:
        return m
    # Dynamic substring — last resort.
    m = _best_substring_match(DYNAMIC_LEAGUE_URL_MAP, norm)
    if m:
        return m
    return None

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
}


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


async def _expand_collapsed_slip(page) -> bool:
    """Iter 47 — Betway's Nov 2025 redesign collapses the bet slip into
    a tiny header bar at the bottom (`data-testid='multi-betslip-bar'`)
    when 1+ selections are added.  The stake input is HIDDEN inside this
    collapsed shell.  Tap the bar to expand it before we hunt for the
    stake field.

    Returns True if the slip was expanded (or was already expanded).
    """
    expand_targets = [
        "[data-testid='multi-betslip-bar']",
        "[data-testid='betslip-bar']",
        "[data-testid='bet-slip-count']",
        "header[data-testid*='slip' i]",
        "[data-testid*='betslip-bar' i]",
    ]
    for sel in expand_targets:
        try:
            el = await page.query_selector(sel)
            if not el:
                continue
            # Already-expanded slips usually move this bar off-screen;
            # only click when it's visible at the bottom.
            try:
                visible = await el.is_visible()
            except Exception:
                visible = True
            if not visible:
                continue
            await el.click(timeout=2000)
            logger.info(f"expanded collapsed bet slip via {sel}")
            await page.wait_for_timeout(700)
            return True
        except Exception as e:
            logger.debug(f"slip-expand attempt {sel} failed: {e}")
            continue
    return False


async def _fill_stake(page, stake_value: str, timeout: int = 6000) -> bool:
    """Fill the Betway stake/wager amount.

    Tries three shapes (in order):
      1. Traditional <input> (older Betway slip, ZA, UK)
      2. Betway Canada's Quickbet <div role="textbox" aria-label="wager">
         where the stake is set by CLICKING the on-screen numeric keypad
         (buttons labelled "1".."9", "0", ".") — typing via the keyboard
         no longer works because the wager DIV isn't editable.
      3. Fallback — click + keyboard.type on the role=textbox (older
         Quickbet that accepted keyboard input).

    BEFORE any of those: if the slip is collapsed (Nov 2025 redesign),
    click the multi-betslip-bar to expand it first.
    """
    # --- Pre-step: expand the slip if it's collapsed ------------------
    await _expand_collapsed_slip(page)

    # --- Shape 1: real <input> ---------------------------------------
    if await _safe_fill(page, SELECTORS["betslip_stake_input"], stake_value, timeout=timeout):
        return True

    # --- Shape 1b: any visible numeric input on the page (last-resort
    # for the Nov 2025 redesign where the slip uses anonymous inputs) -
    try:
        generic = [
            "input[type='number']:visible",
            "input[inputmode='decimal']:visible",
            "input[inputmode='numeric']:visible",
        ]
        for sel in generic:
            try:
                el = await page.wait_for_selector(sel, state="visible", timeout=1500)
                if not el:
                    continue
                # Skip search/age/etc. by checking placeholder + aria
                aria = (await el.get_attribute("aria-label") or "").lower()
                ph = (await el.get_attribute("placeholder") or "").lower()
                ctx = aria + " " + ph
                if any(k in ctx for k in ("search", "age", "dob", "phone", "zip", "post")):
                    continue
                await el.fill(stake_value)
                logger.info(f"stake filled via generic input selector {sel}")
                return True
            except Exception:
                continue
    except Exception:
        pass

    # --- Shape 2: Quickbet keypad tap ---------------------------------
    # Click the wager DIV first to reveal the numeric keypad.
    #
    # Iter 226 — wait for slip hydration BEFORE iterating wager-textbox
    # selectors.  Betway's slip rail SPA hydrates async (loading spinner
    # `#hydrationLoading` visible until ready).  Without this gate the
    # 15 × 2500ms attempts complete before the slip even renders, and
    # we report `failed: stake` when the real issue was timing.
    try:
        await page.wait_for_function(
            """() => {
                const sp = document.getElementById('hydrationLoading');
                const visible = sp && sp.offsetParent !== null
                                && getComputedStyle(sp).display !== 'none';
                return !visible;
            }""",
            timeout=15000,
        )
    except Exception:
        pass  # Best-effort; continue regardless
    # Boost first-selector wait to 8000ms so the primary `wager-field`
    # selector has time to render after hydration completes.
    wager_clicked = False
    for idx, sel in enumerate(SELECTORS["betslip_wager_textbox"]):
        wait_ms = 8000 if idx == 0 else 2500
        try:
            el = await page.wait_for_selector(sel, state="visible", timeout=wait_ms)
            if not el:
                continue
            try:
                await el.scroll_into_view_if_needed(timeout=1500)
            except Exception:
                pass
            try:
                await el.click(timeout=2000)
            except Exception:
                try:
                    await page.locator(sel).first.click(timeout=2000, force=True)
                except Exception:
                    continue
            wager_clicked = True
            break
        except Exception as e:
            logger.warning(f"wager-textbox click failed on {sel}: {e}")
            continue
    if not wager_clicked:
        return False

    # Wait for the keypad to appear — buttons with aria-label="0".."9"
    # and "." that sit inside the bet slip container.
    try:
        await page.wait_for_selector(
            "button[aria-label='0'], button[aria-label='1']",
            state="visible", timeout=4000,
        )
    except Exception:
        logger.warning("Quickbet numeric keypad did not appear after wager tap")

    # Clear any existing "0.00" by tapping a backspace-like control if
    # present, OR by simply typing over it — the keypad "Clear" button
    # usually has aria-label="Clear" or a back-arrow glyph.  Best-effort;
    # Betway auto-selects the current value so typing a new digit
    # overwrites it.
    try:
        clear_btn = await page.query_selector(
            "button[aria-label*='clear' i], button[aria-label*='delete' i], "
            "[data-testid*='clear' i]"
        )
        if clear_btn:
            try:
                await clear_btn.click(timeout=800)
                await asyncio.sleep(0.1)
            except Exception:
                pass
    except Exception:
        pass

    # Tap each digit/decimal on the keypad.
    async def _tap_keypad(ch: str) -> bool:
        # aria-label is the most reliable cross-version selector
        selectors = [
            f"button[aria-label='{ch}']",
            f"[role='button'][aria-label='{ch}']",
            # Fallback by exact text match
            f"button:has-text(\"{ch}\"):not([disabled])",
        ]
        for s in selectors:
            try:
                btn = await page.wait_for_selector(s, state="visible", timeout=800)
                if btn:
                    try:
                        await btn.click(timeout=1500)
                        return True
                    except Exception:
                        try:
                            await page.locator(s).first.click(timeout=1200, force=True)
                            return True
                        except Exception:
                            continue
            except Exception:
                continue
        return False

    for ch in stake_value:
        if ch not in "0123456789.":
            continue
        ok = await _tap_keypad(ch)
        if not ok:
            logger.warning(f"could not tap keypad key '{ch}'")
            # Fall through to Shape 3 keyboard fallback
            break
        await asyncio.sleep(0.15)
    else:
        # Validate the value showed up in the wager-field text.
        try:
            parent = await page.query_selector("[data-testid='wager-field']")
            if parent:
                txt = (await parent.inner_text()) or ""
                if stake_value.lstrip("0").rstrip(".") in txt or stake_value in txt:
                    return True
        except Exception:
            pass
        # Even without explicit validation, if we reached here every
        # key tap succeeded — trust it.
        return True

    # --- Shape 3: legacy keyboard typing fallback ---------------------
    try:
        await page.keyboard.press("Control+A")
        await asyncio.sleep(0.1)
        await page.keyboard.press("Backspace")
        for _ in range(6):
            await page.keyboard.press("Backspace")
        await page.keyboard.type(stake_value, delay=80)
        await asyncio.sleep(0.5)
        parent = await page.query_selector("[data-testid='wager-field']")
        if parent:
            txt = (await parent.inner_text()) or ""
            if stake_value.lstrip("0").rstrip(".") in txt or stake_value in txt:
                return True
    except Exception as e:
        logger.warning(f"keyboard-type fallback failed: {e}")
    return False


async def _screenshot_b64(page) -> str:
    try:
        buf = await page.screenshot(full_page=False, type="jpeg", quality=60)
        return base64.b64encode(buf).decode("ascii")
    except Exception:
        return ""


_BOOKING_CODE_RE = re.compile(r"\b([A-Z0-9]{6,10})\b")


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
    # Double Chance
    "Double Chance":      ["Double Chance"],
    # Draw No Bet
    "Draw No Bet (DNB)":  ["Draw No Bet", "DNB"],
    "Draw No Bet":        ["Draw No Bet", "DNB"],
    "DNB":                ["Draw No Bet", "DNB"],
    # Totals
    "Over/Under 2.5 Goals": ["Total Goals", "Over/Under Goals", "Goals Over/Under"],
    "Over/Under Goals":   ["Total Goals", "Over/Under Goals"],
    "Total Goals":        ["Total Goals", "Over/Under Goals"],
    "Total Goals O/U":    ["Total Goals", "Over/Under Goals"],
    # BTTS  (CAN combines w/ match winner in one tab)
    "BTTS":               ["Both Teams to Score", "Both Teams To Score", "Match Winner & Both Teams To Score", "BTTS"],
    "Both Teams to Score": ["Both Teams to Score", "Match Winner & Both Teams To Score", "BTTS"],
    # Halftime
    "Halftime Result":    ["Half Time Result", "Halftime Result", "1st Half Result", "1st Half Win/Draw/Win"],
    "HT Result":          ["Half Time Result", "Halftime Result", "1st Half Result", "1st Half Win/Draw/Win"],
    "HT Over/Under":      ["Half Time Total Goals", "1st Half Goals", "Half Time Over/Under", "Total Goals"],
    "HT O/U 0.5":         ["Half Time Total Goals", "1st Half Goals", "Half Time Over/Under", "Half Time Over/Under 0.5", "Total Goals"],
    "HT O/U 1.5":         ["Half Time Total Goals", "1st Half Goals", "Half Time Over/Under", "Half Time Over/Under 1.5", "Total Goals"],
    # Iter 224 — Betway CA's event page does NOT expose a separate HT
    # BTTS accordion on most non-WC fixtures.  When a user asks for HT
    # BTTS we fall through to the full-time "Both Teams To Score"
    # accordion (verified via user mobile screenshot on Tunisia vs
    # Japan) so the bet still places.
    "HT BTTS":            ["Half Time Both Teams to Score", "1st Half BTTS", "1st Half Both Teams to Score", "Both Teams To Score", "Both Teams to Score"],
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
        if "home" in pl or pl.startswith("1") or pl == "home dnb":
            # NOTE: never emit bare "1" — it matches any odds decimal with a '1'
            out += ["Home", home, f"{home} (DNB)"]
        elif "away" in pl or pl.startswith("2") or pl == "away dnb":
            out += ["Away", away, f"{away} (DNB)"]
        return _dedup(out)

    # ---- Double Chance -------------------------------------------------
    if is_double_chance:
        if pl in ("1x", "home/draw", "home or draw") or ("home" in pl and "draw" in pl):
            out += ["Home/Draw", "1X", f"{home} or Draw", f"Draw or {home}"]
        elif pl in ("x2", "2x", "draw/away", "away or draw") or ("away" in pl and "draw" in pl):
            out += ["Draw/Away", "X2", f"{away} or Draw", f"Draw or {away}"]
        elif pl in ("12", "home/away", "home or away") or ("home" in pl and "away" in pl):
            out += ["Home/Away", "12", f"{home} or {away}"]
        return _dedup(out)

    # ---- Totals (Over/Under 2.5 Goals, etc) ----------------------------
    if is_totals:
        m = re.search(r"(over|under)\s*(\d+(?:\.\d+)?)", pl)
        if m:
            side = m.group(1).capitalize()
            thr = m.group(2)
            out += [
                f"{side} {thr}",
                f"{side} {thr} Goals",
                f"{side} {thr}.0" if "." not in thr else f"{side} {thr}",
                side,
            ]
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


async def _launch(headless: bool, slowmo_ms: int, storage_state: Optional[Any] = None):
    """Launch Chromium + create the Betway browser context.

    `storage_state` (Iter 230) — optional dict-shaped Playwright
    storageState (cookies + localStorage) captured from a previous
    authenticated session.  When supplied, Playwright will hydrate the
    new context with those cookies on creation so the bot lands on
    Betway already logged in — bypassing Betway's per-day fresh-login
    rate limit.  When None (default), a fresh anonymous context is
    created (legacy behaviour, preserved for every other caller).
    """
    from playwright.async_api import async_playwright

    # Self-heal binaries before launching — pod recycles can wipe them.
    # First attempt is cheap (returns immediately if any chromium-* dir
    # exists); the post-launch retry below also runs the install if we
    # crash on the specific "Executable doesn't exist" message.
    try:
        _ensure_playwright_browsers()
    except Exception as heal_err:
        logger.warning(f"pre-launch heal failed: {heal_err}")

    async def _do_launch():
        pw_local = await async_playwright().start()
        launch_kwargs = dict(
            headless=headless,
            slow_mo=slowmo_ms,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ],
        )
        if BETWAY_PROXY_SERVER:
            proxy_user, proxy_pass = _build_proxy_credentials()
            proxy_cfg: Dict[str, Any] = {"server": BETWAY_PROXY_SERVER}
            if proxy_user:
                proxy_cfg["username"] = proxy_user
            if proxy_pass:
                proxy_cfg["password"] = proxy_pass
            launch_kwargs["proxy"] = proxy_cfg
            sticky = bool(BETWAY_PROXY_STICKY_USERNAME_TEMPLATE and BETWAY_PROXY_USERNAME)
            logger.info(
                f"Betway: routing through proxy {BETWAY_PROXY_SERVER} "
                f"(auth={'yes' if proxy_user else 'no'}, sticky={'yes' if sticky else 'no'})"
            )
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
        if "executable doesn't exist" in msg or "executable not found" in msg:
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
    Also removes generic modal/backdrop overlays that other regions inject.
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
    }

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
        # Iter 230 — load any previously-captured authenticated state for
        # this username so we re-use Betway's session cookies instead of
        # exhausting the ~5/day fresh-login rate-limit.  Stale (>12h)
        # state is automatically ignored; load_state returns None when
        # nothing is saved yet so the legacy fresh-login path runs.
        loaded_state = None
        if action != "booking_code":
            try:
                if betway_session.is_state_fresh(username):
                    loaded_state = betway_session.load_state(username)
                    if loaded_state:
                        logger.info(
                            f"Betway: reusing saved storage_state "
                            f"({len(loaded_state.get('cookies', []))} cookies)"
                        )
            except Exception as load_err:
                logger.warning(f"Betway: storage_state load failed — {load_err}")
                loaded_state = None

        pw, browser, page = await _launch(headless, slowmo_ms, storage_state=loaded_state)

        # 1) Navigate
        result["stage"] = "navigate"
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
        # or rejected mid-flow) we clear the stale state and fall back
        # to a normal fresh login below.
        session_reused = False
        if loaded_state is not None and action != "booking_code":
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
            if session_reused:
                logger.info("Betway: session reused — skipping fresh login")
            else:
                logger.info("Betway: saved session stale — clearing and falling back to fresh login")
                betway_session.clear_state(username)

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
            result["stage"] = "open_login"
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
            ok_user = await _safe_fill(page, SELECTORS["username_input"], username, timeout=8000)
            ok_pass = await _safe_fill(page, SELECTORS["password_input"], password, timeout=8000)
            if not (ok_user and ok_pass):
                result["message"] = "Could not find username/password inputs on Betway login form."
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                return result

            # Primary submit strategy: press Enter on the password field — most
            # reliable across Betway regional variants. Fallback: click submit.
            submitted = False
            try:
                pw_sel = await _find_first(page, SELECTORS["password_input"], timeout=2000)
                if pw_sel:
                    await page.locator(pw_sel).first.press("Enter", timeout=3000)
                    submitted = True
            except Exception:
                pass
            if not submitted:
                submitted = await _safe_click(page, SELECTORS["submit_login"], timeout=5000)
            if not submitted:
                attached = await _find_first_attached(page, SELECTORS["submit_login"], timeout=3000)
                if attached:
                    try:
                        await page.locator(attached).first.click(timeout=4000, force=True)
                        submitted = True
                    except Exception:
                        pass
            if not submitted:
                result["message"] = "Could not submit the Betway login form (no submit button or Enter handler)."
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                return result

            # Smart wait for post-login state change — break out the
            # moment Betway either logs us in or errors (instead of a
            # blind 4-second pause on every run).
            pre_url = page.url
            login_succeeded = False
            for _ in range(20):  # up to 10s
                await asyncio.sleep(0.5)
                try:
                    if page.url != pre_url:
                        login_succeeded = True
                        break
                    # Strict logged-in detection — must satisfy ALL of:
                    #  • login-button removed from header
                    #  • a balance/logout/my-account widget rendered
                    state = await page.evaluate(
                        """() => ({
                            login_visible:  !!document.querySelector("[data-testid='login-button']"),
                            signup_visible: !!document.querySelector("[data-testid='sign-up-button']"),
                            balance:        !!document.querySelector("[data-testid*='balance' i], [data-testid*='deposit' i]"),
                            logout:         !!document.querySelector("[data-testid*='logout' i], [aria-label*='log out' i], [aria-label*='logout' i]"),
                            my_account:     !!document.querySelector("[data-testid='my-account-button'], [data-testid='account-menu'], [aria-label*='my account' i]"),
                            error_banner:   !!Array.from(document.querySelectorAll("[role='alert'], [class*='error' i], [class*='banner' i]")).find(el => /unexpected error|invalid|incorrect|wrong|locked/i.test(el.innerText || '')),
                        })"""
                    )
                    # Definitive success: login & signup gone AND a real auth widget present
                    if (not state["login_visible"]) and (not state["signup_visible"]) and \
                       (state["balance"] or state["logout"] or state["my_account"]):
                        login_succeeded = True
                        break
                    # Definitive failure: error banner shown
                    if state["error_banner"]:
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
                return result

            # --- Verify login actually succeeded ---------------------------
            # Many Betway regions return a generic "An unexpected error
            # occurred" banner + keep the login modal open when the account
            # is geo-fenced, throttled or rejected. Our previous logic only
            # looked at page.url, which falsely reported success because the
            # URL doesn't change when the modal stays open.
            try:
                login_state = await page.evaluate(
                    """() => {
                        const signup = !!document.querySelector("[data-testid='sign-up-button']");
                        const login  = !!document.querySelector("[data-testid='login-button']");
                        // Look for visible error text inside a banner / alert
                        const keywords = [
                            'unexpected error', 'invalid', 'incorrect', 'wrong',
                            "doesn't match", 'not registered', 'locked',
                            'suspended', 'verify', 'unable to log',
                        ];
                        let banner = null;
                        for (const el of document.querySelectorAll(
                            "[role='alert'], [class*='error' i], [class*='banner' i], [class*='notice' i]"
                        )) {
                            const t = (el.innerText || '').trim().toLowerCase();
                            if (!t || t.length > 300) continue;
                            if (keywords.some(k => t.includes(k))) {
                                banner = el.innerText.trim().slice(0, 200);
                                break;
                            }
                        }
                        return { signup, login, banner };
                    }"""
                )
            except Exception:
                login_state = {"signup": False, "login": False, "banner": None}

            if login_state.get("banner"):
                result["stage"] = "login_rejected"
                result["message"] = (
                    f"Betway returned: '{login_state['banner']}'. "
                    "This commonly indicates (a) wrong username/password, "
                    "(b) the account's region doesn't match this IP "
                    "(Betway geo-fences — a Canadian account cannot be logged "
                    "in from a non-Canadian IP), or (c) the account is locked. "
                    "Tip: use action='booking_code' instead — the bot will "
                    "build the bet slip as a guest and return a shareable "
                    "code you can enter on Betway yourself."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                # Iter 230 — bad cookies / banned IP / wrong creds: drop
                # any cached state so the next call retries from scratch.
                betway_session.clear_state(username)
                return result

            # Fallback: if both Sign Up and Log In buttons are still in the
            # header AND no authenticated widget is visible, login didn't
            # take effect even though Betway didn't explicitly error.
            if login_state.get("signup") and login_state.get("login"):
                result["stage"] = "invalid_credentials"
                result["message"] = (
                    "Betway still shows Sign Up / Log In in the header after "
                    "submit — login did not succeed. Re-check the saved "
                    "username/password on /account. If the creds are correct, "
                    "Betway may be silently blocking this IP (common for "
                    "regional products like Betway.ca when accessed from "
                    "outside Canada). Tip: switch to action='booking_code' — "
                    "the bot builds the slip as a guest and returns a "
                    "shareable code you enter on Betway from your own device."
                )
                result["screenshot_b64"] = await _screenshot_b64(page)
                result["dom_probe"] = await _dom_probe(page)
                # Iter 230 — silent rejection: clear any cached state.
                betway_session.clear_state(username)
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
        added = 0
        skipped: List[Dict[str, Any]] = []
        last_skip_reason: Optional[str] = None
        failed_sel: Optional[str] = None
        for i, sel_item in enumerate(selections):
            team_a = sel_item.get("home_team") or sel_item.get("team") or ""
            team_b = sel_item.get("away_team") or ""
            market = sel_item.get("market_label") or sel_item.get("market") or ""
            pick = sel_item.get("pick") or sel_item.get("selection") or ""
            league_name = sel_item.get("league") or sel_item.get("league_name") or ""

            query = team_a or team_b or pick
            if not query:
                skipped.append({
                    "home_team": team_a, "away_team": team_b,
                    "market_label": market, "pick": pick,
                    "reason": "missing team info",
                })
                last_skip_reason = "missing team info"
                continue
            try:
                # ── STEP 0a: Check the live availability cache for an
                # exact href.  If we have one, jump STRAIGHT to that
                # event page — skips league-hub re-scrape, JS event-
                # finder, and any DOM-walker variance between the cache
                # scrape and the placement scrape.  Eliminates the
                # "green badge but bot can't find it" class of bugs.
                cached_href = None
                try:
                    from betway_availability import get_match_href
                    cached_href = get_match_href(team_a, team_b, league_name)
                except Exception:
                    cached_href = None

                if cached_href:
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
                    except Exception as e:
                        logger.warning(f"cache-href nav failed: {e}")
                        cached_event_loaded = False
                else:
                    cached_event_loaded = False

                # ── STEP 0b: Try the league-specific hub when we know the
                # league but didn't have a cached href.
                league_path = _league_url_path(league_name) if not cached_event_loaded else None
                league_first_hit = False
                if league_path:
                    league_full_url = f"{target_url.rstrip('/')}{league_path}"
                    try:
                        logger.info(
                            f"Betway: trying league hub directly: {league_full_url}"
                        )
                        resp = await page.goto(
                            league_full_url,
                            wait_until="domcontentloaded",
                            timeout=25000,
                        )
                        await asyncio.sleep(1.8)
                        await _scrub_overlays(page)
                        # Iter 90b — Betway Canada returns 404 for leagues
                        # it doesn't carry (e.g. /brazil/copa-do-brasil).
                        # If the response is 404 or the body shows the
                        # "Not Found" marker, DO NOT mark the hub as
                        # usable — fall through to the search / calendar
                        # fallback below.
                        status = resp.status if resp else 0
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
                        else:
                            # League pages are usually short — one scroll pass
                            # is enough to reveal every card.
                            for _ in range(5):
                                try:
                                    await page.evaluate("window.scrollBy(0, 1500)")
                                except Exception:
                                    pass
                                await asyncio.sleep(0.3)
                            league_first_hit = True
                    except Exception as e:
                        logger.warning(f"league hub nav failed for {league_full_url}: {e}")
                        league_first_hit = False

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
                        page,
                        [
                            "input[placeholder*='Search' i]",
                            "input[type='search']",
                            "input[aria-label*='search' i]",
                        ],
                        timeout=1500,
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
                    if not needs_hub:
                        has_event = await page.locator(
                            "a[href*='/sports/event/'], a[href*='/sports/events/'], a[href*='/event/']"
                        ).count()
                        if has_event == 0:
                            needs_hub = True

                if not cached_event_loaded and not league_first_hit and (not searched or needs_hub):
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
                            # Scroll aggressively — calendar lazy-loads
                            # leagues alphabetically and the user's target
                            # fixture could be at any depth.  410+ cards
                            # on a typical day → 32 scrolls × 1500px keeps
                            # us within ~30 sec while exposing every card.
                            for _ in range(32):
                                try:
                                    await page.evaluate("window.scrollBy(0, 1500)")
                                except Exception:
                                    pass
                                await asyncio.sleep(0.25)
                            try:
                                await page.evaluate("window.scrollTo(0, 0)")
                            except Exception:
                                pass
                            await asyncio.sleep(0.4)
                            break
                        except Exception as e:
                            logger.warning(f"hub nav failed for {hub_url}: {e}")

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
                    def _side_payload(t: str):
                        nt = _normalize_team(t or "")
                        if not nt:
                            return None
                        tokens = [tok for tok in nt.split() if len(tok) >= 5]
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
                                    if len(tok) >= 5 and tok not in tokens:
                                        tokens.append(tok)
                        except Exception:
                            pass
                        return {"full": nt, "alts": alts, "tokens": tokens}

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
                                            const txt = norm(raw);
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
                                        const txt = norm(raw);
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
                                            await page.evaluate("window.scrollBy(0, 1500)")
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
                cur_url = (page.url or "").lower()
                on_event_page = "/event/" in cur_url or "/sports/event" in cur_url
                if on_event_page and (team_a or team_b):
                    try:
                        body_lc = (await page.content()).lower()
                    except Exception:
                        body_lc = ""
                    body_norm = _normalize_team(body_lc)
                    # STRICT — require BOTH teams to appear (or one if the
                    # other wasn't supplied).  No token fallback because
                    # "Atletico" alone would match Atletico Ottawa when
                    # we wanted Atletico Madrid.
                    sides = [t for t in (team_a, team_b) if t]
                    matched = all(
                        _team_in_text(t, body_norm) for t in sides
                    )
                    if not matched:
                        reason = (
                            f"Betway doesn't currently list {team_a} vs {team_b} on this "
                            "region. Most CA markets open ~18-24h before kickoff — if this "
                            "match is >24h away, try again closer to game time."
                        )
                        skipped.append({
                            "home_team": team_a, "away_team": team_b,
                            "market_label": market, "pick": pick,
                            "reason": reason,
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
                    reason = (
                        f"Couldn't locate {team_a} vs {team_b} on Betway's live calendar. "
                        "Betway CA opens most markets ~18-24h before kickoff — retry "
                        "closer to game time if this match is >24h away."
                    )
                    skipped.append({
                        "home_team": team_a, "away_team": team_b,
                        "market_label": market, "pick": pick,
                        "reason": reason,
                    })
                    last_skip_reason = reason
                    continue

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
                market_labels = _betway_market_labels(market)
                expanded_section_locator = None
                for ml_label in market_labels:
                    # Build a Playwright regex that matches the label
                    # exactly — no leading/trailing extras.
                    escaped = re.escape(ml_label)
                    try:
                        header = page.locator(
                            f"button:has-text(/^{escaped}$/i), "
                            f"[role='button']:has-text(/^{escaped}$/i), "
                            f"h2:has-text(/^{escaped}$/i), "
                            f"h3:has-text(/^{escaped}$/i), "
                            f"h4:has-text(/^{escaped}$/i)"
                        ).first
                        if await header.count() > 0:
                            try:
                                await header.scroll_into_view_if_needed(timeout=1500)
                            except Exception:
                                pass
                            try:
                                aria = await header.get_attribute("aria-expanded")
                            except Exception:
                                aria = None
                            if aria == "false" or aria is None:
                                try:
                                    await header.click(timeout=1500)
                                    await asyncio.sleep(0.7)
                                except Exception:
                                    pass
                            # Capture the *exact* section locator so the
                            # outcome click below stays scoped to this
                            # accordion only.
                            try:
                                expanded_section_locator = page.locator(
                                    f"section:has(:text-matches('^{escaped}$', 'i')), "
                                    f"[data-testid='market-table-section']:has(:text-matches('^{escaped}$', 'i'))"
                                ).first
                            except Exception:
                                expanded_section_locator = None
                            # Iter 225 — Inside the expanded BTTS / Total
                            # Goals accordion, Betway exposes a
                            # "Full Time / 1st Half" sub-tab toggle.
                            # When the user asked for a HALFTIME variant
                            # (HT BTTS / HT O/U), flip the toggle to the
                            # 1st Half sub-tab BEFORE we look for the
                            # outcome — otherwise we'd silently bet the
                            # full-time line.
                            wants_halftime = bool(
                                expanded_section_locator
                                and (
                                    "ht " in market.lower()
                                    or market.lower().startswith("ht")
                                    or "halftime" in market.lower()
                                    or "half time" in market.lower()
                                    or "1st half" in market.lower()
                                )
                            )
                            if wants_halftime:
                                for tab_label in (
                                    "1st Half", "1st", "First Half",
                                    "Half Time", "HT", "1H",
                                ):
                                    try:
                                        tab = expanded_section_locator.locator(
                                            f"button:has-text(/^{re.escape(tab_label)}$/i), "
                                            f"[role='tab']:has-text(/^{re.escape(tab_label)}$/i), "
                                            f"div:has-text(/^{re.escape(tab_label)}$/i)"
                                        ).first
                                        if await tab.count() > 0:
                                            try:
                                                await tab.scroll_into_view_if_needed(timeout=1000)
                                            except Exception:
                                                pass
                                            try:
                                                await tab.click(timeout=2000)
                                                await asyncio.sleep(0.5)
                                                logger.info(
                                                    f"Betway: switched to '{tab_label}' sub-tab inside '{ml_label}' accordion"
                                                )
                                                break
                                            except Exception:
                                                continue
                                    except Exception:
                                        continue
                            break
                    except Exception:
                        continue

                # Try each Betway-friendly variant of the pick text.
                # Iter 224 — restrict the search to inside the freshly
                # expanded accordion so a "No" outcome on BTTS can't
                # accidentally bind to a "No Wager" toggle or some other
                # global page button.
                variants = _pick_variants(pick, team_a, team_b, market)
                clicked_pick = False
                scope_locator = expanded_section_locator or page
                for v in variants:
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
                                await loc.click(timeout=2500)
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
                                    await loc.nth(pos_idx).click(timeout=2500)
                                    clicked_pick = True
                                except Exception:
                                    pass
                        except Exception:
                            pass
                    if not clicked_pick and pos_idx is not None and market_labels:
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
                                        await loc.nth(pos_idx).click(timeout=2500)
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
                                        await loc.nth(pos_idx).click(timeout=2000)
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
                                        await loc2.nth(pos_idx).click(timeout=2000)
                                        clicked_pick = True
                                        break
                                    except Exception:
                                        pass
                            except Exception:
                                continue

                if not clicked_pick:
                    # Last-ditch: generic odds clickable. Betway uses
                    # <div role="button" data-testid="outcome"> — NOT a
                    # <button>, so we query tag-agnostically here too.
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
                if not clicked_pick:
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
                await asyncio.sleep(0.4)
            except Exception as e:
                reason = f"Error on selection {i+1}: {e}"
                skipped.append({
                    "home_team": team_a, "away_team": team_b,
                    "market_label": market, "pick": pick,
                    "reason": reason,
                })
                last_skip_reason = reason
                continue

        # Surface skipped legs to the caller for UX messaging
        if skipped:
            result["skipped_selections"] = skipped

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
                names = ", ".join(
                    f"{s.get('home_team')} vs {s.get('away_team')}"
                    for s in skipped
                )
                result["message"] = (
                    f"None of your {len(skipped)} pick(s) are listed on Betway "
                    f"for this region — {names}. Try EPL / La Liga / Serie A / "
                    "Bundesliga / Ligue 1 / UCL matches; lower-tier leagues "
                    "often aren't offered."
                )
            else:
                result["message"] = (
                    failed_sel or "Could not add any selections to the bet slip."
                )
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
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
        await _scrub_overlays(page)
        if not await _fill_stake(page, f"{stake:.2f}", timeout=6000):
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
        result["stage"] = "place_bet"
        await _scrub_overlays(page)
        await _dismiss_promo_dialogs(page)
        # Dismiss the Quickbet on-screen number pad — it appears after the
        # wager-textbox is focused and physically OCCLUDES the Place Bet
        # button on Betway Canada's mobile-first layout.  The keypad
        # exposes a "Done" button and also closes on Escape / outside-click.
        await _dismiss_keypad(page)
        await _scrub_overlays(page)
        clicked_place = await _click_place_bet(page)
        if not clicked_place:
            result["message"] = "Could not click the Place Bet button."
            result["screenshot_b64"] = await _screenshot_b64(page)
            result["dom_probe"] = await _dom_probe(page)
            return result

        confirm_sel = await _find_first(page, SELECTORS["bet_confirmation"], timeout=20000)
        if not confirm_sel:
            result["stage"] = "no_confirmation"
            result["message"] = (
                "Did not see a bet confirmation within 20s. The bet may still have been "
                "placed — please check your Betway account."
            )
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

        result["success"] = True
        result["stage"] = "placed"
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
        return result

    finally:
        await _tear_down(pw, browser)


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
) -> Dict[str, Any]:
    return await _run(
        username=username,
        password=password,
        stake=stake,
        selections=selections,
        headless=DEFAULT_HEADLESS if headless is None else headless,
        slowmo_ms=DEFAULT_SLOWMO_MS if slowmo_ms is None else slowmo_ms,
        betway_url=betway_url,
        action=action,
    )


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
                report["message"] = (
                    "All login-flow selectors found. Betway automation should work "
                    "from this network."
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
                    "Use the dom_probe payload below to pick new selectors."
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
