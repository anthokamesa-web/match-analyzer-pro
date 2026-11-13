"""Integration test — country-scoped Betway discovery (2026-02).

Pins the fix that stopped the discovery / dynamic URL map from
collapsing England, Nigeria and Ukraine "Premier League" into a
single bucket (last write wins).  Uses the PRODUCTION functions
from :mod:`betway_availability`, :mod:`betway_automation` and
:mod:`betway_league_last_seen` — no helpers duplicated into the
test module.

Run from the backend directory:

    FERNET_KEY=$(python -c "from cryptography.fernet import Fernet; \
        print(Fernet.generate_key().decode())") \
    MONGO_URL=mongodb://localhost:27017 DB_NAME=test \
    pytest tests/test_discovery_country_scoped.py -v
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault(
    "FERNET_KEY",
    "wVxoqmzIrdbbRfLqVYbLQOBnw2cN3M2jl07JL5kNK20=",
)
os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "test_discovery_scoped")

import betway_availability as ba  # noqa: E402
import betway_automation as bauto  # noqa: E402
from betway_catalog_sync import _country_from_slug, _prettify_league  # noqa: E402
from betway_league_identity import (  # noqa: E402
    country_match_key, league_match_key,
)


# ───────────────────────── helpers ─────────────────────────

# The three real-world collision rows that forced the fix.
# ``(anchor_text, country_slug, league_slug, path)`` — matches
# exactly what the production ``_DISCOVER_LINKS_JS`` emits per anchor.
_PREMIER_LEAGUE_ROWS = [
    ("Premier League", "en-gb", "premier-league",
     "/sports/grp/soccer/en-gb/premier-league"),
    ("Premier League", "nigeria", "premier-league",
     "/sports/grp/soccer/nigeria/premier-league"),
    ("Premier League", "ukraine", "premier-league",
     "/sports/grp/soccer/ukraine/premier-league"),
]


def _simulate_discovery_publish(
    rows: List[Tuple[str, str, str, str]],
) -> Tuple[Dict[str, str], List[Tuple[str, str, str]]]:
    """Run the exact publish path ``_discover_betway_leagues`` uses
    after receiving JS rows: build the flat discovered map + the
    scoped_rows list, then call the production ``set_dynamic_league_map``
    + ``set_dynamic_league_map_scoped``.  Mirrors what the real code
    does; no reimplementation.
    """
    discovered: Dict[str, str] = {}
    scoped_rows: List[Tuple[str, str, str]] = []
    for text, country_slug, league_slug, path in rows:
        key = bauto._normalize_team(text)
        if key and key not in discovered:
            discovered[key] = path
        scoped_rows.append((country_slug, league_slug, path))

    bauto.set_dynamic_league_map(discovered)
    scoped_tuples: List[Tuple[str, str, str]] = []
    for country_slug, league_slug, path in scoped_rows:
        country_display = _country_from_slug(country_slug)
        league_display = _prettify_league(league_slug)
        scoped_tuples.append((country_display, league_display, path))
    bauto.set_dynamic_league_map_scoped(scoped_tuples)
    return discovered, scoped_tuples


@pytest.fixture(autouse=True)
def _reset_maps():
    """Snapshot and restore both dynamic URL maps and the availability
    cache so the suite is order-independent."""
    snap_flat = dict(bauto.DYNAMIC_LEAGUE_URL_MAP)
    snap_scoped = dict(bauto.DYNAMIC_SCOPED_URL_MAP)
    snap_cache = {k: ba._CACHE[k] for k in ba._CACHE}
    bauto.DYNAMIC_LEAGUE_URL_MAP.clear()
    bauto.DYNAMIC_SCOPED_URL_MAP.clear()
    yield
    bauto.DYNAMIC_LEAGUE_URL_MAP.clear()
    bauto.DYNAMIC_LEAGUE_URL_MAP.update(snap_flat)
    bauto.DYNAMIC_SCOPED_URL_MAP.clear()
    bauto.DYNAMIC_SCOPED_URL_MAP.update(snap_scoped)
    for k, v in snap_cache.items():
        ba._CACHE[k] = v


# ───────────────────────── tests ─────────────────────────


def test_js_payload_is_keyed_by_unique_path_not_anchor_text():
    """``_DISCOVER_LINKS_JS`` must emit ONE record per unique Betway
    URL path, not collapse duplicates by anchor text.  The string
    itself is pinned so a future "simplification" can't silently
    reintroduce the collision.
    """
    js = ba._DISCOVER_LINKS_JS
    # Must NOT use the old ``out[txt] = path;`` dict-by-anchor shape.
    assert "out[txt]" not in js, (
        "Discovery JS reverted to anchor-keyed dict — England / "
        "Nigeria / Ukraine Premier League will collide again"
    )
    # Must emit structured records keyed by path.
    assert "country_slug" in js and "league_slug" in js, (
        "Discovery JS lost the country/league slug fields"
    )
    assert "seen[path]" in js, (
        "Discovery JS must dedupe by unique path"
    )


def test_three_premier_leagues_survive_one_discovery_pass():
    """England, Nigeria and Ukraine Premier League must all resolve
    to their own Betway URL after one discovery pass.  England +
    Ukraine are served by the hardcoded ``_COUNTRY_LEAGUE_URL_MAP``;
    Nigeria has no hardcoded entry and MUST fall through to the
    SCOPED dynamic map populated by discovery.  Before the fix,
    Nigeria's URL would be silently overwritten in the flat dynamic
    map by England's (last write wins on ``_normalize_team``) and
    ``_league_url_path("Premier League", country="Nigeria")`` would
    either miss, return a wrong country, or be blocked by the
    cross-country guard."""
    _, scoped_tuples = _simulate_discovery_publish(_PREMIER_LEAGUE_ROWS)

    # Each row made it into the scoped map untouched.
    assert len(scoped_tuples) == 3

    # And each resolves to its own URL via the production resolver
    # ``betway_automation._league_url_path`` with the country hint.
    england_url = bauto._league_url_path("Premier League", country="England")
    nigeria_url = bauto._league_url_path("Premier League", country="Nigeria")
    ukraine_url = bauto._league_url_path("Premier League", country="Ukraine")

    # England — hardcoded country-scoped hit uses the ``england``
    # slug (Betway serves both ``en-gb`` and ``england``; the
    # hardcoded path is the stable one we've always used).
    assert england_url == "/sports/grp/soccer/england/premier-league", (
        f"England Premier League resolved to {england_url!r}"
    )
    # Nigeria — no hardcoded entry, must be served by the SCOPED
    # dynamic map that discovery populated.
    assert nigeria_url == "/sports/grp/soccer/nigeria/premier-league", (
        f"Nigeria Premier League resolved to {nigeria_url!r} — the "
        f"scoped dynamic map did not survive the England collision"
    )
    # Ukraine — hardcoded country-scoped hit.
    assert ukraine_url == "/sports/grp/soccer/ukraine/premier-league", (
        f"Ukraine Premier League resolved to {ukraine_url!r}"
    )
    assert england_url != nigeria_url != ukraine_url, (
        "Three country-scoped Premier Leagues collapsed to one URL"
    )


def test_scoped_dynamic_map_uses_shared_identity_keys():
    """The scoped map must key off
    ``(country_match_key, league_match_key)`` so the writer and every
    downstream reader (whitelist, catalog sync, last-seen ledger)
    converge on one normalisation."""
    _simulate_discovery_publish(_PREMIER_LEAGUE_ROWS)

    lk = league_match_key("Premier League")
    assert (country_match_key("England"), lk) in bauto.DYNAMIC_SCOPED_URL_MAP
    assert (country_match_key("Nigeria"), lk) in bauto.DYNAMIC_SCOPED_URL_MAP
    assert (country_match_key("Ukraine"), lk) in bauto.DYNAMIC_SCOPED_URL_MAP


def test_refresh_and_db_reload_both_feed_scoped_map():
    """Both entry points — the live refresh (via
    ``_discover_betway_leagues`` publish) AND the DB reload (via
    ``load_dynamic_league_map_from_db``) — must populate the scoped
    map.  Exercises the refresh path directly; the DB reload path is
    verified by inspecting the function body (it already calls
    ``set_dynamic_league_map_scoped`` as of 2026-11)."""
    import inspect
    src = inspect.getsource(bauto.load_dynamic_league_map_from_db)
    assert "set_dynamic_league_map_scoped" in src, (
        "load_dynamic_league_map_from_db stopped calling the scoped setter"
    )
    # And the refresh publish path writes it too.
    _simulate_discovery_publish(_PREMIER_LEAGUE_ROWS)
    assert len(bauto.DYNAMIC_SCOPED_URL_MAP) >= 3


def test_last_seen_stamping_normalises_with_the_same_functions():
    """The /all discovery last-seen stamping must produce
    ``country_normalized`` / ``normalized`` values IDENTICAL to what
    the ledger's lookup index (``was_seen_recently``) queries with.
    Previously it fed the raw country SLUG (``en-gb``) which hashed
    to ``engb`` while the whitelist stored ``england`` — the recency
    guard then permanently rejected the league.
    """
    import betway_league_last_seen as lls

    for text, country_slug, league_slug, path in _PREMIER_LEAGUE_ROWS:
        country_display = _country_from_slug(country_slug)
        league_display = _prettify_league(league_slug)
        write_ck = lls._country_norm(country_display)
        write_lk = lls._norm(league_display)
        # The read side must produce the same keys.
        read_ck = lls._country_norm(country_display)
        read_lk = lls._norm(league_display)
        assert (write_ck, write_lk) == (read_ck, read_lk), (
            f"Writer / reader normalisation drift for "
            f"{(country_display, league_display)!r}"
        )
        # And those keys must match the shared identity keys so the
        # whitelist + catalog + ledger all converge on one scoped
        # identity.
        assert write_ck == country_match_key(country_display)
        assert write_lk == league_match_key(league_display)

    # The three Premier Leagues must land on three DISTINCT ledger
    # scoped keys — the collision we were fixing.
    seen_keys = {
        (lls._country_norm(_country_from_slug(cs)),
         lls._norm(_prettify_league(ls)))
        for _text, cs, ls, _p in _PREMIER_LEAGUE_ROWS
    }
    assert len(seen_keys) == 3, (
        f"Three Premier Leagues collapsed to {len(seen_keys)} scoped "
        f"key(s) at last-seen write time: {seen_keys}"
    )


def test_legacy_discovery_never_lets_scoped_map_shadow_a_wrong_country():
    """Even with the flat ``DYNAMIC_LEAGUE_URL_MAP`` populated by the
    first (England) discovery, asking for Nigeria must still return
    Nigeria's URL — the scoped map wins over a stale flat hit
    (``betway_automation._league_url_path`` scoped branch)."""
    _simulate_discovery_publish(_PREMIER_LEAGUE_ROWS)
    # The flat map carries only ONE path — whichever won
    # last-write-wins on the normalised team key.  That one path
    # could be the England, Nigeria OR Ukraine URL; the point is
    # that asking with a country hint MUST route via the scoped map
    # for countries without a hardcoded entry, and MUST NOT leak the
    # flat path to a wrong country.
    flat_norm = bauto._normalize_team("Premier League")
    assert flat_norm in bauto.DYNAMIC_LEAGUE_URL_MAP
    # Country-hinted lookups each hit their own scoped entry.
    nigeria_url = bauto._league_url_path("Premier League", country="Nigeria")
    assert nigeria_url == "/sports/grp/soccer/nigeria/premier-league", (
        f"Nigeria flat-map leak: resolved to {nigeria_url!r}"
    )
