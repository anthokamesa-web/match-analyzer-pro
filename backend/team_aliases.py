"""Team-name alias system.

Maps the many ways one team can appear across data sources (API-Sports,
SofaScore, Betway, etc.) to a single canonical key, so the Betway
matcher doesn't miss a fixture just because two sources spell it
differently.

Two layers:
1. SEED_ALIASES — hard-coded, ships with the app, ~140 well-known cases
   (PSG ↔ Paris Saint Germain, 1899 Hoffenheim ↔ Hoffenheim, etc.).
2. Learned aliases — persisted in MongoDB `team_aliases` collection,
   added at runtime via the user-confirmation popup.

`canonical_team(name)` returns the canonical key for any input.
`teams_equal(a, b)` is True iff both resolve to the same canonical.
`teams_similar(a, b)` adds a fuzzy fallback (token subset OR difflib).
"""
from __future__ import annotations

import logging
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Dict, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────
# Seed dictionary — canonical_form: [list of common aliases]
#
# Canonical form is lowercase + diacritic-stripped + punctuation-stripped.
# Aliases are normalised the same way at lookup time.
# ──────────────────────────────────────────────────────────────────────
SEED_ALIASES: Dict[str, List[str]] = {
    # ── England ────────────────────────────────────────────────────
    "manchester united": ["man utd", "man united", "manchester utd"],
    "manchester city": ["man city"],
    "tottenham": ["spurs", "tottenham hotspur"],
    "wolverhampton": ["wolves", "wolverhampton wanderers"],
    "newcastle": ["newcastle united"],
    "west ham": ["west ham united"],
    "leeds": ["leeds united"],
    "leicester": ["leicester city"],
    "brighton": ["brighton hove albion", "brighton and hove albion"],
    "nottingham forest": ["forest", "nottm forest"],
    "sheffield united": ["sheff utd", "sheff united"],
    "sheffield wednesday": ["sheff wed", "sheff wednesday"],
    "norwich": ["norwich city"],
    "stoke": ["stoke city"],
    "ipswich": ["ipswich town"],
    "hull": ["hull city"],
    "luton": ["luton town"],

    # ── Spain ──────────────────────────────────────────────────────
    "barcelona": ["fc barcelona", "barca"],
    "real madrid": ["real madrid cf"],
    "atletico madrid": [
        "atletico de madrid", "atl madrid",
        "club atletico de madrid", "atletico",
    ],
    "athletic bilbao": ["athletic club", "athletic"],
    "real sociedad": ["sociedad"],
    "real betis": ["betis", "real betis balompie"],
    "celta vigo": ["celta de vigo", "celta"],
    "rayo vallecano": ["rayo"],
    "real valladolid": ["valladolid"],
    "real mallorca": ["mallorca", "rcd mallorca"],
    "deportivo alaves": ["alaves"],
    "espanyol": ["rcd espanyol"],
    "getafe": ["getafe cf"],
    "villarreal": ["villarreal cf"],
    "valencia": ["valencia cf"],
    "girona": ["girona fc"],
    "las palmas": ["ud las palmas"],
    "osasuna": ["ca osasuna"],

    # ── Germany ────────────────────────────────────────────────────
    "bayern munich": [
        "bayern munchen", "bayern", "fc bayern", "fc bayern munich",
        "fc bayern munchen",
    ],
    "borussia dortmund": ["dortmund", "bvb", "bvb dortmund"],
    "borussia monchengladbach": [
        "monchengladbach", "gladbach", "borussia mgladbach",
    ],
    "rb leipzig": ["leipzig", "rasenballsport leipzig"],
    "bayer leverkusen": ["leverkusen", "bayer 04 leverkusen"],
    "hoffenheim": ["1899 hoffenheim", "tsg hoffenheim", "tsg 1899 hoffenheim"],
    "eintracht frankfurt": ["frankfurt", "eintracht"],
    "stuttgart": ["vfb stuttgart"],
    "wolfsburg": ["vfl wolfsburg"],
    "koln": ["1 fc koln", "fc koln", "1 fc cologne", "cologne"],
    "union berlin": ["1 fc union berlin", "fc union berlin"],
    "augsburg": ["fc augsburg"],
    "bochum": ["vfl bochum"],
    "werder bremen": ["bremen"],
    "heidenheim": ["fc heidenheim", "1 fc heidenheim"],
    "hamburg": ["hamburger sv", "hsv"],
    "st pauli": ["fc st pauli"],
    "nurnberg": ["fc nurnberg", "1 fc nurnberg", "nuremberg", "fc nuremberg", "1 fc nuremberg"],
    "schalke": ["schalke 04", "fc schalke 04"],
    "hertha berlin": ["hertha bsc", "hertha"],
    "darmstadt": ["sv darmstadt 98", "darmstadt 98"],
    "mainz": ["mainz 05", "fsv mainz 05"],

    # ── Italy ──────────────────────────────────────────────────────
    "inter milan": [
        "inter", "internazionale", "fc internazionale",
        "internazionale milano",
    ],
    "ac milan": ["milan"],
    "juventus": ["juve", "juventus fc"],
    "napoli": ["ssc napoli"],
    "roma": ["as roma"],
    "lazio": ["ss lazio"],
    "fiorentina": ["acf fiorentina"],
    "atalanta": ["atalanta bc"],
    "torino": ["torino fc"],
    "udinese": ["udinese calcio"],
    "genoa": ["genoa cfc"],
    "bologna": ["bologna fc"],
    "verona": ["hellas verona"],
    "lecce": ["us lecce"],
    "empoli": ["empoli fc"],
    "monza": ["ac monza"],
    "como": ["como 1907"],
    "cagliari": ["cagliari calcio"],
    "salernitana": ["us salernitana"],

    # ── France ─────────────────────────────────────────────────────
    "paris saint germain": ["psg", "paris sg", "paris s g"],
    "marseille": [
        "om", "olympique marseille", "olympique de marseille",
    ],
    "lyon": ["ol", "olympique lyonnais", "olympique lyon"],
    "monaco": ["as monaco"],
    "nice": ["ogc nice"],
    "lens": ["rc lens"],
    "lille": ["losc lille", "lille osc"],
    "rennes": ["stade rennes", "stade rennais"],
    "nantes": ["fc nantes"],
    "metz": ["fc metz"],
    "brest": ["stade brestois"],
    "lorient": ["fc lorient"],
    "strasbourg": ["rc strasbourg"],
    "toulouse": ["toulouse fc"],
    "le havre": ["havre ac"],
    "reims": ["stade reims", "stade de reims"],
    "saint etienne": ["as saint etienne"],

    # ── Portugal ───────────────────────────────────────────────────
    "porto": ["fc porto"],
    "sporting cp": ["sporting", "sporting lisbon"],
    "benfica": ["sl benfica"],
    "braga": ["sc braga"],
    "vitoria sc": ["vitoria guimaraes", "guimaraes"],

    # ── Netherlands ────────────────────────────────────────────────
    "ajax": ["afc ajax", "ajax amsterdam"],
    "psv": ["psv eindhoven"],
    "feyenoord": ["feyenoord rotterdam"],
    "az alkmaar": ["az"],
    "volendam": ["fc volendam"],
    "twente": ["fc twente"],
    "heracles almelo": ["heracles"],
    "pec zwolle": ["zwolle"],
    "go ahead eagles": ["go ahead", "ga eagles"],
    "fortuna sittard": ["sittard"],
    "sparta rotterdam": ["sparta"],
    "nec nijmegen": ["nec"],
    "rkc waalwijk": ["rkc", "waalwijk"],
    "nac breda": ["nac"],
    "fc utrecht": ["utrecht"],
    "fc groningen": ["groningen"],
    "sc heerenveen": ["heerenveen"],

    # ── Turkey ─────────────────────────────────────────────────────
    "galatasaray": ["galatasaray sk"],
    "fenerbahce": ["fenerbahce sk"],
    "besiktas": ["besiktas jk"],
    "trabzonspor": ["trabzonspor as"],
    "fatih karagumruk": [
        "fatih karagumruk istanbul", "karagumruk", "karagumruk istanbul",
    ],
    "genclerbirligi": ["genclerbirligi sk", "genclerbirligi s k"],
    "kasimpasa": ["kasimpasa sk"],
    "kayserispor": ["kayseri spor"],
    "antalyaspor": ["antalya spor", "fraport tav antalyaspor"],
    "alanyaspor": ["alanya spor", "corendon alanyaspor"],
    "rizespor": ["caykur rizespor", "rize spor"],
    "kocaelispor": ["kocaeli spor"],
    "eyupspor": ["eyup spor", "ikas eyupspor"],
    "samsunspor": ["samsun spor"],
    "konyaspor": ["konya spor", "tumosan konyaspor"],
    "gaziantep": ["gaziantep fk", "gaziantep spor"],
    "bodrum": ["bodrumspor", "bodrum fk"],
    "hatayspor": ["hatay spor"],
    "sivasspor": ["sivas spor", "demir grup sivasspor"],
    "istanbul basaksehir": ["basaksehir", "rams basaksehir"],
    "adana demirspor": ["adana", "yukatel adana demirspor"],

    # ── Brazil ─────────────────────────────────────────────────────
    "flamengo": ["cr flamengo", "flamengo rj"],
    "palmeiras": ["se palmeiras"],
    "corinthians": ["sc corinthians"],
    "sao paulo": ["sao paulo fc"],
    "santos": ["santos fc"],
    "internacional": ["sc internacional", "internacional rs", "inter rs"],
    "gremio": ["gremio fbpa", "gremio rs", "gremio porto alegre"],
    "atletico mineiro": ["atletico mg", "ca mineiro", "atletico mineiro mg"],
    "cruzeiro": ["cruzeiro ec", "cruzeiro mg"],
    "fluminense": ["fluminense fc", "fluminense rj"],
    "vasco da gama": ["vasco", "vasco rj", "cr vasco da gama"],
    "botafogo": ["botafogo fr", "botafogo rj"],
    "athletico paranaense": ["athletico pr", "athletico", "club athletico paranaense"],
    "atletico goianiense": ["atletico go", "atletico goiania"],
    "bahia": ["ec bahia", "esporte clube bahia"],
    "bragantino": ["rb bragantino", "red bull bragantino"],
    "mirassol": ["mirassol fc"],
    "chapecoense": ["chapecoense af", "chape"],
    "ceara": ["ceara sc"],
    "fortaleza": ["fortaleza ec"],
    "vitoria": ["ec vitoria", "vitoria ba"],
    "juventude": ["ec juventude"],
    "cuiaba": ["cuiaba ec"],
    "criciuma": ["criciuma ec"],
    "goias": ["goias ec"],
    "sport recife": ["sport", "sport club do recife"],
    # Serie B
    "avai": ["avai fc", "avaí"],
    "america mineiro": ["america mg", "américa mineiro", "america mg mg"],
    "operario": ["operario-pr", "operario pr", "operário pr", "operario ferroviario"],
    "sao bernardo": ["são bernardo", "sao bernardo fc"],
    "novorizontino": ["novorizontino sp"],
    "remo": ["clube do remo"],
    "coritiba": ["coritiba fc", "coxa"],
    "paysandu": ["paysandu sc"],
    "amazonas": ["amazonas fc"],
    "athletic club": ["athletic club mg"],
    # Serie C
    "ferroviaria": ["ferroviária", "afe"],
    "figueirense": ["figueirense fc"],
    "ypiranga": ["ypiranga-rs", "ypiranga rs", "ypiranga erechim"],
    "floresta": ["floresta ec"],
    "volta redonda": ["volta redonda fc"],
    "maringa": ["maringá", "maringa fc"],
    "anapolina": ["anapolina go"],
    "csa": ["csa al"],
    "abc": ["abc fc", "abc rn"],
    "botafogo sp": ["botafogo-sp", "botafogo sao paulo"],
    # Serie D
    "nova iguacu": ["nova iguaçu", "nova iguacu fc"],
    "sao luiz": ["são luiz", "sao luiz rs"],
    "primavera mg": ["primavera", "primavera-mg"],
    "araguaina": ["araguaína", "araguaina to"],
    "parnahyba": ["parnahyba sport club"],
    "atletico alagoinhas": ["atlético alagoinhas", "atletico alagoinhas ba"],
    "democrata gv": ["democrata gv mg", "democrata governador valadares"],
    "gas": ["gas rr", "gas roraima"],
    # Common misc Brazilian suffixes
    "chapecoense-sc": ["chapecoense", "chapecoense sc"],

    # ── Argentina ──────────────────────────────────────────────────
    "boca juniors": ["ca boca juniors", "boca"],
    "river plate": ["ca river plate", "river"],
    "racing club": ["racing", "racing club avellaneda"],
    "independiente": ["ca independiente"],
    "san lorenzo": ["san lorenzo de almagro"],
    "estudiantes": ["estudiantes la plata", "estudiantes de la plata"],
    "gimnasia la plata": [
        "gimnasia y esgrima la plata", "gimnasia esgrima la plata",
        "gimnasia l p", "gelp",
    ],
    "gimnasia mendoza": [
        "gimnasia y esgrima mendoza", "gimnasia esgrima mendoza", "gimnasia m",
    ],
    "argentinos juniors": ["argentinos jrs", "argentinos"],
    "velez sarsfield": ["velez", "velez sarsfield ca"],
    "newells old boys": ["newells", "newell's old boys", "ca newell s old boys"],
    "rosario central": ["central rosario", "ca rosario central"],
    "huracan": ["ca huracan"],
    "tigre": ["ca tigre", "club atletico tigre"],
    "lanus": ["ca lanus"],
    "banfield": ["ca banfield"],
    "talleres": ["talleres cordoba", "ca talleres cordoba"],
    "godoy cruz": ["godoy cruz mendoza"],
    "atletico tucuman": ["atl tucuman", "ca tucuman"],
    "belgrano cordoba": ["belgrano de cordoba", "belgrano"],
    "sarmiento junin": ["sarmiento", "ca sarmiento", "sarmiento de junin"],
    "aldosivi": ["ca aldosivi"],
    "defensa y justicia": ["defensa justicia"],
    "independiente rivadavia": [
        "ca independiente rivadavia", "independ rivadavia", "rivadavia mendoza",
    ],
    "platense": ["club atletico platense"],
    "instituto": ["instituto cordoba"],
    "barracas central": ["central cordoba", "ca barracas central"],
    "central cordoba": ["central cordoba santiago", "ca central cordoba"],
    "deportivo riestra": ["riestra"],
    "union santa fe": ["union sf", "union de santa fe"],
    "estudiantes rio cuarto": ["estudiantes rc"],

    # ── Belgium (Jupiler Pro League) ───────────────────────────────
    "anderlecht": ["rsc anderlecht", "royal sporting club anderlecht"],
    "club brugge": ["club brugge kv", "fc brugge", "club brugge fc"],
    "kaa gent": ["gent", "ka gent"],
    "kv mechelen": ["mechelen", "yellow blue mechelen"],
    "royal antwerp": ["antwerp", "royal antwerp fc", "rafc"],
    "standard liege": ["standard de liege", "rcs liege"],
    "krc genk": ["genk", "rc genk"],
    "fcv dender": ["dender", "fc dender"],
    "raal la louviere": ["la louviere", "raal", "raal la louviere fc"],
    "oh leuven": ["leuven", "oud heverlee leuven"],
    "kvc westerlo": ["westerlo", "kvc westerlo"],
    "cercle brugge": ["cercle brugge ksv"],
    "sint truiden": ["stvv", "st truiden", "saint truiden"],
    "union saint gilloise": ["union sg", "royale union saint gilloise"],
    "sporting charleroi": ["charleroi", "rcs charleroi"],
    "kortrijk": ["kv kortrijk"],
    "eupen": ["kas eupen"],
    "beerschot": ["k beerschot va"],

    # ── MLS Next Pro ───────────────────────────────────────────────
    "real monarchs": ["real monarchs slc", "real monarchs salt lake"],
    "connecticut fc": ["ct united", "connecticut united"],
    "houston dynamo ii": ["houston dynamo fc ii", "dynamo ii"],
    "austin fc ii": ["austin ii"],
    "toronto fc ii": ["toronto ii"],
    "sporting kc ii": ["sporting kansas city ii"],
    "new york rb ii": ["new york red bulls ii", "ny red bulls ii", "ny rb ii"],
    "north texas": ["north texas sc", "ntx"],
    "crown legacy": ["crown legacy fc", "charlotte ii"],
    "chattanooga fc": ["chattanooga"],
    "huntsville city": ["huntsville city fc"],
    "tacoma defiance": ["tacoma"],
    "philadelphia union ii": ["philly union ii"],
    "new england revolution ii": ["new england ii", "ne revolution ii"],
    "fc cincinnati ii": ["cincinnati ii"],
    "los angeles fc ii": ["lafc ii"],
    "columbus crew ii": ["crew ii"],
    "inter miami ii": ["miami ii", "inter miami cf ii"],
    "vancouver whitecaps ii": ["whitecaps ii"],
    "portland timbers ii": ["timbers ii"],
    "orlando city ii": ["orlando ii"],
    "colorado rapids ii": ["rapids ii"],

    # ── Mexico ─────────────────────────────────────────────────────
    "club america": ["america"],
    "guadalajara": ["chivas", "cd guadalajara", "guadalajara chivas"],
    "tigres uanl": ["tigres", "uanl tigres"],
    "monterrey": ["cf monterrey", "rayados"],
    "cruz azul": ["club cruz azul", "la maquina"],
    "pumas unam": ["pumas", "unam pumas", "u.n.a.m. - pumas", "unam"],
    "atlas": ["atlas fc", "atlas guadalajara"],
    "pachuca": ["cf pachuca", "tuzos"],
    "leon": ["club leon"],
    "toluca": ["deportivo toluca"],
    "tijuana": ["club tijuana", "xolos"],
    "santos laguna": ["santos"],
    "necaxa": ["club necaxa"],
    "puebla": ["club puebla"],
    "queretaro": ["club queretaro", "gallos blancos"],
    "mazatlan": ["mazatlan fc"],
    "atletico san luis": ["san luis", "atl san luis"],
    "juarez": ["fc juarez", "bravos"],
    # Liga de Expansión MX (Mexican second tier)
    "tampico madero": ["jaiba brava", "cds tampico madero", "tm futbol club"],
    "cancun": ["cancun fc"],
    "tepatitlan": ["tepatitlan fc", "tepa"],
    "mineros de zacatecas": ["mineros", "zacatecas"],
    "atlante": ["atlante fc", "potros de hierro"],
    "leones negros": ["leones negros udg", "udg"],
    "venados": ["venados fc"],
    "celaya": ["celaya fc"],
    "dorados": ["dorados de sinaloa", "dorados sinaloa"],
    "alebrijes oaxaca": ["alebrijes", "oaxaca"],
    "raya2": ["raya2 expansion", "raya dos"],
    "tlaxcala": ["tlaxcala fc"],
    "atletico la paz": ["la paz"],
    "correcaminos": ["correcaminos uat"],

    # ── Scotland ───────────────────────────────────────────────────
    "celtic": ["celtic fc"],
    "rangers": ["rangers fc"],
    "hearts": ["heart of midlothian"],
    "hibernian": ["hibs"],

    # ── USA ────────────────────────────────────────────────────────
    "inter miami": ["inter miami cf"],
    "la galaxy": ["los angeles galaxy"],
    "lafc": ["los angeles fc"],
    "new york city": ["nycfc", "new york city fc"],
    "new york red bulls": ["red bulls", "ny red bulls"],
    "atlanta united": ["atlanta utd", "atlanta united fc"],
    "cf montreal": ["montreal", "club de foot montreal", "montreal impact"],
    "columbus crew": ["crew", "columbus crew sc"],
    "minnesota united": ["minnesota utd", "minnesota united fc", "mn united"],
    "new england revolution": ["new england", "ne revolution", "revolution"],
    "charlotte fc": ["charlotte"],
    "fc dallas": ["dallas"],
    "fc cincinnati": ["cincinnati"],
    "philadelphia union": ["philadelphia", "philly union"],
    "nashville sc": ["nashville"],
    "houston dynamo": ["houston", "houston dynamo fc"],
    "colorado rapids": ["colorado", "rapids"],
    "chicago fire": ["chicago fire fc", "chicago"],
    "orlando city": ["orlando city sc", "orlando"],
    "real salt lake": ["salt lake", "rsl"],
    "san jose earthquakes": ["san jose", "earthquakes"],
    "seattle sounders": ["seattle", "seattle sounders fc"],
    "portland timbers": ["portland", "timbers"],
    "vancouver whitecaps": ["whitecaps", "vancouver", "vancouver whitecaps fc"],
    "sporting kansas city": ["sporting kc", "kansas city"],
    "toronto fc": ["toronto", "tfc"],
    "dc united": ["d c united", "washington dc united"],
    "st louis city": ["st louis", "st louis city sc"],
    "san diego fc": ["san diego"],
    "austin fc": ["austin"],

    # ── Serbia / Eastern Europe (UEL / UECL regulars) ──────────────
    # Iter 90d — Betway uses the English names (Red Star Belgrade,
    # Partizan Belgrade) while API-Sports / our schedule emit the
    # native names (FK Crvena Zvezda, FK Partizan). Match card finder
    # kept failing on these fixtures ("not listed on Betway").
    "red star belgrade": [
        "crvena zvezda", "fk crvena zvezda",
        "fk crvena zvezda beograd", "red star",
    ],
    "partizan belgrade": [
        "partizan", "fk partizan", "fk partizan beograd",
    ],
    "legia warsaw": ["legia", "legia warszawa"],
    "lech poznan": ["lech", "kkp lech poznan"],
    "jagiellonia bialystok": ["jagiellonia"],
    "rakow czestochowa": ["rakow"],
    "dynamo kyiv": ["dinamo kiev", "dynamo kiev", "fc dynamo kyiv", "fc dynamo kiev"],
    "shakhtar donetsk": ["shakhtar", "fc shakhtar donetsk"],
    "dinamo zagreb": ["gnk dinamo zagreb", "dinamo"],
    "hajduk split": ["hnk hajduk split", "hajduk"],
    "slavia prague": ["slavia praha", "sk slavia prague", "sk slavia praha"],
    "sparta prague": ["sparta praha", "ac sparta praha"],
    "ferencvaros": ["ferencvarosi tc", "fradi"],
    "red bull salzburg": ["salzburg", "fc salzburg", "rb salzburg"],
    "sturm graz": ["sk sturm graz"],
    "rapid vienna": ["rapid wien", "sk rapid wien"],
    "basaksehir": ["istanbul basaksehir"],
    "midtjylland": ["fc midtjylland"],
    "nordsjaelland": ["fc nordsjaelland"],
    "copenhagen": ["fc copenhagen", "fck"],
    "paok": ["paok thessaloniki", "paok fc"],
    "aek athens": ["aek fc", "aek"],
    "panathinaikos": ["panathinaikos fc"],
    "olympiakos": ["olympiakos piraeus", "olympiacos"],
    "kairat almaty": ["kairat", "fc kairat almaty", "fc kairat"],
    # Ticket 288530 - youth / women's sides: Betway adds the city (or
    # writes "Women") where our feed does not.
    "kairat almaty u19": ["kairat u19"],
    "kairat almaty w": ["kairat w", "kairat women", "kairat almaty women"],
    "universidad catolica": ["u catolica", "u. catolica", "univ catolica"],
    "cska sofia": ["pfc cska sofia"],
    "ludogorets": ["ludogorets razgrad", "pfc ludogorets"],
    "crvena zvezda u18": ["red star u18", "red star belgrade u18"],

    # ── International national teams (aliases Betway uses vs our feed) ──
    # Betway lists the ISO/UEFA current name "North Macedonia"; feeds
    # (API-Sports, Sportradar) still ship the pre-2019 "FYR Macedonia"
    # / "Macedonia" strings for the same country.
    "north macedonia": [
        "fyr macedonia", "f.y.r. macedonia", "f.y.r.o.m.", "fyrom",
        "macedonia", "republic of macedonia", "northern macedonia",
    ],
    # Variants we see from different feeds for the same national side.
    "czechia": ["czech republic", "cz"],
    "turkiye": ["turkey", "türkiye"],
    "ivory coast": ["cote d'ivoire", "côte d'ivoire"],
    "south korea": ["korea republic", "republic of korea", "korea south"],
    "north korea": ["korea dpr", "dpr korea", "korea north"],
    "iran": ["ir iran", "islamic republic of iran"],
    "usa": ["united states", "united states of america", "us"],
    "republic of ireland": ["ireland", "eire"],
}

