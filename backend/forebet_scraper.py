"""
Forebet scraper.

Tries to fetch real per-match probabilities from forebet.com.
Forebet renders JSON-encoded probabilities into HTML attributes on each
match card; we parse them with BeautifulSoup. If the site changes layout
or blocks our IP we fall back to a derived synthetic prediction.

Returns (per match, best-effort):
    {
        'home_prob': float 0..1,
        'draw_prob': float 0..1,
        'away_prob': float 0..1,
        'over_2_5': float 0..1,
        'under_2_5': float 0..1,
        'btts_yes': float 0..1,
        'top_correct_scores': [{'score': '2-1', 'prob': 0.13}, ...],
        'source': 'forebet' | 'synthetic',
    }
"""

import logging
import os
import re
import time
from typing import Dict, List, Optional

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)


# Iter 56 — wire forebet through the same Webshare CA residential proxy
# that the Betway automation already uses.  Forebet aggressively 403s
# datacenter IPs (including Emergent's k8s egress); a residential proxy
# defeats the wall.  Falls back to direct-connect when the proxy env
# vars aren't set.
# NB: env is read lazily inside _build_proxies() so that load_dotenv()
# called by server.py AFTER this module is imported still wires through.


def _build_proxies() -> Optional[Dict[str, str]]:
    server = os.environ.get("BETWAY_PROXY_SERVER", "").strip()
    username = os.environ.get("BETWAY_PROXY_USERNAME", "").strip()
    password = os.environ.get("BETWAY_PROXY_PASSWORD", "").strip()
    if not server:
        return None
    if username and password:
        # Insert auth into URL: http://user:pass@host:port
        if "://" in server:
            scheme, rest = server.split("://", 1)
            server = f"{scheme}://{username}:{password}@{rest}"
        else:
            server = f"http://{username}:{password}@{server}"
    return {"http": server, "https": server}


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


_CACHE: Dict[str, Dict] = {}
_CACHE_TTL_SEC = 3600  # 1h

# Iter 110 — Hard cap so the date-keyed cache can't grow forever.  Keys
# are `forebet_index_YYYY-MM-DD` so in steady state we hold ~1-3 entries,
# but a long-lived process across hundreds of days would otherwise
# accumulate hundreds of dead entries with stale `expires_at`.
_CACHE_MAX_ENTRIES = 60


def _evict_expired_cache(now: float) -> None:
    for k in [k for k, v in _CACHE.items() if v.get("expires_at", 0) <= now]:
        _CACHE.pop(k, None)
    if len(_CACHE) > _CACHE_MAX_ENTRIES:
        for k, _ in sorted(_CACHE.items(), key=lambda kv: kv[1].get("expires_at", 0))[
            : len(_CACHE) - _CACHE_MAX_ENTRIES
        ]:
            _CACHE.pop(k, None)


