"""Double Chance pick classification shared by the leg tracker and the accuracy grader."""
from __future__ import annotations

import re
from typing import Optional

_SPLIT_RE = re.compile(r"[\s/\\\-&+,()|]+")
_FILLER = {"win", "or", "and", "dc", "double", "chance"}


def classify_double_chance(pick: str, home_team: Optional[str] = None,
                           away_team: Optional[str] = None) -> Optional[str]:
    """Return '1X', 'X2' or '12' for a Double Chance pick, or None if unreadable."""
    text = re.sub(r"\bwin\b", " ", (pick or "").lower())
    tokens = [t for t in _SPLIT_RE.split(text) if t and t not in _FILLER]
    toks = set(tokens)
    if "no" in toks and "draw" in toks:
        return "12"
    for t in tokens:
        if t in ("1x", "x1"):
            return "1X"
        if t in ("x2", "2x"):
            return "X2"
        if t in ("12", "21"):
            return "12"
    home = "home" in toks or "1" in toks
    away = "away" in toks or "2" in toks
    draw = "draw" in toks or "x" in toks
    if not (home or away):
        hn = (home_team or "").strip().lower()
        an = (away_team or "").strip().lower()
        home = bool(hn) and hn in text
        away = bool(an) and an in text
    if home and draw and not away:
        return "1X"
    if away and draw and not home:
        return "X2"
    if home and away and not draw:
        return "12"
    return None


def grade_double_chance(code: str, home_goals: int, away_goals: int) -> bool:
    if code == "1X":
        return home_goals >= away_goals
    if code == "X2":
        return away_goals >= home_goals
    return home_goals != away_goals