# ──────────────────────────────────────────────────────────────────────
# Normalisation primitives
# ──────────────────────────────────────────────────────────────────────
_PREFIX_NOISE_RE = re.compile(
    r"^(fc|afc|sc|cf|ac|ss|ssc|as|cs|cd|cr|ca|us|sl|rc|sd|sp|tsg|vfb|"
    r"vfl|sv|sk|ud|sf|club|cf|cs|fk)\b\s*",
    re.IGNORECASE,
)
_SUFFIX_NOISE_RE = re.compile(
    r"\b(fc|cf|sc|cs|cd|cr|ca|jk|sk|as|ec|club)\s*$",
    re.IGNORECASE,
)
# Year prefix like "1899 hoffenheim" or "1860 munchen".
_LEADING_DIGITS_RE = re.compile(r"^(18|19|20)\d{2}\s+")

# Latin-extended chars that NFKD does NOT decompose to ASCII (they have
# no combining-mark form), so the subsequent ascii-encode step would
# strip them entirely.  Map them explicitly BEFORE NFKD so we end up
# with the closest ASCII letter instead.  Without this:
#   "Kasımpaşa" → NFKD → "Kası̇mpas̨a" → ascii → "Kasmpasa" (loses ı)
# With this:
#   "Kasımpaşa" → "Kasimpasa" → ascii → "Kasimpasa" ✓
_PRE_ASCII_CHAR_MAP = str.maketrans({
    # Turkish
    "ı": "i", "İ": "I",
    "ş": "s", "Ş": "S",
    "ğ": "g", "Ğ": "G",
    # Polish / Slavic
    "ł": "l", "Ł": "L",
    # Croatian / Serbian
    "đ": "d", "Đ": "D",
    # Norwegian / Danish
    "ø": "o", "Ø": "O",
    "æ": "ae", "Æ": "AE",
    # German / Scandinavian eszett (decomposes oddly)
    "ß": "ss",
})