def _synthetic_prediction(home_form: Dict, away_form: Dict) -> Dict:
    """Lightweight fallback that always returns *something* usable.

    Iter 56 fix: previously the formula `(h_score + a_score + h_concede +
    a_concede) / 4` divided expected goals by 4 → always landed in the
    1.2-1.6 range → OU 2.5 always clamped to 0.20.  Also the form dicts
    we get in production don't always carry `avg_goals_scored`/`conceded`
    — they may carry `xg_home`/`xg_away` or nothing at all.  Now reads
    multiple key fallbacks and uses the proper Poisson lambdas:
    lambda_home = expected goals for home, lambda_away = same for away,
    expected_total = lambda_home + lambda_away.
    """
    def _form_get(form: Dict, *keys, default: float) -> float:
        for k in keys:
            v = (form or {}).get(k)
            if v is not None and v > 0:
                return float(v)
        return default

    # Per-team scoring / conceding rates (typical PL: 1.3 scored, 1.2 conceded).
    h_score = _form_get(home_form, "avg_goals_scored", "xg_home", "xg_for", default=1.3)
    a_score = _form_get(away_form, "avg_goals_scored", "xg_away", "xg_for", default=1.1)
    h_concede = _form_get(home_form, "avg_goals_conceded", "xg_against", default=1.2)
    a_concede = _form_get(away_form, "avg_goals_conceded", "xg_against", default=1.4)

    # Lambdas — own attack vs opponent's defense + home advantage.
    lam_home = max(0.3, (h_score + a_concede) / 2 + 0.20)
    lam_away = max(0.3, (a_score + h_concede) / 2)

    # 1X2 probabilities — softmax of strength differential.
    home_strength = lam_home - lam_away + 0.20
    raw_h = max(0.10, 0.40 + home_strength * 0.10)
    raw_a = max(0.10, 0.30 - home_strength * 0.10)
    raw_d = max(0.18, 1.0 - raw_h - raw_a)
    s = raw_h + raw_a + raw_d
    home_prob, away_prob, draw_prob = raw_h / s, raw_a / s, raw_d / s

    # Expected goals = sum of lambdas (proper Poisson total goals).
    expected_total = lam_home + lam_away
    # P(Over 2.5) — sigmoid centered at 2.5 expected goals.
    import math as _math
    over_2_5 = 1.0 / (1.0 + _math.exp(-(expected_total - 2.5) * 1.5))
    over_2_5 = max(0.15, min(0.90, over_2_5))

    # BTTS — both teams must score at least once.
    btts_yes = (1 - _math.exp(-lam_home)) * (1 - _math.exp(-lam_away))
    btts_yes = max(0.25, min(0.92, btts_yes))

    return {
        "home_prob": round(home_prob, 3),
        "draw_prob": round(draw_prob, 3),
        "away_prob": round(away_prob, 3),
        "over_2_5": round(over_2_5, 3),
        "under_2_5": round(1 - over_2_5, 3),
        "btts_yes": round(btts_yes, 3),
        "top_correct_scores": [
            {"score": "1-1", "prob": 0.11},
            {"score": "2-1", "prob": 0.10},
            {"score": "1-0", "prob": 0.09},
            {"score": "2-0", "prob": 0.08},
            {"score": "0-0", "prob": 0.07},
        ],
        "source": "synthetic",
    }


