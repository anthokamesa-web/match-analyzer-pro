"""2026-11-II — Regression for odds-merge between country-scoped
calendar_v2 shells and the legacy league bucket.

Scenario reproduced from the user's ticket:

* Target Payout refresh posts ``/api/betway/availability/odds`` with
  ``{home, away, league, country}``.
* Without ``country`` the legacy ``_CACHE["leagues"]["<league>"]``
  bucket is hit and returns the real 1X2 decimals (e.g. 2.15 / 3.30
  / 3.40 for Nottingham Forest vs Chelsea).
* With ``country`` set to "England", the country-scoped identity
  bucket ``v1::d::england::premier league`` is hit instead.  Its
  cards come from ``calendar_v2`` and carry ``home_odds_decimal =
  None``, ``href = ""``.
* ``get_match_odds`` therefore returned ``{home: None, draw: None,
  away: None, href: ""}`` → Target Payout treated every leg as
  "not matched" and flagged ``fixture_not_on_betway_calendar``.

This test fakes a cache populated with both buckets and asserts:

* ``get_match_odds`` now returns the legacy bucket's odds + href
  (country-scoped identity still wins when its own odds are set).
* ``matched: true`` is on the payload even when one side of the
  overlay was empty.
* ``_resolve_cards_once`` with an explicit country merges BOTH
  buckets and the odds-bearing card wins for the same fixture.
"""
from __future__ import annotations

import os
import pathlib
import sys
import time

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import betway_availability as ba  # noqa: E402
from betway_automation import _normalize_team  # noqa: E402


def _card(
    home: str, away: str, *,
    href: str = "",
    home_odds=None, draw_odds=None, away_odds=None,
    kickoff: str | None = None,
):
    norm = f"{_normalize_team(home)} vs {_normalize_team(away)}"
    return {
        "home": home,
        "away": away,
        "norm": norm,
        "href": href,
        "home_odds_decimal": home_odds,
        "draw_odds_decimal": draw_odds,
        "away_odds_decimal": away_odds,
        "home_odds_american": "",
        "draw_odds_american": "",
        "away_odds_american": "",
        "kickoff": kickoff,
    }


def _prime_cache_both_buckets():
    """Reset and populate ``_CACHE["leagues"]`` with:

    * a country-scoped identity bucket carrying calendar_v2 shells
      (null odds, empty href) — exactly like the user's prod snapshot
    * a legacy name-only bucket with real 1X2 odds + href

    for the SAME fixture (Nottingham Forest vs Chelsea, England PL).
    """
    ba._CACHE["leagues"] = {
        "v1::d::england::premier league": [
            _card("Nottingham Forest", "Chelsea",
                   href="", home_odds=None, draw_odds=None, away_odds=None,
                   kickoff="2026-11-30T15:00:00Z"),
            _card("Arsenal", "Tottenham",
                   href="", home_odds=None, draw_odds=None, away_odds=None,
                   kickoff="2026-11-30T17:30:00Z"),
        ],
        "premier league": [
            _card("Nottingham Forest", "Chelsea",
                   href="/g/en-ca/sports/soccer/.../nottm-forest-chelsea",
                   home_odds=2.15, draw_odds=3.30, away_odds=3.40),
            _card("Arsenal", "Tottenham",
                   href="/g/en-ca/sports/soccer/.../arsenal-spurs",
                   home_odds=1.75, draw_odds=3.80, away_odds=4.50),
        ],
    }
    ba._CACHE["updated_at"] = time.time()
    ba._CACHE["refreshing"] = False
    ba._CACHE["last_error"] = None


# ─── identity_cache_key stubbing ────────────────────────────────────
# ``_lookup_scoped_cards`` uses ``betway_league_identity`` to build
# the scoped key; feed it a trivial stub so the test is self-contained.

_ORIG_IDENTITY: dict = {}


def _install_identity_stub():
    import betway_league_identity as bli
    # Snapshot the real functions so teardown can restore them.
    if not _ORIG_IDENTITY:
        _ORIG_IDENTITY["country_match_key"] = bli.country_match_key
        _ORIG_IDENTITY["league_match_key"] = bli.league_match_key
        _ORIG_IDENTITY["is_international_country"] = bli.is_international_country
        _ORIG_IDENTITY["identity_cache_key"] = bli.identity_cache_key

    def _country_match_key(c):
        return (c or "").strip().lower().replace(" ", "")

    def _league_match_key(name):
        return (name or "").strip().lower()

    def _is_international_country(c):
        return False

    def _identity_cache_key(*, country_key, league_key, international):
        return f"v1::d::{country_key}::{league_key}"

    bli.country_match_key = _country_match_key
    bli.league_match_key = _league_match_key
    bli.is_international_country = _is_international_country
    bli.identity_cache_key = _identity_cache_key


def _restore_identity():
    if not _ORIG_IDENTITY:
        return
    import betway_league_identity as bli
    for k, v in _ORIG_IDENTITY.items():
        setattr(bli, k, v)


_ORIG_CACHE: dict = {}