def _strip_diacritics(s: str) -> str:
    if not s:
        return ""
    # Map latin-extended chars to ASCII equivalents BEFORE NFKD so we
    # don't silently drop them (e.g. Turkish dotless-i `ı`).
    pre = s.translate(_PRE_ASCII_CHAR_MAP)
    return unicodedata.normalize("NFKD", pre).encode("ascii", "ignore").decode()


def _basic_norm(name: str) -> str:
    """Lowercase + ascii + collapse non-alphanum + trim."""
    s = _strip_diacritics(name).lower()
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    s = re.sub(r"\s+", " ", s)
    return s


def _strip_noise(name: str) -> str:
    """Remove club-prefix tokens and year prefixes (e.g. '1899')."""
    n = _basic_norm(name)
    n = _LEADING_DIGITS_RE.sub("", n).strip()
    prev = None
    while prev != n:
        prev = n
        n = _PREFIX_NOISE_RE.sub("", n).strip()
    n = _SUFFIX_NOISE_RE.sub("", n).strip()
    return n


# ──────────────────────────────────────────────────────────────────────
# In-memory index — key = normalised alias, value = canonical key
# Re-built whenever learned aliases are added.
# ──────────────────────────────────────────────────────────────────────
_INDEX: Dict[str, str] = {}
# Negative cache — ("a", "b") tuple sorted; user said "no, different teams".
_NEGATIVE: Set[Tuple[str, str]] = set()


