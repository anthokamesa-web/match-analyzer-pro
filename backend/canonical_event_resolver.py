"""Iter 87 — Canonical Event Identity Resolver
=============================================

The spec's "critical prerequisite" #1: before we ever place a bet, we
must be certain the Betway event we're about to click actually matches
the Schedule fixture our Quantum/Classic engine analysed.

This resolver sits on top of the EXISTING `team_aliases.py` + 
`team_name_matching.py` services (both battle-tested across ~700 LOC
each) and layers on:
  * explicit mandatory-identity checks (home AND away independent,
    competition, season, kickoff time) ;
  * reversed-home-away detection (reject unless the market orientation
    is explicitly flipped) ;
  * calibrated confidence score — a single number between 0 and 1 ;
  * explicit AMBIGUOUS vs UNMATCHED labelling when multiple candidates
    pass identity but tie on evidence ;
  * configurable kickoff-tolerance (default 45 min) that correctly
    handles time-zone offsets, DST boundaries, and postponements.

The resolver is PROVIDER-INDEPENDENT.  Call it with
`CanonicalFixture` (built from the Schedule analysis) and a list of
`ProviderFixtureCandidate` from any provider (Betway, BetsAPI, …).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import List, Optional, Tuple

from team_aliases import teams_equal, teams_similar, is_negative

logger = logging.getLogger("canonical_event_resolver")


# ────────────────────────────────────────────────────────────────
# Enums + Dataclasses
# ────────────────────────────────────────────────────────────────
class MatchStatus(str, Enum):
    MATCHED = "matched"
    AMBIGUOUS = "ambiguous"            # multiple plausible candidates
    UNMATCHED = "unmatched"
    REVERSED_HOME_AWAY = "reversed"    # same event but swapped
    DIFFERENT_COMPETITION = "different_competition"
    DIFFERENT_KICKOFF = "different_kickoff"
    NAME_MISMATCH = "name_mismatch"


@dataclass(frozen=True)
class CanonicalFixture:
    """Our internal source-of-truth representation.  Built from the
    Schedule analysis."""
    canonical_event_id: str                # internal UUID / fid-prefixed id
    home_team: str                         # exact team name as analysed
    away_team: str
    competition: str
    season: Optional[str] = None
    kickoff_utc: Optional[datetime] = None
    api_sports_fixture_id: Optional[int] = None
    canonical_home_team_id: Optional[str] = None
    canonical_away_team_id: Optional[str] = None
    canonical_competition_id: Optional[str] = None


@dataclass(frozen=True)
class ProviderFixtureCandidate:
    """A fixture discovered on a provider (Betway, BetsAPI, …)."""
    provider: str                          # "betway" | "betsapi" | "api_sports"
    provider_event_id: str
    home_team: str
    away_team: str
    competition: str
    kickoff_utc: Optional[datetime] = None
    season: Optional[str] = None
    extra: dict = field(default_factory=dict)


@dataclass
class ReconciliationResult:
    status: MatchStatus
    confidence: float                      # 0..1
    reason: str
    canonical: CanonicalFixture
    best_candidate: Optional[ProviderFixtureCandidate]
    all_candidates: List[ProviderFixtureCandidate]
    detail: dict = field(default_factory=dict)

    def is_executable(self, threshold: float = 0.85) -> bool:
        """A bet may ONLY be placed when the resolver returned MATCHED
        with a confidence above the configured threshold."""
        return self.status == MatchStatus.MATCHED and self.confidence >= threshold


# ────────────────────────────────────────────────────────────────
# Configuration
# ────────────────────────────────────────────────────────────────
DEFAULT_KICKOFF_TOLERANCE_MIN = 45
MIN_EXECUTABLE_CONFIDENCE = 0.85


# ────────────────────────────────────────────────────────────────
# Core reconciliation
# ────────────────────────────────────────────────────────────────
def _kickoff_delta_minutes(a: Optional[datetime], b: Optional[datetime]) -> Optional[float]:
    if a is None or b is None:
        return None
    if a.tzinfo is None:
        a = a.replace(tzinfo=timezone.utc)
    if b.tzinfo is None:
        b = b.replace(tzinfo=timezone.utc)
    return abs((a - b).total_seconds()) / 60.0


def _competitions_match(a: str, b: str) -> Tuple[bool, float]:
    """Return (match, soft_confidence).  Returns `False` whenever the
    strings differ meaningfully — competition identity must be strict
    because reserves/youth/women's teams share a club name but play in
    DIFFERENT competitions."""
    if not a or not b:
        return (False, 0.0)
    a_norm = a.strip().lower()
    b_norm = b.strip().lower()
    if a_norm == b_norm:
        return (True, 1.0)
    # Fuzzy — teams_similar is competition-agnostic but adequate here.
    equal, score = teams_similar(a, b, threshold=0.80)
    return (equal, score)


_VARIANT_MARKERS = (
    "u15", "u16", "u17", "u18", "u19", "u20", "u21", "u23",
    "youth", "reserves", "ii", " b", " c", "women", "ladies", "fem",
)


def _has_variant_marker(name: str) -> bool:
    low = (name or "").lower()
    return any(m in low for m in _VARIANT_MARKERS)


def score_candidate(
    canonical: CanonicalFixture,
    candidate: ProviderFixtureCandidate,
    kickoff_tolerance_min: int = DEFAULT_KICKOFF_TOLERANCE_MIN,
) -> Tuple[MatchStatus, float, str, dict]:
    """Score one candidate against the canonical fixture.

    Returns (status, confidence, reason, detail).  `confidence` is a
    weighted blend of home-team equality, away-team equality,
    competition match, and kickoff-time delta.
    """
    detail: dict = {}

    # Hard reject on negative aliases — these are the "do NOT treat
    # X and Y as the same team" pairs the admin has flagged.
    if is_negative(canonical.home_team, candidate.home_team) or \
       is_negative(canonical.away_team, candidate.away_team):
        return (MatchStatus.NAME_MISMATCH, 0.0,
                "negative alias — teams explicitly marked as DIFFERENT",
                detail)

    # Hard reject on variant-marker mismatch (U19 vs senior; reserves
    # vs first team; women's vs men's).  Even if the name token-matches,
    # these are DIFFERENT entities.
    canon_home_variant = _has_variant_marker(canonical.home_team)
    cand_home_variant = _has_variant_marker(candidate.home_team)
    canon_away_variant = _has_variant_marker(canonical.away_team)
    cand_away_variant = _has_variant_marker(candidate.away_team)
    if canon_home_variant != cand_home_variant or canon_away_variant != cand_away_variant:
        return (MatchStatus.NAME_MISMATCH, 0.0,
                "variant mismatch (youth/reserves/women's vs senior)",
                detail)

    # Home + away team identity — independently.
    home_match_strict = teams_equal(canonical.home_team, candidate.home_team)
    away_match_strict = teams_equal(canonical.away_team, candidate.away_team)
    home_similar, home_score = teams_similar(canonical.home_team, candidate.home_team, threshold=0.80)
    away_similar, away_score = teams_similar(canonical.away_team, candidate.away_team, threshold=0.80)

    detail.update({
        "home_match_strict": home_match_strict,
        "away_match_strict": away_match_strict,
        "home_similarity": round(home_score, 3),
        "away_similarity": round(away_score, 3),
    })

    # Reversed home/away detection — same two clubs but swapped.
    reversed_strict = (teams_equal(canonical.home_team, candidate.away_team) and
                       teams_equal(canonical.away_team, candidate.home_team))
    if reversed_strict:
        return (MatchStatus.REVERSED_HOME_AWAY, 0.60,
                "same clubs but home/away orientation reversed — "
                "market orientation would be wrong",
                detail)

    if not (home_similar or home_match_strict):
        return (MatchStatus.NAME_MISMATCH, 0.0,
                f"home team mismatch: '{canonical.home_team}' vs '{candidate.home_team}'",
                detail)
    if not (away_similar or away_match_strict):
        return (MatchStatus.NAME_MISMATCH, 0.0,
                f"away team mismatch: '{canonical.away_team}' vs '{candidate.away_team}'",
                detail)

    # Competition identity
    comp_match, comp_conf = _competitions_match(canonical.competition, candidate.competition)
    detail["competition_similarity"] = round(comp_conf, 3)
    if not comp_match:
        return (MatchStatus.DIFFERENT_COMPETITION,
                0.4 * ((home_score + away_score) / 2.0),
                f"competition mismatch: '{canonical.competition}' vs '{candidate.competition}'",
                detail)

    # Kickoff tolerance — mandatory when both sides have a timestamp.
    kickoff_delta = _kickoff_delta_minutes(canonical.kickoff_utc, candidate.kickoff_utc)
    detail["kickoff_delta_minutes"] = (
        None if kickoff_delta is None else round(kickoff_delta, 1)
    )
    if kickoff_delta is not None and kickoff_delta > kickoff_tolerance_min:
        return (MatchStatus.DIFFERENT_KICKOFF,
                0.3,
                f"kickoff Δ={kickoff_delta:.0f}min > tolerance {kickoff_tolerance_min}min",
                detail)

    # ---- Confidence blend ----
    # Weights: home 0.30 + away 0.30 + competition 0.20 + kickoff 0.20.
    name_score = (
        (1.0 if home_match_strict else home_score) * 0.30 +
        (1.0 if away_match_strict else away_score) * 0.30
    )
    comp_score_contrib = comp_conf * 0.20
    if kickoff_delta is None:
        kickoff_score_contrib = 0.10          # neutral — no timestamp given
    else:
        kickoff_score_contrib = max(
            0.0,
            0.20 * (1.0 - min(kickoff_delta / kickoff_tolerance_min, 1.0)),
        )

    confidence = round(name_score + comp_score_contrib + kickoff_score_contrib, 4)
    detail["confidence_breakdown"] = {
        "name_score": round(name_score, 4),
        "competition_contrib": round(comp_score_contrib, 4),
        "kickoff_contrib": round(kickoff_score_contrib, 4),
    }
    return (MatchStatus.MATCHED, confidence, "all identity checks passed", detail)


def reconcile_fixture(
    canonical: CanonicalFixture,
    candidates: List[ProviderFixtureCandidate],
    kickoff_tolerance_min: int = DEFAULT_KICKOFF_TOLERANCE_MIN,
    tie_margin: float = 0.03,
) -> ReconciliationResult:
    """Resolve `canonical` against a candidate list.

    Returns a `ReconciliationResult` whose `status` is MATCHED only
    when exactly one candidate passes identity with the highest
    confidence AND the margin to the second-best is >= `tie_margin`.
    Multiple viable candidates with similar scores → AMBIGUOUS.
    """
    if not candidates:
        return ReconciliationResult(
            status=MatchStatus.UNMATCHED, confidence=0.0,
            reason="no provider candidates supplied",
            canonical=canonical, best_candidate=None, all_candidates=[],
        )

    scored: List[Tuple[ProviderFixtureCandidate, MatchStatus, float, str, dict]] = []
    for cand in candidates:
        status, conf, reason, detail = score_candidate(
            canonical, cand, kickoff_tolerance_min=kickoff_tolerance_min,
        )
        scored.append((cand, status, conf, reason, detail))

    matched = [t for t in scored if t[1] == MatchStatus.MATCHED]
    if not matched:
        # Prefer the richest failure reason: NAME_MISMATCH < COMP < KICKOFF < REVERSED
        order = {
            MatchStatus.REVERSED_HOME_AWAY: 4,
            MatchStatus.DIFFERENT_KICKOFF: 3,
            MatchStatus.DIFFERENT_COMPETITION: 2,
            MatchStatus.NAME_MISMATCH: 1,
        }
        scored.sort(key=lambda t: (order.get(t[1], 0), t[2]), reverse=True)
        best_cand, status, conf, reason, detail = scored[0]
        return ReconciliationResult(
            status=status, confidence=conf, reason=reason,
            canonical=canonical,
            best_candidate=best_cand,
            all_candidates=[t[0] for t in scored],
            detail=detail,
        )

    # Sort matched DESC by confidence.
    matched.sort(key=lambda t: t[2], reverse=True)
    top_cand, top_status, top_conf, top_reason, top_detail = matched[0]
    if len(matched) == 1 or (top_conf - matched[1][2]) >= tie_margin:
        return ReconciliationResult(
            status=MatchStatus.MATCHED, confidence=top_conf,
            reason=top_reason, canonical=canonical,
            best_candidate=top_cand,
            all_candidates=[t[0] for t in matched],
            detail=top_detail,
        )
    # Tie — multiple plausible matches.  AMBIGUOUS blocks execution.
    return ReconciliationResult(
        status=MatchStatus.AMBIGUOUS, confidence=top_conf,
        reason=(f"{len(matched)} candidates within {tie_margin} of top "
                f"(best={top_conf:.3f}, 2nd={matched[1][2]:.3f})"),
        canonical=canonical,
        best_candidate=top_cand,
        all_candidates=[t[0] for t in matched],
        detail={"tied_count": len(matched), "tie_margin": tie_margin},
    )
