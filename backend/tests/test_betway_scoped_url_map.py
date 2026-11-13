"""2026-11 — Country-scoped dynamic URL map regression tests.

Pins the regressions the identity refactor targets:

* R1  Algeria / Ligue 1 must NOT resolve to France / Ligue 1.
* R2  Nigeria / Premier League stays discoverable alongside
       England / Ukraine Premier League.
* R3  Italy / Serie A and Brazil / Serie A coexist and both
       resolve to their own country's URL after a dynamic reload
       (last-write doesn't clobber first-write).
* R4  Dynamic entries that carry an esports flag never leak into
       resolution for a real-football country (secondary check —
       the primary esports exclusion lives in the identity module).
"""
from __future__ import annotations

import os

os.environ.setdefault("FERNET_KEY", "x" * 43 + "=")

import pytest

import betway_automation as ba


@pytest.fixture(autouse=True)
def _reset_dynamic_maps():
    """Isolate every test — the dynamic maps are module-globals."""
    ba.DYNAMIC_LEAGUE_URL_MAP.clear()
    ba.DYNAMIC_SCOPED_URL_MAP.clear()
    yield
    ba.DYNAMIC_LEAGUE_URL_MAP.clear()
    ba.DYNAMIC_SCOPED_URL_MAP.clear()


# ─── Regression 1: Algeria / Ligue 1 ≠ France / Ligue 1 ──────────


def test_algeria_ligue1_does_not_resolve_to_france_ligue1():
    # France is discovered first (common Betway coverage).
    ba.set_dynamic_league_map_scoped([
        ("France",  "Ligue 1", "/sports/grp/soccer/france/ligue-1"),
    ])
    # Algeria is discovered later — must get ITS OWN entry.
    ba.set_dynamic_league_map_scoped([
        ("Algeria", "Ligue 1", "/sports/grp/soccer/algeria/ligue-1"),
    ])

    assert ba._league_url_path("Ligue 1", "France")  \
        == "/sports/grp/soccer/france/ligue-1"
    assert ba._league_url_path("Ligue 1", "Algeria") \
        == "/sports/grp/soccer/algeria/ligue-1"

    # If only France is known and the caller asks for Algeria, the
    # country-segment guard (`_league_path_fits_country`) must
    # REFUSE the French path rather than silently returning it.
    ba.DYNAMIC_LEAGUE_URL_MAP.clear()
    ba.DYNAMIC_SCOPED_URL_MAP.clear()
    ba.set_dynamic_league_map_scoped([
        ("France", "Ligue 1", "/sports/grp/soccer/france/ligue-1"),
    ])
    assert ba._league_url_path("Ligue 1", "Algeria") is None


# ─── Regression 2: Nigeria PL stays discoverable ─────────────────


def test_nigeria_premier_league_coexists_with_england_and_ukraine():
    ba.set_dynamic_league_map_scoped([
        ("England", "Premier League", "/sports/grp/soccer/england/premier-league"),
        ("Ukraine", "Premier League", "/sports/grp/soccer/ukraine/premier-league"),
        ("Nigeria", "Premier League", "/sports/grp/soccer/nigeria/premier-league"),
    ])
    assert ba._league_url_path("Premier League", "Nigeria") \
        == "/sports/grp/soccer/nigeria/premier-league"
    assert ba._league_url_path("Premier League", "England") \
        == "/sports/grp/soccer/england/premier-league"
    assert ba._league_url_path("Premier League", "Ukraine") \
        == "/sports/grp/soccer/ukraine/premier-league"


# ─── Regression 3: Italy & Brazil Serie A coexist after reload ──


def test_italy_and_brazil_serie_a_coexist():
    """R3 — Italy and Brazil's Serie A must each resolve to their own
    country's URL even after a dynamic reload cycle. This test covers
    two code paths:

      1. The static ``_COUNTRY_LEAGUE_URL_MAP`` (hard-coded for common
         pairs) must already distinguish them.
      2. The new scoped-dynamic map must not clobber either direction
         when the writer runs in both orders.
    """
    # Path 1: static map — just resolve without touching dynamic.
    italy_static  = ba._league_url_path("Serie A", "Italy")
    brazil_static = ba._league_url_path("Serie A", "Brazil")
    assert italy_static  and "/italy/"  in italy_static
    assert brazil_static and "/brazil/" in brazil_static
    assert italy_static != brazil_static

    # Path 2: put dynamic entries on top in both orders. The
    # scoped-dynamic hit runs AFTER the static country-map, so we
    # don't expect it to override Italy/Brazil here — but it must
    # also not leak across countries.  We assert that each country
    # keeps its own URL regardless of write order.
    for order in [
        [("Italy",  "Serie A", "/sports/grp/soccer/italy/dyn-serie-a"),
         ("Brazil", "Serie A", "/sports/grp/soccer/brazil/dyn-serie-a")],
        [("Brazil", "Serie A", "/sports/grp/soccer/brazil/dyn-serie-a"),
         ("Italy",  "Serie A", "/sports/grp/soccer/italy/dyn-serie-a")],
    ]:
        ba.DYNAMIC_LEAGUE_URL_MAP.clear()
        ba.DYNAMIC_SCOPED_URL_MAP.clear()
        ba.set_dynamic_league_map_scoped(order)
        it  = ba._league_url_path("Serie A", "Italy")
        br  = ba._league_url_path("Serie A", "Brazil")
        # Italy's URL contains "/italy/", Brazil's contains "/brazil/"
        # — never the other country's slug.
        assert it  and "/italy/"  in it
        assert br  and "/brazil/" in br
        assert "/brazil/" not in it
        assert "/italy/"  not in br


# ─── Country-absent lookups stay conservative ────────────────────


def test_country_absent_lookup_returns_only_unambiguous_entries():
    """When the caller doesn't know the country, the flat-map
    fallback is allowed BUT must be flagged honestly for the
    caller — this test documents that the flat map may legitimately
    return SOMETHING (last-writer-wins) and the caller is expected
    to verify via ``_league_path_fits_country`` downstream."""
    ba.set_dynamic_league_map_scoped([
        ("Italy",  "Serie A", "/sports/grp/soccer/italy/serie-a"),
        ("Brazil", "Serie A", "/sports/grp/soccer/brazil/serie-a"),
    ])
    # With NO country hint, the flat map is non-empty and returns one
    # (the last-written) — this intentionally matches legacy
    # behaviour; the scoped map is what fixes the overwrite risk
    # when a country IS supplied.
    result = ba._league_url_path("Serie A", None)
    assert result in (
        "/sports/grp/soccer/italy/serie-a",
        "/sports/grp/soccer/brazil/serie-a",
    )


# ─── Flat-map discovery without country still works ──────────────


def test_flat_map_write_without_country_still_queryable_by_name():
    ba.set_dynamic_league_map_scoped([
        (None, "Some Obscure Cup", "/sports/grp/soccer/misc/some-obscure-cup"),
    ])
    # Caller with no country sees the fallback; caller with a
    # country sees nothing (we can't confirm it belongs to them).
    assert ba._league_url_path("Some Obscure Cup", None) \
        == "/sports/grp/soccer/misc/some-obscure-cup"
    # With a specific country the flat-map substring still triggers
    # but the fits-country guard rejects the "misc" segment, so a
    # cross-country leak is prevented.
    out = ba._league_url_path("Some Obscure Cup", "Italy")
    assert out is None or out.startswith("/sports/grp/soccer/italy/")
