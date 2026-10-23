"""Unit tests for _normalize_team / _team_in_text edge cases.

Covers the two bugs fixed on 2026-10-23:
  1. "Athletic Club" (every word is a club suffix) → _normalize_team
     returned "" and _team_in_text(...) always returned False.  Fixed
     by raw-body full-phrase word-boundary fallback.
  2. "Operario-PR" vs page listing plain "Operario": Brazilian state
     codes attached with a hyphen are now stripped by _normalize_team.

The tests use the raw body + the normalised body as the parlay path
produces them (``_normalize_team(body_lc)`` and ``_strip_accents_lc
(body_lc)``), so a passing test here means the end-to-end match
decision in the Playwright flow will also pass/fail accordingly.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from betway_automation import (  # noqa: E402
    _normalize_team,
    _strip_accents_lc,
    _team_in_text,
)


def _bodies(raw: str):
    """Return the (normalised, raw-lower) pair the parlay flow builds."""
    body_raw_lc = _strip_accents_lc(raw)
    body_norm = _normalize_team(body_raw_lc)
    return body_norm, body_raw_lc


def _ok(msg: str) -> int:
    print(f"  [OK] {msg}")
    return 0


def _fail(msg: str) -> int:
    print(f"  [FAIL] {msg}")
    return 1


def test_normalize() -> int:
    errs = 0
    print("\n[A] _normalize_team sanity")
    cases = [
        ("Athletic Club", ""),              # all generic words
        ("Operario-PR", "operario"),        # BR state suffix stripped
        ("Atletico-MG", "atletico"),        # same
        ("Atletico Madrid", "atletico madrid"),
        ("Al Nassr", "al nassr"),           # NOT a BR state code
        ("Cruzeiro", "cruzeiro"),
        ("Beşiktaş", "besiktas"),           # diacritic strip
    ]
    for inp, expected in cases:
        got = _normalize_team(inp)
        if got == expected:
            errs += _ok(f"_normalize_team({inp!r}) == {got!r}")
        else:
            errs += _fail(f"_normalize_team({inp!r}) returned {got!r}, expected {expected!r}")
    return errs


def test_athletic_club_match() -> int:
    """'Operario-PR' + 'Athletic Club' must match a page showing
    'Operario' and 'Athletic Club MG'."""
    errs = 0
    print("\n[B] 'Athletic Club' + 'Operario-PR' vs 'Operario / Athletic Club MG'")
    body_norm, body_raw_lc = _bodies(
        "Operario x Athletic Club MG — Live Match Centre"
    )
    for team in ("Operario-PR", "Athletic Club"):
        if _team_in_text(team, body_norm, body_raw_lc):
            errs += _ok(f"_team_in_text({team!r}, ...) == True")
        else:
            errs += _fail(f"_team_in_text({team!r}, ...) returned False")
    return errs


def test_athletic_club_must_not_match_atletico_mg() -> int:
    """'Athletic Club' must NOT match a page showing 'Atletico MG'."""
    errs = 0
    print("\n[C] 'Athletic Club' must NOT match 'Atletico MG'")
    body_norm, body_raw_lc = _bodies(
        "Atletico MG vs Fluminense — Live Match Centre"
    )
    if _team_in_text("Athletic Club", body_norm, body_raw_lc):
        errs += _fail("_team_in_text('Athletic Club', ...) wrongly returned True")
    else:
        errs += _ok("_team_in_text('Athletic Club', ...) == False")
    return errs


def test_atletico_madrid_must_not_match_atletico_mg() -> int:
    """Prevent single-token collision: 'Atletico Madrid' must not
    match a page showing only 'Atletico MG'."""
    errs = 0
    print("\n[D] 'Atletico Madrid' must NOT match 'Atletico MG'")
    body_norm, body_raw_lc = _bodies(
        "Atletico MG vs Fluminense — Live Match Centre"
    )
    if _team_in_text("Atletico Madrid", body_norm, body_raw_lc):
        errs += _fail("_team_in_text('Atletico Madrid', ...) wrongly returned True")
    else:
        errs += _ok("_team_in_text('Atletico Madrid', ...) == False")
    return errs


def test_positive_regression_cases() -> int:
    """Ensure canonical cases still match (we didn't break the fast path)."""
    errs = 0
    print("\n[E] Positive regression cases")
    pairs = [
        ("Cruzeiro", "Cruzeiro vs Remo — Live Match Centre"),
        ("Beşiktaş", "Besiktas vs Fenerbahce — Live"),
        ("Real Madrid", "Real Madrid vs FC Barcelona — Live"),
        ("Operario-PR", "Operario vs Vila Nova — Live"),
    ]
    for team, raw in pairs:
        body_norm, body_raw_lc = _bodies(raw)
        if _team_in_text(team, body_norm, body_raw_lc):
            errs += _ok(f"_team_in_text({team!r}, body about {raw[:40]!r}) == True")
        else:
            errs += _fail(f"_team_in_text({team!r}, {raw!r}) returned False")
    return errs


def main() -> int:
    total = 0
    total += test_normalize()
    total += test_athletic_club_match()
    total += test_athletic_club_must_not_match_atletico_mg()
    total += test_atletico_madrid_must_not_match_atletico_mg()
    total += test_positive_regression_cases()
    print("\n──────────────────────────────────────────────────")
    print(f"team-match tests complete — total failures = {total}")
    print("──────────────────────────────────────────────────")
    return 0 if total == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
