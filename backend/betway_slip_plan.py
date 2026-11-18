"""Iter 304 — explicit same-game-component planning for the Bet Slip.

The previous placer relied on a whole-slip ``same_game`` boolean set
by ``_same_game_detected`` (any two legs sharing a ``match_id``).  That
masked three real failure modes:

  1. A slip with 3 Game-A legs + 2 Game-B legs + 1 Game-C leg is
     TWO same-game components AND one ordinary component, not a
     single "SGP slip".  The per-group Betway quote applies to
     each SGP component separately; the outer accumulator's quote
     is a function of (SGP₁ × SGP₂ × single).  Multiplying all
     six per-leg prices (correlated) would not be the real price.
  2. "Over 2.5" appears for Arsenal–Chelsea AND Liverpool–City.
     Verifying slip presence by pick text alone ("Over 2.5" present
     somewhere on the rail) is a false match.  Identity must be
     ``(fixture_id, market_label, period, line, outcome_tag)``.
  3. Nested SGP cards hide legs behind a collapsed group header;
     a whole-slip text scrape under-counts selections.

``build_slip_plan`` groups selections by canonical fixture_id into a
list of ``SlipComponent`` objects with ``kind in {"single", "same_game"}``
and preserves each leg's identity tuple.  The placer, slip-state
reader, odds reader and pre-stake verifier all consume the same
plan so the three gaps above are impossible to hit silently.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional, Tuple


# ────────────────────────── identity helpers ──────────────────────

def _normalise_outcome_label(outcome: Optional[str]) -> str:
    """Collapse "Over 2.5", "O 2.5", "Over" → "over"; "Yes" / "yes" →
    "yes".  Case-folded, non-alphanumerics stripped, trailing numeric
    line dropped (the line lives in its own slot).  Only used for
    identity comparison; never shown to users."""
    if not outcome:
        return ""
    s = "".join(ch for ch in outcome.lower() if ch.isalnum())
    # strip trailing numeric line glued to the token, e.g. "over25" → "over"
    while s and s[-1].isdigit():
        s = s[:-1]
    # Common synonyms the UI emits.
    aliases = {
        "o": "over", "u": "under",
        "ht": "halftime", "ft": "fulltime",
        "home": "home", "away": "away", "draw": "draw",
        "y": "yes", "n": "no", "btts": "btts",
        "goalnogoal": "btts", "gg": "yes", "ng": "no",
    }
    return aliases.get(s, s)


def _canonical_market_label(market: Optional[str]) -> str:
    """Case-fold + strip; preserves words so "Over/Under 2.5" and
    "Match Winner" stay distinguishable."""
    if not market:
        return ""
    return "".join(
        ch for ch in market.lower()
        if ch.isalnum() or ch == " "
    ).strip()


def _normalise_slip_market_and_pick(
    market: Optional[str],
    pick: Optional[str],
) -> Tuple[str, str, Optional[float]]:
    """Iter 310 — map Betway's slip-side display labels back to the
    canonical plan shape so identity matching stays stable.

    On the live quickbet slip Betway renders the Over/Under totals
    market as:

        market = "Total Goals"
        pick   = "Over1.5"   (or "Under2.5", etc.  No space.)

    The plan stores the SAME selection as::

        market_label = "Over/Under"
        line         = 1.5
        outcome_tag  = "Over"   (normalised to "over")

    Without a normaliser the slip-vs-plan key tuple compares
    ``("total goals", None, "over")`` against ``("overunder",
    1.5, "over")`` and the verifier reports every leg as missing
    + unexpected (see [parlay-verify] FAIL on 2026-02-??).

    Returns ``(market_norm, pick_norm, line_hint)`` where
    ``market_norm`` is the plan-style label, ``pick_norm`` strips
    the trailing numeric line, and ``line_hint`` is the parsed
    line (``float`` when the pick carried one, ``None`` otherwise).
    Every output is safe to drop into
    :func:`_canonical_market_label` /
    :func:`_normalise_outcome_label` without re-tripping.
    """
    m_raw = (market or "").strip()
    p_raw = (pick or "").strip()
    m_lc = m_raw.lower()
    p_lc = p_raw.lower()

    import re as _re_310
    # Iter 312 — collapse market labels that embed the totals line
    # ("Over/Under 1.5", "Over/Under 2.5", "Total Goals 1.5") so
    # the planner and the slip reader produce the same canonical
    # tuple.  ``m_core`` is the market without any trailing line,
    # ``m_line_hint`` is the line parsed out of the label.
    m_core_match = _re_310.match(
        r"^\s*(over\s*/\s*under|over/under|total\s*goals|totals|total)"
        r"(?:\s+(-?\d+(?:\.\d+)?))?\s*$",
        m_raw,
        _re_310.IGNORECASE,
    )
    m_core = m_raw
    m_line_hint = None
    if m_core_match:
        m_core = "Over/Under"
        if m_core_match.group(2):
            try:
                m_line_hint = round(float(m_core_match.group(2)), 2)
            except (TypeError, ValueError):
                m_line_hint = None

    totals_market = m_lc in {"total goals", "totals", "total"} or (
        m_core_match is not None
    )
    # "Total Goals" + "Over1.5" / "Under2.5" / "Over 1.5" / "O 2.5".
    pick_ou = _re_310.match(
        r"^\s*(over|under|o|u)\s*(-?\d+(?:\.\d+)?)\s*$",
        p_lc,
    )
    if totals_market and pick_ou:
        side = {"o": "over", "u": "under"}.get(pick_ou.group(1), pick_ou.group(1))
        line = None
        try:
            line = round(float(pick_ou.group(2)), 2)
        except (TypeError, ValueError):
            line = None
        if line is None:
            line = m_line_hint
        return (m_core, "Over" if side == "over" else "Under", line)

    # Totals market with a pure "Over" / "Under" pick (no digit):
    # use the line parsed from the market label.
    pick_bare = _re_310.match(r"^\s*(over|under|o|u)\s*$", p_lc)
    if totals_market and pick_bare:
        side = {"o": "over", "u": "under"}.get(
            pick_bare.group(1), pick_bare.group(1),
        )
        return (m_core, "Over" if side == "over" else "Under", m_line_hint)

    # Pass-through: if the slip already matches the plan shape just
    # strip the trailing numeric line (if any) and return it.
    pick_num = _re_310.match(
        r"^\s*(.+?)\s*(-?\d+(?:\.\d+)?)\s*$", p_lc
    )
    if pick_num and pick_num.group(1).strip() in {"over", "under", "o", "u"}:
        side = pick_num.group(1).strip()
        side = {"o": "over", "u": "under"}.get(side, side)
        try:
            line = round(float(pick_num.group(2)), 2)
        except (TypeError, ValueError):
            line = None
        return (m_core if m_core_match else (m_raw or "Over/Under"),
                "Over" if side == "over" else "Under",
                line)
    return (m_raw, p_raw, None)


def _normalise_period(period: Optional[str]) -> str:
    """"", "fulltime", "FT", "full" → "fulltime"; "1H", "1st half",
    "first half", "halftime" → "firsthalf"; "2H" → "secondhalf"."""
    if not period:
        return "fulltime"
    s = "".join(ch for ch in period.lower() if ch.isalnum())
    if s in ("", "ft", "fulltime", "full", "90min", "match"):
        return "fulltime"
    if s in ("ht", "1h", "firsthalf", "halftime", "1sthalf", "h1"):
        return "firsthalf"
    if s in ("2h", "secondhalf", "2ndhalf", "h2"):
        return "secondhalf"
    return s


def _coerce_line(line: Any) -> Optional[float]:
    if line is None or line == "":
        return None
    try:
        return round(float(line), 2)
    except (TypeError, ValueError):
        return None


# ────────────────────────── dataclasses ───────────────────────────

@dataclass
class SelectionIdentity:
    """Immutable identity tuple used for one-to-one slip matching.
    Two selections are considered "the same" iff ALL five fields
    match.  Pick text alone is NEVER sufficient."""
    match_id: str
    market_label: str
    period: str
    line: Optional[float]
    outcome_tag: str

    def as_tuple(self) -> Tuple[str, str, str, Optional[float], str]:
        return (
            self.match_id,
            self.market_label,
            self.period,
            self.line,
            self.outcome_tag,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "market_label": self.market_label,
            "period": self.period,
            "line": self.line,
            "outcome_tag": self.outcome_tag,
        }


@dataclass
class PlannedSelection:
    """One planned leg with identity, display fields and the raw
    selection dict the placer needs to click."""
    identity: SelectionIdentity
    home_team: str
    away_team: str
    market_label_display: str
    outcome_display: str
    league: Optional[str]
    country: Optional[str]
    odds: Optional[float]
    confidence: Optional[float]
    is_live: bool
    raw: Dict[str, Any]       # original selection dict, pass-through

    def to_dict(self) -> Dict[str, Any]:
        return {
            "identity": self.identity.to_dict(),
            "home_team": self.home_team,
            "away_team": self.away_team,
            "market_label": self.market_label_display,
            "outcome": self.outcome_display,
            "league": self.league,
            "country": self.country,
            "odds": self.odds,
            "confidence": self.confidence,
            "is_live": self.is_live,
        }


@dataclass
class SlipComponent:
    """A group of legs sharing one fixture (``kind='same_game'``) or
    a single standalone leg (``kind='single'``).  Each component is
    one row of Betway's outer accumulator card."""
    kind: str                          # "single" | "same_game"
    match_id: str
    home_team: str
    away_team: str
    league: Optional[str]
    selections: List[PlannedSelection] = field(default_factory=list)

    @property
    def selection_count(self) -> int:
        return len(self.selections)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "match_id": self.match_id,
            "home_team": self.home_team,
            "away_team": self.away_team,
            "league": self.league,
            "selection_count": self.selection_count,
            "selections": [s.to_dict() for s in self.selections],
        }