def _parse_forebet_card(card) -> Optional[Dict]:
    """Parse one Forebet match card.

    Iter 56 — the 2026 Forebet layout uses these clean classes:
      .homeTeam / .awayTeam — team names
      .fprc                 — concatenated H/D/A pct triplet (e.g. "394120" = 39/41/20)
      .forepr               — pick label (1, X, 2)
      .ex_sc                — expected scoreline (e.g. "2 - 2")
      .avg_sc               — avg total goals (e.g. "2.58")

    The old span-based heuristic regularly returned None because the
    layout no longer emits "XX%" inline.  This rewrite reads attributes
    directly so we get clean per-card data.
    """
    try:
        home_el = card.find(class_="homeTeam")
        away_el = card.find(class_="awayTeam")
        if not home_el or not away_el:
            return None
        # Tier-1 signal: the .fprc class carries the H/D/A percentages
        # as a single concatenated number.  E.g. "394120" → 39/41/20.
        fprc = card.find(class_="fprc")
        if not fprc:
            return None
        raw = re.sub(r"\D", "", fprc.get_text(strip=True))
        if len(raw) not in (5, 6):
            return None
        # 6-char: split as 2/2/2 (e.g. 394120 → 39/41/20)
        # 5-char: split as 2/1/2 or 1/2/2 — pick the most-balanced split
        if len(raw) == 6:
            h, d, a = int(raw[0:2]), int(raw[2:4]), int(raw[4:6])
        else:
            cand1 = (int(raw[0]), int(raw[1:3]), int(raw[3:5]))
            cand2 = (int(raw[0:2]), int(raw[2]), int(raw[3:5]))
            cand3 = (int(raw[0:2]), int(raw[2:4]), int(raw[4]))
            h, d, a = max(
                [cand1, cand2, cand3],
                key=lambda c: 1 if 80 <= sum(c) <= 110 else 0,
            )
        total = (h + d + a) or 100
        home_prob = h / total
        draw_prob = d / total
        away_prob = a / total

        # Avg goals → P(Over 2.5) via sigmoid centered at 2.5.
        avg_sc_el = card.find(class_="avg_sc")
        avg_goals = None
        if avg_sc_el:
            try:
                avg_goals = float(avg_sc_el.get_text(strip=True))
            except Exception:
                avg_goals = None
        if avg_goals is None:
            # Fall back to expected score: parse "2 - 2" → 2+2 = 4
            ex_sc_el = card.find(class_="ex_sc")
            if ex_sc_el:
                m = re.search(r"(\d)\s*-\s*(\d)", ex_sc_el.get_text(" ", strip=True))
                if m:
                    avg_goals = int(m.group(1)) + int(m.group(2))
        avg_goals = avg_goals or 2.5
        import math as _math
        over_2_5 = 1.0 / (1.0 + _math.exp(-(avg_goals - 2.5) * 1.6))
        over_2_5 = max(0.15, min(0.92, over_2_5))

        # BTTS — derive from per-team Poisson with λ = avg/2 modulated by
        # win-prob skew.  Symmetric → both teams ≥1 goal.
        skew = 0.5 + (home_prob - away_prob) * 0.4  # 0.3..0.7
        lam_h = max(0.3, avg_goals * skew)
        lam_a = max(0.3, avg_goals * (1 - skew))
        btts = (1 - _math.exp(-lam_h)) * (1 - _math.exp(-lam_a))
        btts = max(0.25, min(0.92, btts))

        # Top correct scores — Forebet exposes one .ex_sc; we synthesize
        # a small list of nearby scorelines from the Poisson.
        top_cs: List[Dict] = []
        for sh in range(4):
            for sa in range(4):
                p = (
                    _math.exp(-lam_h) * (lam_h ** sh) / _math.factorial(sh)
                ) * (
                    _math.exp(-lam_a) * (lam_a ** sa) / _math.factorial(sa)
                )
                top_cs.append({"score": f"{sh}-{sa}", "prob": round(p, 3)})
        top_cs.sort(key=lambda x: x["prob"], reverse=True)

        return {
            "home_prob": round(home_prob, 3),
            "draw_prob": round(draw_prob, 3),
            "away_prob": round(away_prob, 3),
            "over_2_5": round(over_2_5, 3),
            "under_2_5": round(1 - over_2_5, 3),
            "btts_yes": round(btts, 3),
            "top_correct_scores": top_cs[:5],
            "_home_team": home_el.get_text(strip=True),
            "_away_team": away_el.get_text(strip=True),
            "source": "forebet",
        }
    except Exception as e:
        logger.debug(f"Forebet card parse failed: {e}")
        return None


