"""Iter 90 — Phase G: Multi-leg Parlay Engine
================================================================================

Builds on the Phase F `auto_bet_engine` pure functions. A parlay is a
list of 2-N `SingleBetRequest` legs; this module runs per-leg validation
and whole-slip quorum / combined-stake / combined-odds checks before
promoting the slip to the shared state machine.

The Betway Playwright worker already accepts a list of selections —
we reuse `run_betway_parlay` to place the whole slip in one shot.
"""
from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from hidden_picks import is_hidden

from auto_bet_engine import (
    AutoBetConfig,
    RiskVerdict,
    SingleBetRequest,
    _parse_market_label_tolerant,
    resolve_selection,
)

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────
# Parlay-specific config (extends AutoBetConfig with slip rules)
# ─────────────────────────────────────────────────────────────
@dataclass
class ParlayConfig:
    """Separate config for the parlay surface. The user's existing
    AutoBetConfig covers per-leg risk gates; this adds slip-wide ones."""
    enabled: bool = False
    min_legs: int = 2
    max_legs: int = 8
    min_combined_odds: float = 1.80
    max_combined_odds: float = 25.0
    min_leg_confidence: float = 70.0
    min_slip_confidence: float = 50.0        # product of leg probs × 100
    max_stake_per_slip: float = 20.0
    daily_slip_loss_stop: float = 100.0      # separate from single-bet stop
    duplicate_window_hours: int = 24
    allow_same_fixture_legs: bool = False    # reject correlated legs

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "ParlayConfig":
        if not d:
            return cls()
        return cls(
            enabled=bool(d.get("enabled", False)),
            min_legs=int(d.get("min_legs", 2)),
            max_legs=int(d.get("max_legs", 8)),
            min_combined_odds=float(d.get("min_combined_odds", 1.80)),
            max_combined_odds=float(d.get("max_combined_odds", 25.0)),
            min_leg_confidence=float(d.get("min_leg_confidence", 70.0)),
            min_slip_confidence=float(d.get("min_slip_confidence", 50.0)),
            max_stake_per_slip=float(d.get("max_stake_per_slip", 20.0)),
            daily_slip_loss_stop=float(d.get("daily_slip_loss_stop", 100.0)),
            duplicate_window_hours=int(d.get("duplicate_window_hours", 24)),
            allow_same_fixture_legs=bool(d.get("allow_same_fixture_legs", False)),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "min_legs": self.min_legs,
            "max_legs": self.max_legs,
            "min_combined_odds": self.min_combined_odds,
            "max_combined_odds": self.max_combined_odds,
            "min_leg_confidence": self.min_leg_confidence,
            "min_slip_confidence": self.min_slip_confidence,
            "max_stake_per_slip": self.max_stake_per_slip,
            "daily_slip_loss_stop": self.daily_slip_loss_stop,
            "duplicate_window_hours": self.duplicate_window_hours,
            "allow_same_fixture_legs": self.allow_same_fixture_legs,
        }


# ─────────────────────────────────────────────────────────────
# Request envelope
# ─────────────────────────────────────────────────────────────
@dataclass
class ParlayLeg:
    """A single leg of a parlay slip."""
    match_id: str
    home_team: str
    away_team: str
    league: Optional[str]
    market_label: str
    pick: str
    odds: float
    quantum_confidence: Optional[float] = None
    event_match_confidence: Optional[float] = None
    kickoff_utc: Optional[datetime] = None
    is_live: bool = False
    note: Optional[str] = None
    country: Optional[str] = None   # Iter 244 — Disambiguates same-named leagues

    def to_dict(self) -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "home_team": self.home_team,
            "away_team": self.away_team,
            "league": self.league,
            "country": self.country,
            "market_label": self.market_label,
            "pick": self.pick,
            "odds": self.odds,
            "quantum_confidence": self.quantum_confidence,
            "event_match_confidence": self.event_match_confidence,
            "kickoff_utc": self.kickoff_utc.isoformat() if isinstance(self.kickoff_utc, datetime) else self.kickoff_utc,
            "is_live": self.is_live,
            "note": self.note,
        }


@dataclass
class ParlayRequest:
    legs: List[ParlayLeg]
    stake: float
    note: Optional[str] = None


@dataclass
class LegVerdict:
    """Per-leg verdict within a parlay. Mirrors `RiskVerdict` fields the
    caller cares about."""
    ok: bool
    reasons: List[str] = field(default_factory=list)
    canonical_market_key: Optional[str] = None
    canonical_side: Optional[str] = None