@dataclass
class SlipPlan:
    """The complete plan handed to the placer and the verifier.
    ``component_count`` is the number of outer-accumulator rows;
    ``selection_count`` is the total number of underlying legs
    (the two are different for any slip holding an SGP)."""
    components: List[SlipComponent] = field(default_factory=list)

    @property
    def component_count(self) -> int:
        return len(self.components)

    @property
    def selection_count(self) -> int:
        return sum(c.selection_count for c in self.components)

    @property
    def has_same_game(self) -> bool:
        return any(c.kind == "same_game" for c in self.components)

    def iter_selections(self):
        for c in self.components:
            for s in c.selections:
                yield c, s

    def to_dict(self) -> Dict[str, Any]:
        return {
            "component_count": self.component_count,
            "selection_count": self.selection_count,
            "has_same_game": self.has_same_game,
            "components": [c.to_dict() for c in self.components],
        }


# ─────────────────────────── builder ─────────────────────────────

class UnsupportedCombinationError(ValueError):
    """Raised when the submitted selections cannot be represented
    as a valid Betway slip: duplicate identity, missing fixture_id,
    exclusive outcomes on the same (market, period, line), etc.

    The message is precise enough to show to the user; the
    ``details`` dict carries structured context for logs/tests.
    """

    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details = details or {}


