"""
Iter 265 — Comprehensive Betway soccer league catalog.

Live scraping `betway.com/g/en-ca/sports/cat/soccer/all` is unreliable
in every non-Betway-networked environment (Cloudflare, IP allow-lists,
JS accordion hydration).  Betway publishes a fixed, well-known set of
soccer leagues; this module hard-codes the canonical whitelist so the
GOLD Daily Picks compiler + Match Availability check work correctly
without needing a live browser session.

Structure is intentionally flat: a list of `{name, country}` dicts.
Names use the phrasing Betway uses (which usually matches API-Sports
league.name — the availability layer normalises both sides).

Add / remove entries here to change what the compiler considers
Betway-eligible.  When the live Playwright cache (`betway_availability`)
succeeds it takes precedence over this catalog.
"""
from typing import List, Dict, Optional


BETWAY_KNOWN_LEAGUES: List[Dict[str, str]] = [
    # ── England ─────────────────────────────────────────────────
    {"name": "Premier League",              "country": "England"},
    {"name": "Championship",                "country": "England"},
    {"name": "League One",                  "country": "England"},
    {"name": "League Two",                  "country": "England"},
    {"name": "National League",             "country": "England"},
    {"name": "FA Cup",                      "country": "England"},
    {"name": "EFL Cup",                     "country": "England"},
    {"name": "Community Shield",            "country": "England"},
    {"name": "FA Trophy",                   "country": "England"},

    # ── Scotland ────────────────────────────────────────────────
    {"name": "Scottish Premiership",        "country": "Scotland"},
    {"name": "Scottish Championship",       "country": "Scotland"},
    {"name": "Scottish League One",         "country": "Scotland"},
    {"name": "Scottish League Two",         "country": "Scotland"},
    {"name": "Scottish Cup",                "country": "Scotland"},
    {"name": "Scottish League Cup",         "country": "Scotland"},

    # ── Wales / Ireland / N.Ireland ─────────────────────────────
    {"name": "Welsh Premier League",        "country": "Wales"},
    {"name": "League of Ireland Premier",   "country": "Ireland"},
    {"name": "NIFL Premiership",            "country": "Northern Ireland"},

    # ── Spain ───────────────────────────────────────────────────
    {"name": "La Liga",                     "country": "Spain"},
    {"name": "La Liga 2",                   "country": "Spain"},
    {"name": "Copa del Rey",                "country": "Spain"},
    {"name": "Supercopa de España",         "country": "Spain"},

    # ── Italy ───────────────────────────────────────────────────
    {"name": "Serie A",                     "country": "Italy"},
    {"name": "Serie B",                     "country": "Italy"},
    {"name": "Serie C",                     "country": "Italy"},
    {"name": "Coppa Italia",                "country": "Italy"},
    {"name": "Supercoppa Italiana",         "country": "Italy"},

    # ── Germany ─────────────────────────────────────────────────
    {"name": "Bundesliga",                  "country": "Germany"},
    {"name": "2. Bundesliga",               "country": "Germany"},
    {"name": "3. Liga",                     "country": "Germany"},
    {"name": "DFB-Pokal",                   "country": "Germany"},

    # ── France ──────────────────────────────────────────────────
    {"name": "Ligue 1",                     "country": "France"},
    {"name": "Ligue 2",                     "country": "France"},
    {"name": "National",                    "country": "France"},
    {"name": "Coupe de France",             "country": "France"},
    {"name": "Trophée des Champions",       "country": "France"},

    # ── Netherlands ─────────────────────────────────────────────
    {"name": "Eredivisie",                  "country": "Netherlands"},
    {"name": "Eerste Divisie",              "country": "Netherlands"},
    {"name": "KNVB Cup",                    "country": "Netherlands"},

    # ── Portugal ────────────────────────────────────────────────
    {"name": "Primeira Liga",               "country": "Portugal"},
    {"name": "Liga Portugal 2",             "country": "Portugal"},
    {"name": "Taça de Portugal",            "country": "Portugal"},

    # ── Belgium ─────────────────────────────────────────────────
    {"name": "Jupiler Pro League",          "country": "Belgium"},
    {"name": "Challenger Pro League",       "country": "Belgium"},
    {"name": "Belgian Cup",                 "country": "Belgium"},

    # ── Turkey ──────────────────────────────────────────────────
    {"name": "Süper Lig",                   "country": "Turkey"},
    {"name": "TFF 1. Lig",                  "country": "Turkey"},

    # ── Greece / Cyprus ─────────────────────────────────────────
    {"name": "Super League",                "country": "Greece"},
    {"name": "Cypriot First Division",      "country": "Cyprus"},

    # ── Nordic ──────────────────────────────────────────────────
    {"name": "Superliga",                   "country": "Denmark"},
    {"name": "Danish 1st Division",         "country": "Denmark"},
    {"name": "Eliteserien",                 "country": "Norway"},
    {"name": "OBOS-Ligaen",                 "country": "Norway"},
    {"name": "Allsvenskan",                 "country": "Sweden"},
    {"name": "Superettan",                  "country": "Sweden"},
    {"name": "Veikkausliiga",               "country": "Finland"},
    {"name": "Úrvalsdeild",                 "country": "Iceland"},

    # ── Central Europe ──────────────────────────────────────────
    {"name": "Swiss Super League",          "country": "Switzerland"},
    {"name": "Challenge League",            "country": "Switzerland"},
    {"name": "Austrian Bundesliga",         "country": "Austria"},
    {"name": "Austrian 2. Liga",            "country": "Austria"},
    {"name": "Ekstraklasa",                 "country": "Poland"},
    {"name": "I Liga",                      "country": "Poland"},
    {"name": "Czech Fortuna Liga",          "country": "Czech Republic"},
    {"name": "Fortuna Liga",                "country": "Slovakia"},
    {"name": "Nemzeti Bajnokság I",         "country": "Hungary"},

    # ── Balkans / Eastern Europe ────────────────────────────────
    {"name": "HNL",                         "country": "Croatia"},
    {"name": "SuperLiga",                   "country": "Serbia"},
    {"name": "SuperLiga",                   "country": "Romania"},
    {"name": "First League",                "country": "Bulgaria"},
    {"name": "Premijer Liga",               "country": "Bosnia and Herzegovina"},
    {"name": "First Macedonian Football League", "country": "North Macedonia"},

    # ── Russia / Ukraine ────────────────────────────────────────
    # Russia excluded per user request (Iter 266) — kept commented so
    # it can be re-enabled by uncommenting a single line.
    # {"name": "Premier League",              "country": "Russia"},
    {"name": "Premier League",              "country": "Ukraine"},

    # ── Israel ──────────────────────────────────────────────────
    {"name": "Israeli Premier League",      "country": "Israel"},

    # ── UEFA Club Competitions ──────────────────────────────────
    {"name": "UEFA Champions League",       "country": "World"},
    {"name": "UEFA Europa League",          "country": "World"},
    {"name": "UEFA Europa Conference League","country": "World"},
    {"name": "UEFA Super Cup",              "country": "World"},

    # ── UEFA National / Continental ─────────────────────────────
    {"name": "UEFA Nations League",         "country": "World"},
    # Iter 300 — Nations League play-offs / promotion play-offs are
    # a DISTINCT competition on Betway's menu and on API-Sports.
    {"name": "UEFA Nations League Qualifying", "country": "World"},
    {"name": "Euro Championship",           "country": "World"},
    {"name": "Euro Qualifying",             "country": "World"},

    # ── USA / Canada ────────────────────────────────────────────
    {"name": "Major League Soccer",         "country": "USA"},
    {"name": "MLS Next Pro",                "country": "USA"},
    {"name": "USL Championship",            "country": "USA"},
    {"name": "USL League One",              "country": "USA"},
    {"name": "USL League Two",              "country": "USA"},
    {"name": "US Open Cup",                 "country": "USA"},
    {"name": "Canadian Premier League",     "country": "Canada"},
    {"name": "Canadian Championship",       "country": "Canada"},

    # ── Mexico / Central America ────────────────────────────────
    {"name": "Liga MX",                     "country": "Mexico"},
    {"name": "Liga de Expansión MX",        "country": "Mexico"},
    {"name": "Copa MX",                     "country": "Mexico"},
    {"name": "Primera División",            "country": "Costa Rica"},
    {"name": "Liga Nacional",               "country": "Honduras"},
    {"name": "Liga Nacional",               "country": "Guatemala"},
    {"name": "Primera División",            "country": "El Salvador"},
    {"name": "LPF",                         "country": "Panama"},
    {"name": "Primera División",            "country": "Nicaragua"},

    # ── South America ───────────────────────────────────────────
    {"name": "Liga Profesional",            "country": "Argentina"},
    {"name": "Primera Nacional",            "country": "Argentina"},
    {"name": "Copa Argentina",              "country": "Argentina"},
    {"name": "Copa de la Liga Profesional", "country": "Argentina"},
    {"name": "Serie A",                     "country": "Brazil"},
    {"name": "Serie B",                     "country": "Brazil"},
    {"name": "Serie C",                     "country": "Brazil"},
    {"name": "Serie D",                     "country": "Brazil"},
    {"name": "Copa do Brasil",              "country": "Brazil"},
    {"name": "Primera División",            "country": "Chile"},
    {"name": "Primera B",                   "country": "Chile"},
    {"name": "Liga 1",                      "country": "Peru"},
    {"name": "Liga 2",                      "country": "Peru"},
    {"name": "Categoría Primera A",         "country": "Colombia"},
    {"name": "Categoría Primera B",         "country": "Colombia"},
    {"name": "Serie A",                     "country": "Ecuador"},
    {"name": "Serie B",                     "country": "Ecuador"},
    {"name": "Primera División",            "country": "Uruguay"},
    {"name": "Segunda División",            "country": "Uruguay"},
    {"name": "Primera División",            "country": "Paraguay"},
    {"name": "Primera División",            "country": "Venezuela"},
    {"name": "División Profesional",        "country": "Bolivia"},
    {"name": "Copa Libertadores",           "country": "World"},
    {"name": "Copa Sudamericana",           "country": "World"},
    {"name": "Recopa Sudamericana",         "country": "World"},

    # ── Africa ──────────────────────────────────────────────────
    {"name": "Premier League",              "country": "Egypt"},
    {"name": "PSL",                         "country": "South Africa"},
    {"name": "Premier Soccer League",       "country": "South Africa"},
    {"name": "First Division",              "country": "South Africa"},
    {"name": "Nedbank Cup",                 "country": "South Africa"},
    {"name": "NPFL",                        "country": "Nigeria"},
    {"name": "Premier League",              "country": "Ghana"},
    {"name": "Premier League",              "country": "Kenya"},
    {"name": "Premier League",              "country": "Uganda"},
    {"name": "Premier League",              "country": "Tanzania"},
    {"name": "Super League",                "country": "Zambia"},
    {"name": "Premier League",              "country": "Botswana"},
    {"name": "Moçambola",                   "country": "Mozambique"},
    {"name": "Premier Soccer League",       "country": "Zimbabwe"},
    {"name": "Botola Pro",                  "country": "Morocco"},
    {"name": "Ligue Professionnelle 1",     "country": "Tunisia"},
    {"name": "Ligue 1",                     "country": "Algeria"},
    {"name": "Premier League",              "country": "Libya"},
    {"name": "CAF Champions League",        "country": "World"},
    {"name": "CAF Confederation Cup",       "country": "World"},
    {"name": "Africa Cup of Nations",       "country": "World"},
    # Iter 300 — AFCON QUALIFIERS are a distinct competition on
    # both API-Sports and Betway.  Previously the schedule filter
    # rejected AFCON qualifier fixtures because only the finals
    # name lived in the catalog.
    {"name": "Africa Cup of Nations Qualifying", "country": "World"},

    # ── Asia ────────────────────────────────────────────────────
    {"name": "Super League",                "country": "China"},
    {"name": "League One",                  "country": "China"},
    {"name": "J1 League",                   "country": "Japan"},
    {"name": "J2 League",                   "country": "Japan"},
    {"name": "J3 League",                   "country": "Japan"},
    {"name": "Emperor's Cup",               "country": "Japan"},
    {"name": "K League 1",                  "country": "South Korea"},
    {"name": "K League 2",                  "country": "South Korea"},
    {"name": "FA Cup",                      "country": "South Korea"},
    {"name": "Saudi Professional League",   "country": "Saudi Arabia"},
    {"name": "Saudi First Division",        "country": "Saudi Arabia"},
    {"name": "Stars League",                "country": "Qatar"},
    {"name": "Pro League",                  "country": "UAE"},
    {"name": "Premier League",              "country": "Kuwait"},
    {"name": "Premier League",              "country": "Bahrain"},
    {"name": "Professional League",         "country": "Oman"},
    {"name": "Pro League",                  "country": "Jordan"},
    {"name": "Premier League",              "country": "Lebanon"},
    {"name": "Persian Gulf Pro League",     "country": "Iran"},
    {"name": "Premier League",              "country": "Iraq"},
    {"name": "V.League 1",                  "country": "Vietnam"},
    {"name": "Thai League 1",               "country": "Thailand"},
    {"name": "Thai League 2",               "country": "Thailand"},
    {"name": "Super League",                "country": "Malaysia"},
    {"name": "Premier League",              "country": "Singapore"},
    {"name": "Liga 1",                      "country": "Indonesia"},
    {"name": "PFL",                         "country": "Philippines"},
    {"name": "Indian Super League",         "country": "India"},
    {"name": "I-League",                    "country": "India"},
    {"name": "AFC Champions League",        "country": "World"},
    {"name": "AFC Cup",                     "country": "World"},
    {"name": "AFC Asian Cup",               "country": "World"},

    # ── Oceania ─────────────────────────────────────────────────
    {"name": "A-League Men",                "country": "Australia"},
    {"name": "A-League Women",              "country": "Australia"},
    {"name": "NPL Victoria",                "country": "Australia"},
    {"name": "NPL NSW",                     "country": "Australia"},
    {"name": "Northern NSW NPL",            "country": "Australia"},
    {"name": "NPL Queensland",              "country": "Australia"},
    {"name": "NPL Western Australia",       "country": "Australia"},
    {"name": "NPL South Australia",         "country": "Australia"},
    {"name": "National League",             "country": "New Zealand"},

    # ── International tournaments ───────────────────────────────
    {"name": "FIFA World Cup",              "country": "World"},
    {"name": "FIFA World Cup 2026",         "country": "World"},
    {"name": "U-20 World Cup",              "country": "World"},
    {"name": "U-17 World Cup",              "country": "World"},
    {"name": "FIFA Club World Cup",         "country": "World"},
    {"name": "Copa América",                "country": "World"},
    {"name": "CONCACAF Gold Cup",           "country": "World"},
    {"name": "CONCACAF Champions Cup",      "country": "World"},
    # Iter 300 — CONCACAF Nations League (and its qualifying tree)
    # is a DISTINCT competition from the UEFA Nations League and
    # from the CAF qualifiers.  Betway menus it under
    # /sports/grp/soccer/international.
    {"name": "CONCACAF Nations League",     "country": "World"},
    {"name": "CONCACAF Nations League Qualifying", "country": "World"},
    {"name": "CONCACAF Central American Cup", "country": "World"},
    {"name": "Olympic Football Tournament", "country": "World"},

    # ── Women's competitions (headline) ─────────────────────────
    {"name": "Women's Super League",        "country": "England"},
    {"name": "NWSL",                        "country": "USA"},
    {"name": "UEFA Women's Champions League","country": "World"},
    {"name": "FIFA Women's World Cup",      "country": "World"},
]


# Iter 266 — Countries permanently excluded from GOLD Daily Picks
# regardless of Betway availability.  Extend this set from `/app/memory`
# or via a future admin endpoint.
EXCLUDED_COUNTRIES = {
    "Russia",
}


def is_country_excluded(country: Optional[str]) -> bool:
    return bool(country) and country.strip().lower() in {c.lower() for c in EXCLUDED_COUNTRIES}


def all_league_names() -> List[str]:
    return [x["name"] for x in BETWAY_KNOWN_LEAGUES]


def all_country_league_pairs() -> List[Dict[str, str]]:
    return list(BETWAY_KNOWN_LEAGUES)
