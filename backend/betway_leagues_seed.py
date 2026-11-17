"""Seed data for the Betway supported-leagues whitelist.

Each entry = one row in the ``betway_supported_leagues`` collection
after :func:`seed_betway_supported_leagues` runs for the first time
(idempotent — the function will NEVER overwrite a row the user has
hand-edited through the admin page).

Fields:
    betway_name       : how Betway displays the league / cup
    country           : canonical country name as the user wrote it
                        (None for international competitions)
    is_international  : True for UEFA / AFC / CONCACAF / CONMEBOL / Gulf CCL
    app_aliases       : names our schedule / predictions pipeline
                        emits for the SAME league (so matching works both
                        ways).  Always includes `betway_name` itself.

Only aliases known to differ from Betway's name are enumerated below —
every other league is auto-mapped to its own `betway_name`.
Alias examples given by the user:
    * Superligaen ↔ Superliga (Denmark)
    * NBI        ↔ NB I       (Hungary)
    * Primeira Liga ↔ Liga Portugal (Portugal)

**Euro 2028 "Tournament Winner" is intentionally EXCLUDED** — it is a
long-term outright, not a match.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple


def _row(betway_name: str, country: Optional[str],
         *, international: bool = False,
         aliases: Optional[List[str]] = None) -> Dict[str, Any]:
    app_aliases = list({betway_name, *(aliases or [])})
    return {
        "betway_name": betway_name,
        "country": country,
        "is_international": bool(international),
        "app_aliases": app_aliases,
    }


# ─── International competitions (no country) ─────────────────────────
INTL: List[Dict[str, Any]] = [
    # UEFA
    _row("UEFA Champions League",       None, international=True),
    _row("UEFA Europa League",          None, international=True),
    _row("UEFA Conference League",      None, international=True,
         aliases=["UEFA Europa Conference League"]),
    _row("UEFA Champions League Women", None, international=True,
         aliases=["UEFA Women's Champions League"]),
    _row("UEFA Youth League",           None, international=True),
    _row("UEFA Nations League",         None, international=True,
         aliases=["Nations League - UEFA"]),
    # Iter 300 — UEFA Nations League qualifiers / promotion playoffs
    # are a DISTINCT competition on both API-Sports and Betway.
    # Keeping them separate prevents the Finals row's whitelist
    # from auto-approving (or disabling) play-off fixtures.
    _row("UEFA Nations League Qualifying", None, international=True,
         aliases=[
             "UEFA Nations League - Qualification",
             "UEFA Nations League Play-offs",
             "UEFA Nations League Playoffs",
             "UEFA Nations League Promotion / Relegation Play-offs",
         ]),
    # Iter 300 — Euro Qualifiers.  Catalog already has
    # "Euro Qualifying"; add a seed row + canonical aliases so the
    # whitelist and the schedule filter agree.
    _row("Euro Qualifying",             None, international=True,
         aliases=[
             "Euro Qualifiers",
             "UEFA Euro Championship - Qualification",
             "European Championship - Qualification",
         ]),
    # Confirmed live on Betway at
    # /g/en/sports/grp/soccer/uefa-club-competitions/uefa-europa-cup-women
    # (2026-11-11) — was missing, causing country_not_verified_on_betway
    # drops for 'World' / 'UEFA Europa Cup - Women' fixtures.
    _row("UEFA Europa Cup Women",       None, international=True,
         aliases=["UEFA Europa Cup - Women"]),
    # AFC
    _row("AFC Champions League",        None, international=True),
    _row("AFC Champions League Two",    None, international=True),
    # Iter 300 — CAF (Africa) continental + national-team
    # competitions.  Africa Cup of Nations FINALS and QUALIFIERS
    # are DISTINCT entities on both API-Sports and Betway; merging
    # them would let a finals-only whitelist auto-disable the
    # qualifier (or vice versa) during odd scrape windows.
    _row("Africa Cup of Nations",       None, international=True,
         aliases=["AFCON", "African Cup of Nations"]),
    _row("Africa Cup of Nations Qualifying", None, international=True,
         aliases=[
             "AFCON Qualifying",
             "AFCON Qualifiers",
             "Africa Cup of Nations - Qualification",
             "Africa Cup of Nations Qualifiers",
             "CAF - Africa Cup of Nations - Qualification",
         ]),
    _row("CAF Champions League",        None, international=True,
         aliases=["CAF - Champions League"]),
    _row("CAF Confederation Cup",       None, international=True,
         aliases=["CAF - Confederation Cup"]),
    # CONCACAF — DO NOT MERGE with UEFA / CAF.  Each confederation
    # runs its OWN Nations League / qualifying tree; mixing them
    # would route Honduras-vs-Mexico through the UEFA whitelist.
    _row("CONCACAF Central American Cup", None, international=True),
    _row("CONCACAF Gold Cup",           None, international=True),
    _row("CONCACAF Champions Cup",      None, international=True,
         aliases=["CONCACAF Champions League"]),
    _row("CONCACAF Nations League",     None, international=True,
         aliases=["CONCACAF Nations League Finals"]),
    _row("CONCACAF Nations League Qualifying", None, international=True,
         aliases=[
             "CONCACAF Nations League - Qualification",
             "CONCACAF Nations League Qualifiers",
         ]),
    # CONMEBOL
    _row("Copa Libertadores",           None, international=True),
    _row("Copa Sudamericana",           None, international=True),
    # International club
    _row("Gulf Club Champions League",  None, international=True),
    # International friendlies — our schedule/predictions pipeline
    # emits country="World", league="Friendlies" for these fixtures.
    # Confirmed live on Betway at
    # /g/en/sports/grp/soccer/international/friendlies (2026-11-11).
    _row("Friendlies",                  None, international=True,
         aliases=["International Friendlies", "Friendly", "Friendlies International"]),
]

# ─── Country-anchored competitions ───────────────────────────────────
# Grouped by country for readability; stored flat.
BY_COUNTRY: List[Tuple[str, List[Tuple[str, Optional[List[str]]]]]] = [
    ("Albania", [("1st Division", None), ("Super League", None)]),
    ("Angola",  [("Girabola", None)]),
    ("Argentina", [
        ("Primera Division", ["Liga Profesional",
                              "Liga Profesional Argentina",
                              "Argentina Primera Division"]),
        ("Cup", ["Copa Argentina"]),
        ("Nacional B", ["Primera Nacional", "Primera B Nacional"]),
        ("Primera Division Reserves", ["Primera Division Reserve", "Reserve League"]),
        ("Primera Nacional Reserves", ["Primera Nacional Reserve"]),
    ]),
    ("Australia", [
        ("A-League",    ["A-League Men"]),
        ("Championship", ["A-League Women"]),
    ]),
    ("Austria", [
        ("Bundesliga",   None),
        ("Bundesliga 2", ["2. Liga", "2 Liga"]),
        ("Cup",          ["ÖFB Cup", "OFB Cup"]),
        ("2 Liga",       ["2. Liga"]),
    ]),
    ("Belgium", [
        ("Challenger Pro League", ["First Division B"]),
        ("Pro League",            ["Jupiler Pro League", "First Division A"]),
    ]),
    ("Botswana", [("Premier League", None)]),
    ("Brazil", [
        ("Serie A",            ["Brasileiro Serie A", "Campeonato Brasileiro Serie A"]),
        ("Serie B",            ["Brasileiro Serie B", "Campeonato Brasileiro Serie B"]),
        ("Copa do Brasil U20", ["Copa do Brasil Sub-20"]),
        ("Paraibano 2",        ["Campeonato Paraibano 2a Divisao"]),
        ("Paranaense Cup",     ["Copa Paranaense"]),
        ("Regional Cup U20",   ["Copa Regional Sub-20"]),
        ("U20 Matches",        ["U20 League", "Brazil U20"]),
    ]),
    ("Bulgaria", [
        ("First League",  ["Parva Liga", "First Professional League"]),
        ("Second League", ["Vtora Liga"]),
    ]),
    ("Chile",      [("Primera Division", None)]),
    ("Colombia",   [("Primera A", ["Categoria Primera A"])]),
    ("Costa Rica", [("Primera Division", None)]),
    ("Croatia", [
        ("Cup",           ["Croatian Cup"]),
        ("Premier League", ["HNL", "Prva HNL", "SuperSport HNL"]),
    ]),
    ("Cyprus",         [("1st Division", ["First Division"])]),
    ("Czech Republic", [
        ("1 Liga",    ["Chance Liga", "First League"]),
        ("Cup",       ["Czech Cup"]),
        ("U19 League", ["U19 Liga"]),
    ]),
    ("Denmark", [
        ("Superligaen",       ["Superliga"]),  # explicit alias from user
        ("Cup",               ["Danish Cup", "DBU Pokalen"]),
        ("1st Division",      ["1. Division", "NordicBet Liga"]),
        ("A-Liga Women",      ["Elitedivisionen"]),
        ("Denmark U19 League", ["U19 Liga"]),
    ]),
    ("Ecuador",     [("Cup", ["Copa Ecuador"]), ("Serie B", None)]),
    ("Egypt",       [("Premier League", None)]),
    ("El Salvador", [("Liga de Ascenso", ["Segunda Division"])]),
    ("England", [
        ("Premier League", None),
        ("FA Cup", None),
        ("EFL Cup", ["League Cup", "Carabao Cup"]),
        ("EFL Trophy", None),
        ("Championship", None),
        ("League One", None),
        ("League Two", None),
        ("National League", None),
        ("National League North", None),
        ("National League South", None),
        ("Northern Premier League Division One East",
         ["Non League Premier - Northern Division One East"]),
        ("Northern Premier League Division One Midlands",
         ["Non League Premier - Northern Division One Midlands"]),
        ("Northern Premier League Division One West",
         ["Non League Premier - Northern Division One West"]),
        ("Southern League Premier Central",
         ["Non League Premier - Southern Central"]),
        ("Southern League Premier South",
         ["Non League Premier - Southern South"]),
        ("Southern League Division One South",
         ["Non League Premier - Southern Division One South"]),
        ("Isthmian League Premier",
         ["Non League Premier - Isthmian"]),
        ("Isthmian League North",
         ["Non League Premier - Isthmian North"]),
        ("Isthmian League South Central",
         ["Non League Premier - Isthmian South Central"]),
        ("Northern Premier League",
         ["Non League Premier - Northern"]),
        ("Professional Development League", None),
        ("Super League Women", ["Women's Super League", "WSL"]),
    ]),
    ("Estonia", [("Meistriliiga", None)]),
    ("Finland", [("Veikkausliiga", None)]),
    ("France", [
        ("Ligue 1", None),
        ("Ligue 2", None),
        ("Coupe de France", None),
        ("Ligue 3", ["National", "Championnat National"]),
    ]),
    ("Germany", [
        ("Bundesliga", None),
        ("DFB Pokal", ["DFB-Pokal"]),
        ("3 Liga", ["3. Liga"]),
        ("Regionalliga", None),
        ("Bundesliga Women", ["Frauen Bundesliga"]),
    ]),
    ("Gibraltar",  [("Football League", ["Gibraltar Football League", "National League"])]),
    ("Greece",     [("Super League", ["Super League 1"]), ("Cup", ["Greek Cup"])]),
    ("Hong Kong",  [("U22 Matches", None)]),
    ("Hungary",    [("Cup", ["Magyar Kupa"]),
                    ("NBI", ["NB I", "NB1", "OTP Bank Liga"])]),  # explicit alias
    ("India", [
        ("Super League",           ["Indian Super League", "ISL"]),
        ("Bangalore Super Division", None),
        ("I-League 3",             None),
    ]),
    ("Indonesia", [("Super League", ["Liga 1"])]),
    ("Ireland",   [("Premier Division", ["League of Ireland Premier Division"]),
                   ("First Division", ["League of Ireland First Division"])]),
    ("Israel",    [("Premier League", ["Ligat ha'Al"])]),
    ("Italy", [
        ("Serie A", None),
        ("Serie B", None),
        ("Serie C", None),
        ("Serie D", None),
        ("Coppa Italia", None),
        ("Coppa Italia Serie C", None),
        ("Serie B Women", ["Serie B Femminile"]),
    ]),
    ("Japan", [
        ("J1 League", ["J League", "J. League"]),
        ("League Cup", ["J. League Cup", "YBC Levain Cup"]),
        ("WE League", None),
    ]),
    ("Kuwait", [("Premier League", ["Kuwaiti Premier League"])]),
    ("Malta",  [("Premier League", ["Maltese Premier League"])]),
    ("Mexico", [
        ("Liga MX", None),
        ("Liga TDP", ["Serie B / Liga TDP"]),
        ("Liga de Expansion MX", ["Ascenso MX"]),
    ]),
    ("Montenegro", [("First League", ["Prva Liga"])]),
    ("Morocco",    [("Botola", ["Botola Pro"])]),
    ("Myanmar",    [("U20 Matches", None)]),
    ("Netherlands", [
        ("Eredivisie", None),
        ("Eerste Divisie", None),
    ]),
    ("New Zealand",      [("National League Women", None)]),
    ("Northern Ireland", [("Premiership", ["NIFL Premiership"]),
                          ("NCL Premier",  ["NIFL Championship"])]),
    ("Norway",   [("Eliteserien", None), ("Cup", ["Norwegian Cup"])]),
    ("Panama",   [("Liga Prom", ["LPF Panama"])]),
    ("Paraguay", [("Cup", ["Copa Paraguay"]),
                  ("Primera Division", ["Division Profesional"])]),
    ("Peru",     [("Liga 1", ["Primera Division", "Liga 1 Peru"])]),
    ("Poland",   [("Cup", ["Polish Cup", "Puchar Polski"]),
                  ("Ekstraklasa", None)]),
    ("Portugal", [
        ("Primeira Liga", ["Liga Portugal"]),  # explicit alias
        ("League Cup",    ["Taca da Liga", "Allianz Cup"]),
        ("Liga 2",        ["Liga Portugal 2", "Segunda Liga"]),
        ("U23 Matches",   ["Liga Revelacao U23"]),
    ]),
    ("Qatar",   [("Second Division", ["QSL Division 2"])]),
    ("Romania", [("Cup", ["Cupa Romaniei"]), ("Liga I", ["SuperLiga"])]),
    ("Rwanda",  [("Premier League", ["Rwanda Premier League"])]),
    ("Saudi Arabia", [
        ("Division 2", None),
        ("First Division", ["Yelo League"]),
        ("Pro League",     ["Saudi Pro League"]),
    ]),
    ("Scotland", [
        ("Premiership",     ["SPFL Premiership"]),
        ("Championship",    ["SPFL Championship"]),
        ("League One",      ["SPFL League One"]),
        ("League Two",      ["SPFL League Two"]),
        ("FA Cup",          ["Scottish Cup"]),
        ("League Cup",      ["Scottish League Cup", "Premier Sports Cup"]),
        ("Lowland League",  ["Football League - Lowland League"]),
    ]),
    ("Serbia",   [("Super League", ["Super Liga", "SuperLiga"])]),
    ("Slovakia", [("1 Liga", ["Fortuna Liga", "First League"]),
                  ("U19 Matches", None)]),
    ("Slovenia", [("1 Liga", ["PrvaLiga", "SNL", "1. SNL"]), ("2 Liga", ["2 SNL", "2. SNL"])]),
    ("South Korea", [("K-League", ["K League 1"]),
                     ("WK-League Women", ["WK-League"])]),
    ("Spain", [
        ("La Liga",         ["Primera Division", "LaLiga"]),
        ("La Liga 2",       ["Segunda Division", "LaLiga 2"]),
        ("Copa del Rey",    None),
        ("Tercera Division", ["Tercera RFEF"]),
    ]),
    ("Sweden",      [("Allsvenskan", None), ("Superettan", None)]),
    ("Switzerland", [("Super League", ["Swiss Super League"])]),
    ("Turkey",      [("Super Lig", ["Süper Lig", "Super Lig"]),
                     ("1 Lig", ["1. Lig", "TFF 1. Lig"])]),
    ("Ukraine",     [("Cup", ["Ukrainian Cup"]),
                     ("Premier League", ["Ukrainian Premier League"])]),
    ("United States", [("MLS", ["Major League Soccer"])]),
    ("Uruguay",     [("Cup", ["Copa Uruguay"]),
                     ("Primera Division", None),
                     ("Reserve League", None)]),
    ("Venezuela",   [("Primera Division", None)]),
    ("Wales",       [("Championship", ["Cymru Premier"])]),
]


def all_seed_rows() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    rows.extend(INTL)
    for country, lst in BY_COUNTRY:
        for betway_name, aliases in lst:
            rows.append(_row(betway_name, country, aliases=aliases))
    return rows