def _selection_to_identity(sel: Dict[str, Any]) -> SelectionIdentity:
    mid = str(sel.get("match_id") or "").strip()
    # Iter 304 — apply the SAME legacy inference the slip-reader
    # adapter uses so a client that only sends ``pick="Over 2.5"``
    # produces the same identity as the slip reader will extract
    # from the SAME pick text.  Explicit ``line`` wins; otherwise
    # we parse it from the pick (and ``2.5`` out of "Over 2.5").
    explicit_line = _coerce_line(sel.get("line"))
    inferred_line = (
        explicit_line
        if explicit_line is not None
        else _parse_line_from_pick(sel.get("pick"))
    )
    # Iter 312 — collapse the plan-side market label when it
    # embeds the totals line ("Over/Under 1.5", "Over/Under 2.5",
    # "Total Goals 1.5").  Betway's slip-side reader emits
    # market='Over/Under' + line=1.5 (post iter-310 normalisation),
    # so the plan must do the same or every totals leg shows up
    # twice (missing + unexpected) on the pre-stake verifier.
    # The explicit ``line`` field still wins; the market label
    # only contributes a line hint when ``sel['line']`` is absent.
    import re as _re_312
    _raw_market = sel.get("market_label") or sel.get("market") or ""
    _line_in_market = None
    _market_core = _raw_market
    _m312 = _re_312.match(
        r"^\s*(over\s*/\s*under|over/under|total\s*goals|totals|total)"
        r"\s+(-?\d+(?:\.\d+)?)\s*$",
        _raw_market,
        _re_312.IGNORECASE,
    )
    if _m312:
        try:
            _line_in_market = round(float(_m312.group(2)), 2)
        except (TypeError, ValueError):
            _line_in_market = None
        _market_core = "Over/Under"
    if explicit_line is None and _line_in_market is not None:
        inferred_line = _line_in_market
    return SelectionIdentity(
        match_id=mid,
        market_label=_canonical_market_label(_market_core),
        period=_normalise_period(sel.get("market_period")),
        line=inferred_line,
        # ``outcome_tag`` is what BetwayParlayIn callers may supply;
        # ``pick`` is the display label we fall back to.
        outcome_tag=_normalise_outcome_label(
            sel.get("outcome_tag") or sel.get("pick") or ""
        ),
    )


