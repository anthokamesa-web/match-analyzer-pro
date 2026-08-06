"""
Iter 203h — Shared team-name matcher.

Centralises the fuzzy/transliteration-tolerant name-matching logic that was
previously duplicated across:

  • ``betsapi_live_stats._name_match``
  • ``settled_fixture_finder._name_match``
  • ``routes/betway_coach_routes._name_match``

A single source of truth ensures all three pipelines (live in-play stats,
ended-fixture settlement, slip leg → live-snapshot lookup) agree on what
"same team" means.

Public API
==========

    name_norm(s)            -> str
    strong_tokens(name)     -> set[str]
    edit_distance(a, b, cap=3) -> int
    fuzzy_token_match(ta, tb) -> bool
    name_match(a, b)        -> bool

Matching contract
-----------------

``name_match`` returns True iff at least one of the following holds:

1. Exact normalised equality.
2. One side is a substring of the other (e.g. "Man United" ⊂ "Manchester
   United").
3. The two sides share a distinctive ≥4-char "strong" token AND the
   smaller strong-token set is a subset of the bigger one (e.g. "Wydad
   Casablanca" ↔ "WAC Casablanca" via "casablanca").
4. Fuzzy strong-token overlap — every strong token in the smaller side
   has an edit-distance ≤ 1 (length 5-6) or ≤ 2 (length ≥ 7) neighbour
   in the bigger side (handles "Marrakech" ↔ "Marrakesh", "Munchen" ↔
   "Munich").
5. Fallback: bag-of-words overlap of ≥ 2 raw tokens.

Distinct same-city clubs (Real Madrid vs Atletico Madrid, Manchester
United vs Manchester City) deliberately stay separate.
"""
from __future__ import annotations

# ── Normalisation & tokenisation ────────────────────────────────────────

_CLUB_NOISE: frozenset = frozenset({
    "fc", "afc", "ac", "sc", "cf", "cd", "wac", "oc", "uc", "ud",
    "rc", "rfc", "club", "fk", "fck", "bk", "if", "sk", "ks", "ss", "fa",
    "ii", "u19", "u20", "u21", "u23", "women", "the",
})


def name_norm(s: str) -> str:
    return (s or "").lower().strip().replace(".", "").replace("-", " ")


def strong_tokens(name: str) -> set:
    return {
        t for t in name_norm(name).split()
        if t not in _CLUB_NOISE and len(t) >= 4
    }


# ── Edit-distance + fuzzy matcher ───────────────────────────────────────

def edit_distance(a: str, b: str, cap: int = 3) -> int:
    """Tight Levenshtein with an early-exit cap.  Returns ``cap + 1`` when
    the true distance exceeds ``cap`` — callers only need the binary
    "close enough or not" answer."""
    if a == b:
        return 0
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            cur[j] = min(
                cur[j - 1] + 1,
                prev[j] + 1,
                prev[j - 1] + (ca != cb),
            )
            if cur[j] < row_min:
                row_min = cur[j]
        if row_min > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def _common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def fuzzy_token_match(ta: set, tb: set) -> bool:
    """Tolerant strong-token overlap.

    Every token in the *smaller* set must find a counterpart in the
    bigger set under one of these rules:

      • Length < 5 → exact equality (keeps "Lens" / "Lyon" / "Lecce"
        and "Ajax" / "Ajaccio" distinct).
      • Edit distance ≤ 1 (length 5-6) or ≤ 2 (length ≥ 7).
      • Common-prefix ≥ 6 chars AND the shorter token is ≥ 6 chars
        (so "olympic" ↔ "olympique" via "olympi", "marrakech" ↔
        "marrakesh" already caught by edit-distance).  Pure prefix
        rule avoids over-merging "Madrid" / "Madrigal" because
        their LCP is only 5 chars.
    """
    if not ta or not tb:
        return False
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    for t in small:
        if len(t) < 5:
            if t not in big:
                return False
            continue
        cap = 1 if len(t) <= 6 else 2
        matched = False
        for u in big:
            if abs(len(t) - len(u)) <= cap and edit_distance(t, u, cap) <= cap:
                matched = True
                break
            shorter, longer = (t, u) if len(t) <= len(u) else (u, t)
            # Perfect-prefix rule — "Inter" ↔ "Internazionale",
            # "Manchester" ↔ "Manchester United".  Requires the shorter
            # token (≥5 chars) to be a strict prefix of the longer.
            if len(shorter) >= 5 and longer.startswith(shorter):
                matched = True
                break
            # Near-prefix rule — "olympic" ↔ "olympique" (LCP=6, shorter
            # of 7 chars).  Requires the shorter side to be ≥6 chars,
            # the longest common prefix to cover the full shorter side
            # (or be at most one suffix char short) AND be ≥6 chars.
            # Pure prefix length keeps "Madrid" / "Madrigal" apart
            # (LCP only 5 chars) and "Real" / "Renault" out of scope
            # entirely (shorter < 6).
            if len(shorter) >= 6:
                lcp = _common_prefix_len(shorter, longer)
                if lcp >= 6 and lcp >= len(shorter) - 1:
                    matched = True
                    break
        if not matched:
            return False
    return True


# ── Public matcher ──────────────────────────────────────────────────────

def name_match(a: str, b: str) -> bool:
    a, b = name_norm(a), name_norm(b)
    if not a or not b:
        return False
    if a == b:
        return True
    # Pass 1 — containment (handles abbreviations & FC/AFC prefixes).
    if a in b or b in a:
        return True
    # Pass 2 — strict-subset strong-token rule (keeps same-city derbies
    # like Real / Atletico Madrid apart).
    ta, tb = strong_tokens(a), strong_tokens(b)
    shared = ta & tb
    if shared and (ta <= tb or tb <= ta):
        return True
    # Pass 3 — fuzzy strong-token overlap (Marrakech ↔ Marrakesh).
    if fuzzy_token_match(ta, tb):
        return True
    # Pass 4 — bag-of-words ≥2-token overlap (e.g. "Sporting CP Lisbon"
    # vs "Sporting Clube de Lisboa").
    if len(set(a.split()) & set(b.split())) >= 2:
        return True
    return False