def _add_to_index(canon: str, alias: str):
    a = _basic_norm(alias)
    if a:
        _INDEX[a] = canon
    s = _strip_noise(alias)
    if s:
        _INDEX[s] = canon


def _build_index_from_seed():
    _INDEX.clear()
    for canon, aliases in SEED_ALIASES.items():
        c = _basic_norm(canon)
        _INDEX[c] = c
        _INDEX[_strip_noise(canon)] = c
        for a in aliases:
            _add_to_index(c, a)


_build_index_from_seed()


def canonical_team(name: str) -> str:
    """Canonical key for `name`, falling back to a cleaned-up form."""
    if not name:
        return ""
    norm = _basic_norm(name)
    if norm in _INDEX:
        return _INDEX[norm]
    stripped = _strip_noise(name)
    if stripped and stripped in _INDEX:
        return _INDEX[stripped]
    return stripped or norm


# ──────────────────────────────────────────────────────────────────────
# Persistence (MongoDB)
# ──────────────────────────────────────────────────────────────────────
_db = None


def attach_db(db):
    """Wire the Mongo handle.  Call once during FastAPI startup."""
    global _db
    _db = db


async def load_persisted_aliases():
    """Merge every confirmed alias from MongoDB into the in-memory
    index.  Negative pairs go into `_NEGATIVE` so we don't re-prompt."""
    if _db is None:
        return
    n_pos = 0
    n_neg = 0
    async for doc in _db.team_aliases.find({}):
        canon = doc.get("canonical")
        alias = doc.get("alias")
        same = doc.get("same", True)
        if not canon or not alias:
            continue
        c = _basic_norm(canon)
        a = _basic_norm(alias)
        if same:
            _INDEX[a] = c
            _INDEX[_strip_noise(alias)] = c
            n_pos += 1
        else:
            _NEGATIVE.add((min(c, a), max(c, a)))
            n_neg += 1
    logger.info(f"team_aliases: loaded {n_pos} positive + {n_neg} negative")