# Markets that are mutually exclusive — two legs on the same
# (match_id, market_label, period, line) with different outcome_tags
# cannot coexist on a Betway slip (one must win, the other must
# lose — correlated to the point of being unsupported).  We flag
# the slip up-front rather than let Betway reject it after the
# user has watched the slip spin.
_EXCLUSIVE_MARKETS = frozenset({
    "1x2", "match winner", "match result", "full time result",
    "double chance", "draw no bet",
    "btts", "both teams to score", "goal/no goal",
    "correct score",
})


def build_slip_plan(
    selections: List[Dict[str, Any]],
) -> SlipPlan:
    """Build a ``SlipPlan`` from the flat ``BetwayParlayIn.selections``
    list.  Groups by canonical ``match_id``; duplicates on identity
    and mutually-exclusive outcomes on the same (market, period,
    line) are rejected with ``UnsupportedCombinationError``.

    Order is preserved so callers can still reason about leg indices.
    """
    if not selections:
        raise UnsupportedCombinationError(
            "No selections provided — a parlay needs at least one leg."
        )

    # (1) Build PlannedSelection objects.  match_id is required for
    #     grouping — a missing one is unsupported (the placer could
    #     still try to find the fixture by team name, but then we
    #     could not group reliably → reject).
    planned: List[PlannedSelection] = []
    for i, raw in enumerate(selections):
        mid = str(raw.get("match_id") or "").strip()
        if not mid:
            raise UnsupportedCombinationError(
                f"selection #{i + 1} is missing match_id — grouping "
                "requires a canonical fixture id for every leg.",
                details={"index": i, "selection": dict(raw)},
            )
        identity = _selection_to_identity(raw)
        planned.append(PlannedSelection(
            identity=identity,
            home_team=str(raw.get("home_team") or "").strip(),
            away_team=str(raw.get("away_team") or "").strip(),
            market_label_display=str(
                raw.get("market_label") or raw.get("market") or ""
            ).strip(),
            outcome_display=str(raw.get("pick") or "").strip(),
            league=raw.get("league"),
            country=raw.get("country"),
            odds=raw.get("odds"),
            confidence=raw.get("confidence"),
            is_live=bool(raw.get("is_live")),
            raw=dict(raw),
        ))

    # (2) Reject duplicate identities (same match + market + period
    #     + line + outcome appears twice).
    seen: Dict[Tuple, int] = {}
    for i, ps in enumerate(planned):
        key = ps.identity.as_tuple()
        if key in seen:
            raise UnsupportedCombinationError(
                "duplicate selection: leg #"
                f"{seen[key] + 1} and leg #{i + 1} have the same "
                "(fixture, market, period, line, outcome) — a Betway "
                "slip cannot carry the same pick twice.",
                details={"first_index": seen[key], "duplicate_index": i,
                         "identity": ps.identity.to_dict()},
            )
        seen[key] = i

    # (3) Reject mutually-exclusive outcomes on the same (match,
    #     market, period, line).
    by_market: Dict[Tuple, List[int]] = {}
    for i, ps in enumerate(planned):
        ident = ps.identity
        if _canonical_market_label(ident.market_label) in _EXCLUSIVE_MARKETS:
            k = (ident.match_id, ident.market_label, ident.period, ident.line)
            by_market.setdefault(k, []).append(i)
    for k, idxs in by_market.items():
        if len(idxs) > 1:
            # Different outcome_tags on an exclusive market is the
            # unsupported case.  Same outcome is already caught by (2).
            tags = {planned[i].identity.outcome_tag for i in idxs}
            if len(tags) > 1:
                picks = ", ".join(
                    f"#{i + 1} {planned[i].outcome_display!r}" for i in idxs
                )
                raise UnsupportedCombinationError(
                    "unsupported combination: legs "
                    f"{picks} are mutually exclusive outcomes on the "
                    f"same market ({k[1]} / {k[2]}) — Betway will not "
                    "accept more than one.",
                    details={
                        "match_id": k[0],
                        "market_label": k[1],
                        "period": k[2],
                        "line": k[3],
                        "indices": idxs,
                    },
                )

    # (4) Group by match_id — preserve first-seen order.
    order: List[str] = []
    buckets: Dict[str, List[PlannedSelection]] = {}
    for ps in planned:
        mid = ps.identity.match_id
        if mid not in buckets:
            buckets[mid] = []
            order.append(mid)
        buckets[mid].append(ps)

    components: List[SlipComponent] = []
    for mid in order:
        ss = buckets[mid]
        kind = "same_game" if len(ss) >= 2 else "single"
        # Pick home/away/league from the first leg; downstream
        # callers only use them for display / fixture-resolution.
        head = ss[0]
        components.append(SlipComponent(
            kind=kind,
            match_id=mid,
            home_team=head.home_team,
            away_team=head.away_team,
            league=head.league,
            selections=ss,
        ))

    return SlipPlan(components=components)