def _scrape_forebet_index(date_str: str) -> Dict[str, Dict]:
    """
    Scrape forebet's daily index for `date_str` (YYYY-MM-DD) once and
    return a {match_key: prediction} map keyed by 'home_team__away_team' (lowercase).
    Cached for 1h.
    """
    cache_key = f"forebet_index_{date_str}"
    now = time.time()
    cached = _CACHE.get(cache_key)
    if cached and cached["expires_at"] > now:
        return cached["data"]

    # Opportunistic janitor — keeps the cache bounded over long uptime.
    if len(_CACHE) > _CACHE_MAX_ENTRIES // 2:
        _evict_expired_cache(now)

    # Iter 56 — URL pattern updated.  The old `/en/football-predictions-for-{date}`
    # returns 404; the live patterns are:
    #   /en/football-predictions/{YYYY-MM-DD}    — date-specific
    #   /en/football-tips-and-predictions-for-today
    #   /en/football-tips-and-predictions-for-tomorrow
    # Prefer the date-specific URL for predictability.
    url = f"https://www.forebet.com/en/football-predictions/{date_str}"
    # Iter 56 — route forebet through the Webshare CA residential proxy
    # to bypass the 403 anti-bot wall on datacenter IPs.  Proxy is shared
    # with Betway automation (BETWAY_PROXY_* env vars).  Retries with a
    # second attempt + slightly different UA on first 403/503.
    proxies = _build_proxies()
    via = "proxy" if proxies else "direct"

    def _do_fetch(headers: Dict, attempt: int) -> Optional[requests.Response]:
        try:
            return requests.get(
                url,
                headers=headers,
                proxies=proxies,
                timeout=25 if proxies else 12,
                allow_redirects=True,
            )
        except requests.exceptions.ProxyError as pe:
            logger.warning(f"Forebet proxy error (attempt {attempt}): {pe}")
            return None
        except Exception as e:
            logger.warning(f"Forebet fetch error (attempt {attempt}): {e}")
            return None

    try:
        r = _do_fetch(_HEADERS, attempt=1)
        if r is None or r.status_code in (403, 503, 429):
            # Retry with slightly different headers (rotate UA).
            alt_headers = dict(_HEADERS)
            alt_headers["User-Agent"] = (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36"
            )
            time.sleep(0.6)
            r = _do_fetch(alt_headers, attempt=2)

        if r is None or r.status_code != 200:
            status = r.status_code if r is not None else "no-response"
            logger.warning(f"Forebet HTTP {status} via {via} for {date_str}")
            _CACHE[cache_key] = {"data": {}, "expires_at": now + 600}
            return {}

        soup = BeautifulSoup(r.text, "html.parser")
        # Each match row sits in <div|tr class="rcnt tr_0|tr_1">.  The new
        # parser reads team names directly from .homeTeam/.awayTeam inside
        # each card so we no longer need fragile text-regex matching.
        # In BeautifulSoup the `class` attribute is a list of strings.
        cards = soup.find_all(
            class_=lambda c: c is not None and "rcnt" in (c if isinstance(c, list) else [c])
        )
        index: Dict[str, Dict] = {}
        for card in cards:
            pred = _parse_forebet_card(card)
            if not pred:
                continue
            home = (pred.pop("_home_team", None) or "").strip().lower()
            away = (pred.pop("_away_team", None) or "").strip().lower()
            if not home or not away:
                continue
            key = f"{home}__{away}"
            index[key] = pred

        logger.info(f"Forebet scrape {date_str}: parsed {len(index)} matches")
        _CACHE[cache_key] = {"data": index, "expires_at": now + _CACHE_TTL_SEC}
        return index
    except Exception as e:
        logger.warning(f"Forebet scrape failed for {date_str}: {e}")
        _CACHE[cache_key] = {"data": {}, "expires_at": now + 600}
        return {}


def _normalize_team(name: str) -> str:
    """Lowercase + strip accents + collapse whitespace for lookup keys.

    Forebet emits team names with diacritics (e.g. 'Atlético Madrid'); our
    DB often stores ASCII (e.g. 'Atletico Madrid').  Normalise both sides
    before matching so accent drift doesn't cause silent lookup misses.
    """
    import unicodedata
    if not name:
        return ""
    n = unicodedata.normalize("NFKD", name)
    n = "".join(c for c in n if not unicodedata.combining(c))
    return " ".join(n.lower().split()).strip()


def get_forebet_prediction(
    home_name: str,
    away_name: str,
    match_date: str,
    home_form: Optional[Dict] = None,
    away_form: Optional[Dict] = None,
) -> Dict:
    """
    Return a Forebet-style prediction dict for the given match.
    Falls back to synthetic when scraping fails or match isn't on the page.

    `match_date` should be 'YYYY-MM-DD'.
    """
    try:
        date_str = match_date[:10] if match_date else ""
        if date_str:
            index = _scrape_forebet_index(date_str)
            hl = _normalize_team(home_name)
            al = _normalize_team(away_name)
            # Build a normalized lookup of (norm_home, norm_away) → pred
            for k, v in index.items():
                try:
                    fh, fa = k.split("__", 1)
                except ValueError:
                    continue
                fh_n = _normalize_team(fh)
                fa_n = _normalize_team(fa)
                if fh_n == hl and fa_n == al:
                    return v
                # Loose match — substring containment in either direction
                if (hl in fh_n or fh_n in hl) and (al in fa_n or fa_n in al):
                    return v
    except Exception as e:
        logger.debug(f"get_forebet_prediction lookup failed: {e}")

    return _synthetic_prediction(home_form or {}, away_form or {})