@dataclass
class ParlayVerdict:
    ok: bool
    reasons: List[str] = field(default_factory=list)
    leg_verdicts: List[LegVerdict] = field(default_factory=list)
    combined_odds: float = 1.0
    slip_confidence_pct: float = 0.0  # product of leg probs × 100
    # Phase C3 — explicit independence contract.  The combined slip
    # probability here is the SIMPLE PRODUCT of per-leg calibrated
    # probabilities, which is only mathematically correct when all
    # legs are independent.  In practice legs from the same match,
    # same league, or correlated leagues/markets violate that
    # assumption.  Expose the method + warning so downstream consumers
    # cannot silently treat this as a verified joint probability.
    combined_probability_method: str = "independence_assumed"
    independence_warning: Optional[str] = None

    def add(self, reason: str) -> None:
        self.reasons.append(reason)
        self.ok = False


# ─────────────────────────────────────────────────────────────
# Core: per-leg + whole-slip validation
# ─────────────────────────────────────────────────────────────
def _validate_leg(leg: ParlayLeg, autobet: AutoBetConfig, min_leg_conf: float) -> LegVerdict:
    v = LegVerdict(ok=True)
    if is_hidden(leg.market_label, leg.pick):
        v.ok = False
        v.reasons.append(f"'{leg.market_label} {leg.pick}' is switched off on this platform")
    if leg.odds <= 1.0:
        v.ok = False
        v.reasons.append(f"Leg odds {leg.odds} must be > 1.0")
    if leg.odds < autobet.min_odds:
        v.ok = False
        v.reasons.append(f"Leg odds {leg.odds:.2f} below min_odds {autobet.min_odds:.2f}")
    if leg.odds > autobet.max_odds:
        v.ok = False
        v.reasons.append(f"Leg odds {leg.odds:.2f} above max_odds {autobet.max_odds:.2f}")
    # Confidence floor — slip uses its own min_leg_confidence; per-user
    # Quantum floor in `autobet` is intentionally NOT re-enforced for
    # parlays (singles have the stricter 85% default; parlays allow 70%).
    if (leg.quantum_confidence or 0.0) < min_leg_conf:
        v.ok = False
        v.reasons.append(
            f"Leg confidence {leg.quantum_confidence or 0:.1f} < min {min_leg_conf:.1f}"
        )
    if (leg.event_match_confidence or 0.0) < autobet.min_event_match_confidence:
        v.ok = False
        v.reasons.append(
            f"Event-match confidence {leg.event_match_confidence or 0:.2f} < "
            f"min {autobet.min_event_match_confidence:.2f}"
        )
    parsed = _parse_market_label_tolerant(leg.market_label) or {}
    canon_key = parsed.get("canonical_key")
    v.canonical_market_key = canon_key
    if not canon_key:
        v.ok = False
        v.reasons.append(f"Market '{leg.market_label}' not in canonical taxonomy")
    elif canon_key not in autobet.allowed_markets:
        v.ok = False
        v.reasons.append(f"Canonical market '{canon_key}' not in allowed_markets")
    else:
        side = resolve_selection(canon_key, leg.pick)
        if side is None:
            v.ok = False
            v.reasons.append(
                f"Selection '{leg.pick}' is not a valid side for '{canon_key}'"
            )
        else:
            v.canonical_side = side.value if hasattr(side, "value") else str(side)
    return v