# ─────────────────────── slip-state matching ──────────────────────

def match_slip_against_plan(
    plan: SlipPlan,
    slip_components: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """One-to-one match of ``plan`` against what the slip actually
    renders (as returned by the extended ``_read_slip_state``).

    ``slip_components`` is a list of dicts shaped like::

        {"kind": "single" | "same_game",
         "match_id": str | None,
         "legs": [{"market_label": ..., "period": ...,
                   "line": ..., "outcome_tag": ...}, ...]}

    Returns::

        {"ok": bool,
         "matched": [{...}, ...],         # per plan leg, on hit
         "missing": [{...}, ...],         # planned legs not on slip
         "extra":   [{...}, ...],         # slip legs not in plan
         "mismatched_components": [...]}  # component kind drift

    Pure function — no I/O, no globals.  Pick-text-alone is NEVER
    used; every match consumes an identity tuple.
    """
    result: Dict[str, Any] = {
        "ok": True, "matched": [], "missing": [], "extra": [],
        "mismatched_components": [],
    }

    # Index slip legs by identity for O(n) matching.
    slip_pool: Dict[Tuple, List[Tuple[int, Dict[str, Any]]]] = {}
    for ci, comp in enumerate(slip_components or []):
        for li, leg in enumerate(comp.get("legs") or []):
            # Iter 310 — normalise Betway's slip-side market/pick
            # labels back to the plan's canonical shape.  The live
            # slip emits market='Total Goals' pick='Over1.5'; the
            # plan stores market='Over/Under' line=1.5 pick='Over'.
            # Without this normalisation the verifier reports both
            # a "missing pick" and an "unexpected leg" for the same
            # selection.  The leg's explicit ``line`` field wins
            # when present; otherwise the hint from the pick text
            # is used.
            _slip_market_raw = leg.get("market_label")
            _slip_pick_raw = leg.get("outcome_tag") or leg.get("pick") or ""
            _m_norm, _p_norm, _line_hint = _normalise_slip_market_and_pick(
                _slip_market_raw, _slip_pick_raw,
            )
            _leg_line = leg.get("line")
            if _leg_line is None:
                _leg_line = _line_hint
            key = (
                str(leg.get("match_id") or comp.get("match_id") or ""),
                _canonical_market_label(_m_norm),
                _normalise_period(leg.get("period")),
                _coerce_line(_leg_line),
                _normalise_outcome_label(_p_norm),
            )
            slip_pool.setdefault(key, []).append((ci * 1000 + li, leg))

    # Walk planned legs; consume slip legs from the pool.
    for comp in plan.components:
        for ps in comp.selections:
            key = ps.identity.as_tuple()
            bucket = slip_pool.get(key) or []
            if not bucket:
                result["missing"].append({
                    "identity": ps.identity.to_dict(),
                    "display": f"{ps.home_team} vs {ps.away_team}: "
                               f"{ps.market_label_display} — {ps.outcome_display}",
                })
            else:
                hit = bucket.pop(0)
                result["matched"].append({
                    "identity": ps.identity.to_dict(),
                    "slip_index": hit[0],
                })
                if not bucket:
                    slip_pool.pop(key, None)

    # Anything left over in the pool is an EXTRA slip leg.
    for key, remaining in slip_pool.items():
        for _, leg in remaining:
            result["extra"].append({
                "identity": {
                    "match_id": key[0],
                    "market_label": key[1],
                    "period": key[2],
                    "line": key[3],
                    "outcome_tag": key[4],
                },
                "display": leg.get("display") or leg.get("pick") or "",
            })

    # Component-kind drift: a plan component says same_game but the
    # slip rendered it as two singles, or vice-versa.
    plan_by_mid = {c.match_id: c for c in plan.components}
    for sc in slip_components or []:
        mid = str(sc.get("match_id") or "")
        if not mid or mid not in plan_by_mid:
            continue
        expected = plan_by_mid[mid].kind
        got = sc.get("kind")
        if got and got != expected:
            result["mismatched_components"].append({
                "match_id": mid,
                "expected_kind": expected,
                "actual_kind": got,
            })

    result["ok"] = (
        not result["missing"]
        and not result["extra"]
        and not result["mismatched_components"]
    )
    return result


# ───────────────────── slip-state adapter ─────────────────────────

def extract_slip_components_from_state(
    slip_state: Dict[str, Any],
    plan: SlipPlan,
) -> List[Dict[str, Any]]:
    """Transform the dict returned by ``_read_slip_state`` into the
    ``slip_components`` list that ``match_slip_against_plan`` consumes.

    The slip reader hands us a flat ``legs`` list with ``{event,
    market, pick}`` fields.  We bucket those legs into components
    using the planned fixtures for match — a leg whose ``event``
    text contains both the planned home AND away tokens belongs to
    that fixture.  Legs we can't tie to a planned fixture are
    attached to a synthetic ``match_id="__unknown__"`` component
    so they surface as "extra" in ``match_slip_against_plan``.

    This helper does NOT guess outcome_tag from pick text with
    globbing — it uses the exact ``_normalise_outcome_label``
    canonicalisation so "Over 2.5" and "O 2.5" collide on ``over``.
    """
    legs = slip_state.get("legs") or []
    # Pre-build a fixture -> (home_tokens, away_tokens) index.
    fixture_tokens: List[Tuple[str, str, List[str], List[str]]] = []
    for comp in plan.components:
        h = _tokenise_team(comp.home_team)
        a = _tokenise_team(comp.away_team)
        if h and a:
            fixture_tokens.append((comp.match_id, comp.kind, h, a))

    buckets: Dict[str, Dict[str, Any]] = {}
    for leg in legs:
        ev_norm = _canonical_market_label(leg.get("event") or "")
        mid_hit = None
        for mid, _kind, h_tokens, a_tokens in fixture_tokens:
            if (
                any(t in ev_norm for t in h_tokens)
                and any(t in ev_norm for t in a_tokens)
            ):
                mid_hit = mid
                break
        mid_hit = mid_hit or "__unknown__"
        bucket = buckets.setdefault(mid_hit, {
            "match_id": mid_hit, "kind": None, "legs": [],
        })
        # Iter 310 — normalise the slip-side display labels to the
        # plan's canonical shape so the downstream matcher never
        # sees "Total Goals" + "Over1.5" vs. "Over/Under" + 1.5 +
        # "Over" as different legs.  Prefer the leg's explicit
        # ``line`` field; fall back to the hint extracted by the
        # normaliser; fall back to the pick-text parser last.
        _m_norm, _p_norm, _line_hint = _normalise_slip_market_and_pick(
            leg.get("market"), leg.get("pick"),
        )
        _leg_line = (
            _coerce_line(leg.get("line"))
            if leg.get("line") is not None
            else (_line_hint if _line_hint is not None
                  else _parse_line_from_pick(leg.get("pick")))
        )
        bucket["legs"].append({
            "match_id": mid_hit,
            "market_label": _m_norm or leg.get("market") or "",
            "period": leg.get("period"),
            "line": _leg_line,
            "outcome_tag": leg.get("outcome_tag") or _p_norm or leg.get("pick") or "",
            "pick": leg.get("pick"),
            "display": leg.get("pick"),
        })

    # Derive component kind from leg count; a single-leg bucket is
    # "single", multi-leg is "same_game".  (Betway's own UI collapses
    # multiple legs on one fixture into an SGP card.)
    components: List[Dict[str, Any]] = []
    for mid, bucket in buckets.items():
        bucket["kind"] = "same_game" if len(bucket["legs"]) >= 2 else "single"
        components.append(bucket)
    return components


def _tokenise_team(name: str) -> List[str]:
    """Lower-case alphanumeric tokens of length >= 3 from a team
    name.  Used solely to attribute a slip leg to a planned fixture
    by matching home / away tokens against the leg's event text.

    Iter 312 — strip diacritics so "Colón" tokenises identically
    to "Colon".  Betway renders team names without accents on the
    live slip while the plan carries the accented form; the old
    lower-case-alphanumeric pass left ``colón`` → ``col`` + ``n``
    and the match engine then silently dropped the leg.  Unicode
    NFD decomposition + category('Mn') filter removes combining
    marks without touching base letters.
    """
    if not name:
        return []
    import unicodedata as _ud_312
    decomposed = _ud_312.normalize("NFD", name)
    stripped = "".join(
        ch for ch in decomposed
        if not _ud_312.combining(ch)
    )
    cleaned = "".join(
        ch.lower() if (ch.isalnum() or ch == " ") else " "
        for ch in stripped
    )
    return [tok for tok in cleaned.split() if len(tok) >= 3]


def _parse_line_from_pick(pick: Optional[str]) -> Optional[float]:
    """Extract an over/under / handicap line from pick text.  "Over
    2.5" → 2.5; "Under 1.5" → 1.5; "Home -1.5" → -1.5; "Yes" → None.
    Used as the fallback when the slip leg dict carries no explicit
    ``line`` field (today's ``_read_slip_state`` only emits pick
    text, so the line lives in the string)."""
    if not pick:
        return None
    import re
    m = re.search(r"-?\d+(?:\.\d+)?", pick)
    if not m:
        return None
    try:
        return round(float(m.group(0)), 2)
    except (TypeError, ValueError):
        return None


# ───────────────────────── quote verification ─────────────────────

def verify_slip_quotes(
    plan: SlipPlan,
    slip_odds: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate the price side of a slip against the plan.

    Rules (iter 304):
      * A slip with any ``same_game`` component REQUIRES an
        ``outer_quote`` sourced from Betway (the accumulator's own
        published price).  Multiplying per-leg prices on same-game
        components is forbidden — those legs are correlated.
      * A plain parlay (all ``single`` components) may use the
        per-leg product as a sanity check against the live outer
        quote; both must be readable and within 2 %.
      * ``quote_provenance`` is always set on the return dict:
        ``"outer_bookmaker"`` | ``"per_group_bookmaker"`` |
        ``"product_of_singles"`` | ``"missing"`` | ``"invalid"``.

    ``slip_odds`` is expected to carry::

        {"outer_quote": {"odds_decimal": float | None,
                         "status": "ok" | "suspended" | "unreadable"},
         "group_quotes": [{"match_id": str,
                           "odds_decimal": float | None,
                           "status": "ok" | ...}, ...],
         "per_leg_decimals": [float | None, ...]}

    (The real ``_read_slip_odds`` returns a flat "combined_decimal"
    today; a thin adapter in betway_automation.py normalises the
    old shape into the one above before calling here.)
    """
    out: Dict[str, Any] = {
        "ok": True,
        "quote_provenance": "missing",
        "reasons": [],
    }

    outer = (slip_odds or {}).get("outer_quote") or {}
    outer_dec = outer.get("odds_decimal")
    outer_status = outer.get("status") or "unreadable"

    group_quotes = (slip_odds or {}).get("group_quotes") or []
    group_map = {str(g.get("match_id")): g for g in group_quotes}

    # ── same-game slips MUST have Betway's outer quote. ──────────
    if plan.has_same_game:
        # Every same_game component also needs a per-group quote.
        for comp in plan.components:
            if comp.kind != "same_game":
                continue
            gq = group_map.get(comp.match_id) or {}
            g_dec = gq.get("odds_decimal")
            g_status = gq.get("status") or "unreadable"
            if g_status != "ok" or not g_dec or g_dec <= 1.0:
                out["ok"] = False
                out["reasons"].append(
                    f"same-game component for match_id={comp.match_id!r} "
                    f"has no valid Betway quote (status={g_status}, "
                    f"decimal={g_dec}) — refusing to stake without a "
                    "bookmaker price for the correlated legs."
                )
        if outer_status != "ok" or not outer_dec or outer_dec <= 1.0:
            out["ok"] = False
            out["reasons"].append(
                f"outer accumulator quote is {outer_status} / {outer_dec!r} "
                "— same-game slips require Betway's own combined price; "
                "we will never substitute a product of correlated legs."
            )
        else:
            out["quote_provenance"] = "outer_bookmaker"
        return out

    # ── plain parlay / single: product-of-singles permitted ───────
    legs = (slip_odds or {}).get("per_leg_decimals") or []
    if legs and all(d and d > 1.0 for d in legs):
        product = 1.0
        for d in legs:
            product *= float(d)
        if outer_status == "ok" and outer_dec and outer_dec > 1.0:
            diff_pct = abs(outer_dec - product) / product * 100.0
            if diff_pct > 2.0:
                out["ok"] = False
                out["reasons"].append(
                    f"outer quote {outer_dec} differs from product-of-"
                    f"legs {product:.4f} by {diff_pct:.2f}% (>2%) — "
                    "slip may have drifted since the legs were clicked."
                )
            else:
                out["quote_provenance"] = "outer_bookmaker"
            return out
        # No outer quote — product-of-singles is the fallback, but
        # only when every single leg is readable.
        out["quote_provenance"] = "product_of_singles"
        return out

    # No readable per-leg decimals AND no outer quote.
    out["ok"] = False
    out["quote_provenance"] = "invalid"
    out["reasons"].append(
        "no readable price signal — neither per-leg decimals nor a "
        "Betway outer quote.  Cannot stake without a bookmaker price."
    )
    return out