async def add_alias(canonical: str, alias: str, same: bool):
    c = _basic_norm(canonical)
    a = _basic_norm(alias)
    if not c or not a:
        return
    if same:
        _INDEX[a] = c
        _INDEX[_strip_noise(alias)] = c
        # Drop any prior negative for this pair
        _NEGATIVE.discard((min(c, a), max(c, a)))
    else:
        _NEGATIVE.add((min(c, a), max(c, a)))
        # Drop any prior positive for this alias
        if _INDEX.get(a) == c:
            _INDEX.pop(a, None)
    if _db is not None:
        await _db.team_aliases.update_one(
            {"canonical": c, "alias": a},
            {"$set": {"canonical": c, "alias": a, "same": bool(same)}},
            upsert=True,
        )


def is_negative(a: str, b: str) -> bool:
    ca = _basic_norm(a)
    cb = _basic_norm(b)
    return (min(ca, cb), max(ca, cb)) in _NEGATIVE


# ──────────────────────────────────────────────────────────────────────
# Comparison helpers
# ──────────────────────────────────────────────────────────────────────
def teams_equal(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return canonical_team(a) == canonical_team(b)


# Markers that distinguish youth / women / reserve teams from the senior
# club.  When ONE side has such a marker and the other doesn't, the two
# names refer to different teams even if they share the club name.
_TEAM_VARIANT_MARKERS = (
    "u14", "u15", "u16", "u17", "u18", "u19", "u20", "u21", "u23",
    "w", "ii", "iii", "b", "c", "reserves", "youth",
)


def _has_variant_marker(name: str) -> bool:
    """Return True if `name` contains a youth/women/reserve marker
    that distinguishes it from the senior team (U18, W, II, etc.)."""
    n = _basic_norm(name)
    if not n:
        return False
    tokens = n.split()
    return any(tok in _TEAM_VARIANT_MARKERS for tok in tokens)


def teams_similar(a: str, b: str, threshold: float = 0.85) -> Tuple[bool, float]:
    """(matched, score) — token-subset OR difflib ratio ≥ threshold.

    Strict guard: when exactly ONE side has a youth/women/reserve marker
    (U18, W, II, etc.), reject the match — the marker indicates a
    different team even if the club name is shared.  Same applies when
    the SHORTER side after noise-strip has fewer than 2 long tokens —
    a single-token subset like "Mainz" ⊆ "Schott Mainz U19" must NOT
    be treated as the same team."""
    if not a or not b:
        return False, 0.0
    if teams_equal(a, b):
        return True, 1.0
    if is_negative(a, b):
        return False, 0.0
    # Variant-marker mismatch — one is youth/women/reserve, the other
    # is the senior club.  Definitely not the same team.
    if _has_variant_marker(a) != _has_variant_marker(b):
        return False, 0.0
    sa = _strip_noise(a)
    sb = _strip_noise(b)
    if not sa or not sb:
        return False, 0.0
    ta = set(t for t in sa.split() if len(t) >= 4)
    tb = set(t for t in sb.split() if len(t) >= 4)
    # Token subset is only reliable when BOTH sides have ≥2 long tokens.
    # Otherwise "Mainz" ⊆ "Schott Mainz" trivially passes for unrelated
    # clubs that just happen to share a city name.
    if (
        ta and tb
        and min(len(ta), len(tb)) >= 2
        and (ta.issubset(tb) or tb.issubset(ta))
    ):
        return True, 0.95
    score = SequenceMatcher(None, sa, sb).ratio()
    return score >= threshold, score


def text_contains_team(team: str, normalised_text: str) -> bool:
    """True if the canonical key for `team` (or its full normalised form)
    appears in `normalised_text`.  Used when scanning a full event-page
    body where the team can appear under its display name OR an alias."""
    if not team or not normalised_text:
        return False
    canon = canonical_team(team)
    if canon and canon in normalised_text:
        return True
    norm = _basic_norm(team)
    if norm and norm in normalised_text:
        return True
    return False


# ──────────────────────────────────────────────────────────────────────
# Diagnostics
# ──────────────────────────────────────────────────────────────────────
def index_size() -> int:
    return len(_INDEX)


def negative_count() -> int:
    return len(_NEGATIVE)


def all_canonicals() -> List[str]:
    return sorted({v for v in _INDEX.values()})