def setup_function(_):
    # Snapshot the module cache ONCE, restore on every teardown.
    if not _ORIG_CACHE:
        _ORIG_CACHE["leagues"] = dict(ba._CACHE.get("leagues") or {})
        _ORIG_CACHE["updated_at"] = ba._CACHE.get("updated_at") or 0.0
    _install_identity_stub()
    _prime_cache_both_buckets()


def teardown_function(_):
    _restore_identity()
    # Restore the cache snapshot so unrelated tests see the original.
    ba._CACHE["leagues"] = dict(_ORIG_CACHE.get("leagues") or {})
    ba._CACHE["updated_at"] = _ORIG_CACHE.get("updated_at") or 0.0


# ─── Tests ──────────────────────────────────────────────────────────


def test_get_match_odds_with_country_pulls_legacy_odds():
    """With ``country=England`` the country-scoped bucket is hit
    first, but ``get_match_odds`` must now overlay the legacy
    bucket's real 1X2 decimals + href."""
    out = ba.get_match_odds(
        "Nottingham Forest", "Chelsea",
        league_name="Premier League", country="England",
    )
    assert out is not None, "should match even with country"
    assert out["matched"] is True
    assert out["home"] == 2.15
    assert out["draw"] == 3.30
    assert out["away"] == 3.40
    assert out["href"], "href must come through from the legacy card"
    # kickoff must survive from the scoped card when the overlay
    # didn't carry it.
    assert out["kickoff"] == "2026-11-30T15:00:00Z"


def test_get_match_odds_without_country_still_works():
    """Smoke — the pre-existing happy path (no country) is untouched."""
    out = ba.get_match_odds(
        "Nottingham Forest", "Chelsea",
        league_name="Premier League", country=None,
    )
    assert out is not None
    assert out["matched"] is True
    assert out["home"] == 2.15


def test_resolve_cards_once_merges_buckets_when_country_set():
    """``_resolve_cards_once`` must return the union of the
    scoped and legacy buckets, with the odds-bearing card winning
    for duplicates."""
    cards = ba._resolve_cards_once("Premier League", "England")
    assert cards is not None
    # Pick out the Nottingham Forest fixture by normalised home.
    nf_card = next(
        (c for c in cards if "nottingham forest" in c["norm"]), None
    )
    assert nf_card is not None
    # The merged card must carry both the scoped-bucket kickoff
    # AND the legacy-bucket odds + href.
    assert nf_card.get("home_odds_decimal") == 2.15
    assert nf_card.get("draw_odds_decimal") == 3.30
    assert nf_card.get("away_odds_decimal") == 3.40
    assert nf_card.get("href")
    assert nf_card.get("kickoff") == "2026-11-30T15:00:00Z"


def test_matched_true_even_when_odds_still_missing():
    """When the fixture exists only in the scoped bucket with null
    odds AND no legacy overlay has it, ``get_match_odds`` must
    still report ``matched: True`` (with ``home/draw/away = None``)
    so the frontend doesn't flag ``fixture_not_on_betway_calendar``.
    """
    ba._CACHE["leagues"] = {
        "v1::d::england::premier league": [
            _card("Brentford", "Fulham",
                   href="", home_odds=None, draw_odds=None,
                   away_odds=None, kickoff="2026-12-01T20:00:00Z"),
        ],
        # Legacy bucket exists but doesn't contain this fixture.
        "premier league": [
            _card("Arsenal", "Tottenham",
                   href="/x", home_odds=1.75, draw_odds=3.8, away_odds=4.5),
        ],
    }
    ba._CACHE["updated_at"] = time.time()
    out = ba.get_match_odds("Brentford", "Fulham",
                              league_name="Premier League",
                              country="England")
    assert out is not None
    assert out["matched"] is True
    assert out["home"] is None
    assert out["draw"] is None
    assert out["away"] is None
    assert out["kickoff"] == "2026-12-01T20:00:00Z"


def test_wrong_country_still_blocked():
    """Cross-country protection must still hold: looking up the
    English PL fixture under country=Nigeria must return None."""
    out = ba.get_match_odds(
        "Nottingham Forest", "Chelsea",
        league_name="Premier League", country="Nigeria",
    )
    # No v1::d::nigeria::premier league bucket exists; the country
    # gate must prevent falling back to the legacy bucket when the
    # explicit country doesn't resolve.
    assert out is None


def test_merge_cards_prefer_odds_direct():
    """Unit test on the merge helper itself — primary-scoped card
    with null odds + secondary legacy card with odds yields a
    single merged row carrying the odds."""
    primary = [_card("A", "B", home_odds=None, draw_odds=None,
                       away_odds=None, kickoff="K1")]
    overlay = [_card("A", "B", href="/x",
                      home_odds=1.5, draw_odds=3.5, away_odds=6.0)]
    out = ba._merge_cards_prefer_odds(primary, overlay)
    assert len(out) == 1
    assert out[0]["home_odds_decimal"] == 1.5
    assert out[0]["href"] == "/x"
    # Kickoff from primary must be preserved.
    assert out[0]["kickoff"] == "K1"
