"""League URL maps: no silently-overwritten duplicate keys, and the
country-scoped 'pro league' entries resolve per country.

Python dict literals keep only the LAST of a repeated key, so a duplicate
makes the earlier entry dead code.  We parse the source (not the runtime
dict) to catch that.  'pro league' legitimately appears under both
saudiarabia and belgium — those are separate nested dicts, not duplicates.
"""
import ast
import collections
import pathlib

import betway_automation as bw

SRC = pathlib.Path(bw.__file__).read_text()
MAP_NAMES = {"_LEAGUE_URL_MAP", "_COUNTRY_LEAGUE_URL_MAP"}


def _dup_report(d: ast.Dict, label: str, out: list):
    keys = [k.value for k in d.keys if isinstance(k, ast.Constant)]
    for k, n in collections.Counter(keys).items():
        if n > 1:
            out.append(f"{label}: {k!r} x{n}")
    for k, v in zip(d.keys, d.values):
        if isinstance(v, ast.Dict) and isinstance(k, ast.Constant):
            _dup_report(v, f"{label}[{k.value}]", out)


def test_no_duplicate_keys_in_league_maps():
    dups: list = []
    found = set()
    for node in ast.walk(ast.parse(SRC)):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            tg = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(tg, ast.Name) and tg.id in MAP_NAMES and isinstance(node.value, ast.Dict):
                found.add(tg.id)
                _dup_report(node.value, tg.id, dups)
    assert found == MAP_NAMES
    assert not dups, dups


def test_pro_league_resolves_per_country():
    assert bw._league_url_path("Pro League", country="Saudi Arabia").endswith("saudi-arabia/pro-league")
    assert bw._league_url_path("Pro League", country="Belgium").endswith("belgium/pro-league")


def test_fixed_league_urls():
    m = bw._LEAGUE_URL_MAP
    assert m["2 bundesliga"].endswith("germany/2--bundesliga")
    assert m["j league"].endswith("japan/j1-league")
    assert m["saudi pro league"].endswith("saudi-arabia/pro-league")


def test_country_keys_are_normalised():
    """Country keys must equal _normalize_team(country) or lookups by
    country silently miss (e.g. 'saudiarabia' never matched 'saudi arabia')."""
    bad = [k for k in bw._COUNTRY_LEAGUE_URL_MAP if bw._normalize_team(k) != k]
    assert not bad, bad
    assert bw._normalize_team("Saudi Arabia") in bw._COUNTRY_LEAGUE_URL_MAP


def test_belgium_url_is_current():
    # belgium/jupiler-pro-league 404s on Betway CA; pro-league is the live page.
    assert "jupiler-pro-league" not in SRC.replace("jupiler pro league", "")