def evaluate_parlay(
    req: ParlayRequest,
    parlay_cfg: ParlayConfig,
    autobet_cfg: AutoBetConfig,
    *,
    daily_slip_loss: float = 0.0,
    duplicate_slip_exists: bool = False,
) -> ParlayVerdict:
    """Pure parlay evaluator. Enforces per-leg validation + whole-slip
    quorum (all legs must pass), combined-odds band, slip-level stake
    cap, confidence floor, same-fixture guard, and duplicate guard.
    """
    v = ParlayVerdict(ok=True)

    if not parlay_cfg.enabled:
        v.add("Parlay betting disabled for this user")

    if req.stake <= 0:
        v.add(f"Slip stake must be positive (got {req.stake})")
    if req.stake > parlay_cfg.max_stake_per_slip:
        v.add(
            f"Slip stake {req.stake:.2f} exceeds max_stake_per_slip "
            f"{parlay_cfg.max_stake_per_slip:.2f}"
        )

    legs = req.legs or []
    if len(legs) < parlay_cfg.min_legs:
        v.add(f"Need at least {parlay_cfg.min_legs} legs (got {len(legs)})")
    if len(legs) > parlay_cfg.max_legs:
        v.add(f"Exceeds max_legs {parlay_cfg.max_legs} (got {len(legs)})")

    if daily_slip_loss >= parlay_cfg.daily_slip_loss_stop:
        v.add(
            f"Daily slip loss stop reached: "
            f"{daily_slip_loss:.2f} >= {parlay_cfg.daily_slip_loss_stop:.2f}"
        )

    if duplicate_slip_exists:
        v.add(
            f"Duplicate slip within {parlay_cfg.duplicate_window_hours}h "
            "(same fixture/market/selection set)"
        )

    # Validate every leg; short-circuit nothing (collect all issues).
    combined_odds = 1.0
    combined_prob = 1.0
    seen_match_ids: set = set()
    # Phase C3 — unconditionally track fixtures seen so we can emit
    # the independence warning even when ``allow_same_fixture_legs``
    # permits duplicates on the slip.
    all_match_ids: List[str] = []
    for leg in legs:
        lv = _validate_leg(leg, autobet_cfg, parlay_cfg.min_leg_confidence)
        v.leg_verdicts.append(lv)
        if not lv.ok:
            v.ok = False
        combined_odds *= max(1.0001, float(leg.odds or 1.0))
        p = max(0.0, min(1.0, float(leg.quantum_confidence or 0.0) / 100.0))
        combined_prob *= p
        all_match_ids.append(leg.match_id)
        if not parlay_cfg.allow_same_fixture_legs:
            if leg.match_id in seen_match_ids:
                v.add(
                    f"Duplicate fixture in slip: {leg.home_team} vs {leg.away_team} "
                    "(set allow_same_fixture_legs=true to permit)"
                )
            seen_match_ids.add(leg.match_id)

    v.combined_odds = round(combined_odds, 4)
    v.slip_confidence_pct = round(combined_prob * 100.0, 2)
    # Phase C3 — set an explicit warning whenever the independence
    # assumption is likely violated.  Detection heuristic:
    #   * any two legs share a fixture (match_id)
    #   * any two legs share a league (same-league correlation)
    # These are strong signals that the simple product understates
    # the joint probability.  The downstream UI/log consumer MUST
    # surface this to the operator; we do NOT auto-adjust the number.
    _league_counts: Dict[str, int] = {}
    for leg in legs:
        lg = (leg.league or "").strip().lower()
        if lg:
            _league_counts[lg] = _league_counts.get(lg, 0) + 1
    _warnings: List[str] = []
    if len(set(all_match_ids)) < len(all_match_ids):
        _warnings.append("same-fixture legs (product understates joint prob)")
    _dup_leagues = [lg for lg, n in _league_counts.items() if n >= 2]
    if _dup_leagues:
        _warnings.append(
            f"multiple legs in league(s) {sorted(_dup_leagues)} "
            "(correlation not modelled)"
        )
    if _warnings:
        v.independence_warning = "; ".join(_warnings)

    if v.combined_odds < parlay_cfg.min_combined_odds:
        v.add(
            f"Combined odds {v.combined_odds:.2f} below min_combined_odds "
            f"{parlay_cfg.min_combined_odds:.2f}"
        )
    if v.combined_odds > parlay_cfg.max_combined_odds:
        v.add(
            f"Combined odds {v.combined_odds:.2f} above max_combined_odds "
            f"{parlay_cfg.max_combined_odds:.2f}"
        )
    if v.slip_confidence_pct < parlay_cfg.min_slip_confidence:
        v.add(
            f"Slip confidence {v.slip_confidence_pct:.1f}% below min "
            f"{parlay_cfg.min_slip_confidence:.1f}%"
        )

    return v


# ─────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────
def new_slip_id() -> str:
    return str(uuid.uuid4())


def parlay_dedup_key(legs: List[ParlayLeg], verdicts: List[LegVerdict]) -> str:
    """Order-independent fingerprint of a slip. Hash the sorted tuple
    of (match_id, canonical_market_key, canonical_side)."""
    parts: List[str] = []
    for leg, v in zip(legs, verdicts):
        parts.append(f"{leg.match_id}|{v.canonical_market_key or '?'}|{v.canonical_side or '?'}")
    parts.sort()
    return "||".join(parts)


def to_betway_selections(req: ParlayRequest) -> List[Dict[str, Any]]:
    """Convert the slip legs into the dict shape Betway automation expects.

    Each dict is enriched with ``selector`` + ``alt_selectors`` fields
    via ``betway_automation.enrich_selection_with_locators`` — the same
    outcome-locator race ``run_betway_parlay`` runs live.  This lets
    the Session Bridge runner click the correct outcome tile without
    re-doing the match + market lookup on the backend side.
    """
    # Imported here (not at module top) so a circular import between
    # betway_automation and parlay_engine can't deadlock on cold start.
    from betway_automation import enrich_selection_with_locators

    out: List[Dict[str, Any]] = []
    for leg in req.legs:
        out.append(enrich_selection_with_locators({
            "match_id": leg.match_id,
            "home_team": leg.home_team,
            "away_team": leg.away_team,
            "league": leg.league,
            "country": leg.country,
            "kickoff_iso": (
                leg.kickoff_utc.isoformat()
                if isinstance(leg.kickoff_utc, datetime)
                else leg.kickoff_utc
            ),
            "market_label": leg.market_label,
            "pick": leg.pick,
            "odds": leg.odds,
            "confidence": leg.quantum_confidence,
            "is_live": leg.is_live,
        }))
    return out
