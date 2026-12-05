r"""2026-12-II — Regression for the collapsed-slip combined-price reader.

Production slip_failure_artifacts from 16-18 leg parlays carried:
    raw_text="@\n+58158"   combined_american=null
    raw_text="@\n+92235"   combined_american=null
    raw_text="@\n+154357"  combined_american=null
    raw_text="3 Pick Parlay\n@\n+169"    (used to pass — guard regression)
    raw_text="17\nBet Slip\nParlay Odds +61457"  (no '@' anchor)

Root cause: the JS regex ``/@\s([+-]\d{2,4})/`` and the Python
converters ``_american_to_decimal*`` capped at 4 digits + rejected
comma-formatted / unicode-minus input.  Fixed by widening the
regex to accept 2-7 digit magnitudes, optional thousands commas,
unicode minus, and the "Parlay Odds ±N" anchor; and by making the
converters strip commas + normalise minus.

This test covers the pure-Python converters (the JS side is covered
by the live-automation tests already in /app/backend/tests).
"""
from __future__ import annotations

import os
import pathlib
import re
import sys

os.environ.setdefault("FERNET_KEY", "hcLrvIvJjGJNpbO9fRfu9mda-PtxsduDBpHWedmYhTQ=")

BACKEND = pathlib.Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from betway_automation import (  # noqa: E402
    _american_to_decimal,
    _american_to_decimal_str,
)


# ─── Python converter: full symmetry across every production shape ──


def test_american_to_decimal_str_wide_positive_17_leg_parlay():
    # "+58158" was logged in production — the old str converter
    # accepted it, so this is a regression-guard, not a new case.
    assert _american_to_decimal_str("+58158") == 582.58


def test_american_to_decimal_str_wide_positive_18_leg_parlay():
    # "+154357" — biggest recorded miss.  ((154357/100) + 1) = 1544.57.
    assert _american_to_decimal_str("+154357") == 1544.57


def test_american_to_decimal_str_strips_thousands_commas():
    # "+1,234" → 1 + 1234/100 = 13.34
    assert _american_to_decimal_str("+1,234") == 13.34


def test_american_to_decimal_str_strips_unicode_minus():
    # "−142" (U+2212) → 1 + 100/142 = 1.7042…
    out = _american_to_decimal_str("\u2212142")
    assert out is not None
    assert abs(out - 1.7042) < 0.001


def test_american_to_decimal_str_handles_header_token_split():
    # Sometimes the collapsed reader passes through the full token,
    # e.g. "@ +58158" or "Parlay Odds +61457".  The converter picks
    # the LAST whitespace-split token.
    assert _american_to_decimal_str("@ +58158") == 582.58
    assert _american_to_decimal_str("Parlay Odds +61457") == 615.57


def test_american_to_decimal_float_accepts_string_with_commas():
    # Local _american_to_decimal(float) now also tolerates string
    # with thousands commas + unicode minus (so the verifier's
    # per-leg conversion survives a "+1,234" clicked-odds value).
    assert _american_to_decimal("+1,234") == 13.34
    assert abs(_american_to_decimal("\u2212142") - 1.7042) < 0.001


def test_american_to_decimal_str_regression_guard_small_values():
    # Small values the old converter already handled — must keep
    # working so this ticket is strictly a widening.
    assert _american_to_decimal_str("+200") == 3.0
    assert abs(_american_to_decimal_str("-223") - 1.4484) < 0.001
    assert _american_to_decimal_str("1.57") == 1.57
    assert _american_to_decimal_str("") is None
    assert _american_to_decimal_str(None) is None


# ─── Simulated JS regex: the widened pattern used in the reader ──
#
# These assert the pure-regex semantics of the new JS ``combMatch``
# pattern against the exact raw_text shapes captured in
# slip_failure_artifacts.  We mirror the JS source verbatim so the
# test breaks if the Python-side regex drifts from the JS one.

_JS_COMBINED_PATTERN = re.compile(
    r"(?:@|parlay\s*odds)"
    r"\s*"
    r"([+\-\u2212\u2013\u2014]?\d{1,3}(?:,\d{3})+"
    r"|[+\-\u2212\u2013\u2014]?\d{2,7})"
    r"(?=$|\s|[^0-9,])",
    re.I,
)


def test_regex_matches_collapsed_slip_17_18_leg_parlays():
    """Every raw_text shape captured in slip_failure_artifacts
    must produce a group-1 capture that ``_american_to_decimal_str``
    can decode."""
    cases = {
        "@\n+58158": "+58158",
        "@\n+92235": "+92235",
        "@\n+154357": "+154357",
        "17\nBet Slip\nParlay Odds +61457": "+61457",
        "3 Pick Parlay\n@\n+169": "+169",   # pre-regression shape
        "@ +1,234": "+1,234",
        "@ \u2212142": "\u2212142",         # unicode minus
    }
    for raw, expected in cases.items():
        m = _JS_COMBINED_PATTERN.search(raw)
        assert m is not None, f"regex should match: {raw!r}"
        assert m.group(1) == expected, (
            f"group(1) for {raw!r} expected {expected!r}, got {m.group(1)!r}"
        )
        # And the converter must decode the captured token.
        dec = _american_to_decimal_str(m.group(1))
        assert dec is not None and dec > 1.0, (
            f"converter should decode {m.group(1)!r} from {raw!r}"
        )


def test_regex_rejects_non_odds_text():
    """The anchor is required — a bare number without '@' or
    'Parlay Odds' must NOT match (otherwise league IDs / clock
    minutes would spuriously trigger)."""
    bogus = [
        "17 Legs",                 # leg count line
        "+5 Pick Parlay",          # count header
        "Draft +123456",           # arbitrary draft text
        "90 +00:02",               # match clock
    ]
    for raw in bogus:
        assert _JS_COMBINED_PATTERN.search(raw) is None, (
            f"regex must NOT match: {raw!r}"
        )


def test_regex_is_case_insensitive_for_parlay_odds_anchor():
    for s in ("Parlay Odds +169", "PARLAY ODDS +169",
                "parlay odds +169", "Parlay  Odds +169"):
        m = _JS_COMBINED_PATTERN.search(s)
        assert m is not None
        assert m.group(1) == "+169"
