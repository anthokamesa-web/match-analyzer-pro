"""Iter 88 — Autonomous Betting Engine (Phase F: Single-bet real execution)
================================================================================

The spec's Phase F: place REAL single bets on Betway, driven by analysed
Schedule picks, with aggressive server-side guardrails and a strict state
machine so we never submit a slip that fails validation.

State machine
-------------
    DRAFT ──► VALIDATED ──► QUEUED ──► PLACING ──► PLACED ──► SETTLED
       │          │           │           │           │
       └──► REJECTED ◄────────┴───────────┴───────────┘
                 (any gate failure or Betway error)

Guardrails (all server-enforced, config persisted per-user):
  * Max stake per bet
  * Daily loss stop (sum of losing stakes in rolling 24h window)
  * Min / max odds band
  * Max concurrent open positions
  * Duplicate guard  (one bet per fixture×market×selection per window)
  * Minimum Quantum confidence
  * Minimum canonical event-match confidence
  * Allowed canonical market whitelist
  * Dry-run first N bets (uses Betway `booking_code` action, no money
    moves) so a human can inspect the slip before enabling live mode.

Pure functions in this module (`evaluate_risk_gates`, `build_canonical_envelope`,
`compute_ledger_snapshot`) are easy to pytest without a running Mongo or
Betway browser.  I/O lives in `routes/auto_bet_routes.py`.
"""
from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

try:
    from canonical_market_taxonomy import (  # type: ignore
        REGISTRY as MARKET_REGISTRY,
        parse_market_label,
        resolve_selection,
    )
except Exception:  # pragma: no cover - keeps unit tests importable
    MARKET_REGISTRY = {}
    parse_market_label = lambda s: {"canonical_key": None, "known": False}  # type: ignore
    resolve_selection = lambda k, s: None  # type: ignore

logger = logging.getLogger(__name__)


# Common provider labels bake the Over/Under line into the market string
# ("Over/Under 2.5 Goals"), but the canonical taxonomy keys markets by
# SHAPE only — the line is extracted separately.  Strip trailing numeric
# tokens before we hand the label to the taxonomy.
import re as _re_lp
_LINE_STRIP_RE = _re_lp.compile(r"[0-9]+(?:[.,][0-9]+)?")


def _strip_line_tokens(label: str) -> str:
    if not label:
        return ""
    return _LINE_STRIP_RE.sub(" ", label).strip()


def _parse_market_label_tolerant(label: str) -> Dict[str, Any]:
    """Try the raw label first, then a numbers-stripped version so UI
    strings like "Over/Under 2.5 Goals" or "Asian Handicap -1.5" resolve."""
    parsed = parse_market_label(label) or {}
    if parsed.get("canonical_key"):
        return parsed
    stripped = _strip_line_tokens(label)
    if stripped and stripped != label:
        parsed2 = parse_market_label(stripped) or {}
        if parsed2.get("canonical_key"):
            # keep the line from the ORIGINAL (parse_market_label already
            # pulled it) — merge both results
            parsed2["line"] = parsed.get("line") or parsed2.get("line")
            parsed2["handicap"] = parsed.get("handicap") or parsed2.get("handicap")
            parsed2["raw_label"] = label
            return parsed2
    return parsed


# ─────────────────────────────────────────────────────────────
# States
# ─────────────────────────────────────────────────────────────
class AutoBetState(str, Enum):
    DRAFT = "draft"
    VALIDATED = "validated"
    QUEUED = "queued"
    PLACING = "placing"
    PLACED = "placed"
    SETTLED = "settled"
    REJECTED = "rejected"
    FAILED = "failed"
    # Iter 94 — mirrors X5 Rollover's "needs_review" (ticket #288530): the
    # Place Bet click may have been accepted by Betway even though the
    # worker saw no confirmation (no_confirmation / timeout / crash after
    # the click). Treating that as a plain FAILED let the scheduler retry
    # with a different candidate next tick, silently leaving a real Betway
    # stake unrecorded in the user's ledger. NEEDS_REVIEW stops same-day
    # autopilot placement entirely until a human/user confirms via My Bets.
    NEEDS_REVIEW = "needs_review"
    # Iter 288530-NR — Betway's event-card finder couldn't locate the
    # fixture.  The ticket captures the full list of games Betway *did*
    # show on that page so the user can confirm the correct Betway
    # team names.  After confirmation we save the alias pair in the
    # shared ``team_name_aliases`` collection and retry the bet once,
    # as long as kickoff is still further out than the user's
    # kickoff lead.
    NAME_REVIEW = "name_review"


ALLOWED_TRANSITIONS: Dict[AutoBetState, set] = {
    AutoBetState.DRAFT: {AutoBetState.VALIDATED, AutoBetState.REJECTED},
    AutoBetState.VALIDATED: {AutoBetState.QUEUED, AutoBetState.REJECTED},
    AutoBetState.QUEUED: {AutoBetState.PLACING, AutoBetState.REJECTED},
    AutoBetState.PLACING: {
        AutoBetState.PLACED, AutoBetState.FAILED,
        AutoBetState.NEEDS_REVIEW, AutoBetState.NAME_REVIEW,
    },
    AutoBetState.PLACED: {AutoBetState.SETTLED, AutoBetState.FAILED},
    AutoBetState.SETTLED: set(),
    AutoBetState.REJECTED: set(),
    AutoBetState.FAILED: set(),
    AutoBetState.NEEDS_REVIEW: set(),
    # NAME_REVIEW can be resolved into a retry (PLACING) or marked
    # FAILED when kickoff slipped past the lead window.
    AutoBetState.NAME_REVIEW: {AutoBetState.PLACING, AutoBetState.FAILED},
}


def can_transition(current: AutoBetState, nxt: AutoBetState) -> bool:
    return nxt in ALLOWED_TRANSITIONS.get(current, set())


# Iter 94 — shared with x5_rollover_scheduler.py (ticket #288530). A single
# source of truth for "Betway may have accepted this bet even though we
# can't confirm it" so Single/Parlay auto-bet and X5 Rollover never drift.
_NOT_CLICKED_MSGS = ("could not click the place bet button",)


def bet_may_have_been_placed(result: Dict[str, Any]) -> bool:
    """True when Betway may have accepted the bet even though the run did
    not report success: no confirmation after the click, a timeout (stage
    unknown), a crash, or any failure at the place_bet stage other than
    'could not click'."""
    stage = (result.get("stage") or "").lower()
    msg = (result.get("message") or "").lower()
    if stage in ("no_confirmation", "timeout", "crash"):
        return True
    if stage == "place_bet":
        return not any(m in msg for m in _NOT_CLICKED_MSGS)
    return False


# ─────────────────────────────────────────────────────────────
# Config (per-user, persisted; defaults enforced server-side)
# ─────────────────────────────────────────────────────────────
# 2026-12-III — HT markets are now allowed by default.  The user's
# Autopilot market checklist (with HT BTTS Yes + HT Under 0.5
# turned OFF by default) controls which sides actually get picked;
# the auto-bet risk gate just needs the canonical key allow-listed
# or every HT bet gets rejected with "market_not_allowed".
DEFAULT_ALLOWED_MARKETS: List[str] = [
    "FT_1X2",
    "FT_OU_GOALS",
    "FT_BTTS",
    "FT_DNB",
    "FT_DOUBLE_CHANCE",
    "HT_BTTS",
    "HT_OU_GOALS",
]

# All canonical market keys the auto-bet engine is willing to accept in a
# user's `allowed_markets` config.  Half-time markets (HT_BTTS, HT_OU_GOALS)
# are available but intentionally kept OFF in DEFAULT_ALLOWED_MARKETS — the
# user must explicitly enable them in Autopilot settings before any HT bet
# will clear validation.
AVAILABLE_MARKETS: List[str] = [
    "FT_1X2",
    "FT_OU_GOALS",
    "FT_BTTS",
    "FT_DNB",
    "FT_DOUBLE_CHANCE",
    "HT_BTTS",
    "HT_OU_GOALS",
]


@dataclass
class AutoBetConfig:
    """Per-user guardrail config.  Values are intentionally conservative;
    users can widen via POST /api/auto-bet/config but can never disable
    risk checks completely."""

    enabled: bool = False                           # master kill switch
    max_stake_per_bet: float = 50.0
    daily_loss_stop: float = 200.0                  # rolling 24h stop
    min_odds: float = 1.40
    max_odds: float = 5.00
    max_open_positions: int = 10
    min_quantum_confidence: float = 85.0            # 0-100
    min_event_match_confidence: float = 0.85        # 0-1 canonical resolver
    allowed_markets: List[str] = field(default_factory=lambda: list(DEFAULT_ALLOWED_MARKETS))
    duplicate_window_hours: int = 24
    dry_run_first_n: int = 3                        # first N bets use booking_code
    # Support #335223 - "auto" = place real bets (default), "booking_code" =
    # Autopilot only builds the Betway slip as a guest and returns a booking code.
    placement_mode: str = "auto"

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "AutoBetConfig":
        if not d:
            return cls()
        return cls(
            enabled=bool(d.get("enabled", False)),
            max_stake_per_bet=float(d.get("max_stake_per_bet", 50.0)),
            daily_loss_stop=float(d.get("daily_loss_stop", 200.0)),
            min_odds=float(d.get("min_odds", 1.40)),
            max_odds=float(d.get("max_odds", 5.00)),
            max_open_positions=int(d.get("max_open_positions", 10)),
            min_quantum_confidence=float(d.get("min_quantum_confidence", 85.0)),
            min_event_match_confidence=float(d.get("min_event_match_confidence", 0.85)),
            allowed_markets=list(d.get("allowed_markets") or DEFAULT_ALLOWED_MARKETS),
            duplicate_window_hours=int(d.get("duplicate_window_hours", 24)),
            dry_run_first_n=int(d.get("dry_run_first_n", 3)),
            placement_mode=("booking_code" if d.get("placement_mode") == "booking_code" else "auto"),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "max_stake_per_bet": self.max_stake_per_bet,
            "daily_loss_stop": self.daily_loss_stop,
            "min_odds": self.min_odds,
            "max_odds": self.max_odds,
            "max_open_positions": self.max_open_positions,
            "min_quantum_confidence": self.min_quantum_confidence,
            "min_event_match_confidence": self.min_event_match_confidence,
            "allowed_markets": list(self.allowed_markets),
            "duplicate_window_hours": self.duplicate_window_hours,
            "dry_run_first_n": self.dry_run_first_n,
            "placement_mode": self.placement_mode,
        }


# ─────────────────────────────────────────────────────────────
# Request envelope (one single bet)
# ─────────────────────────────────────────────────────────────
@dataclass
class SingleBetRequest:
    match_id: str
    home_team: str
    away_team: str
    league: Optional[str]
    market_label: str               # provider / UI label e.g. "Over/Under 2.5 Goals"
    pick: str                       # provider / UI label e.g. "Over"
    odds: float
    stake: float
    quantum_confidence: Optional[float] = None
    event_match_confidence: Optional[float] = None  # canonical resolver confidence
    kickoff_utc: Optional[datetime] = None
    is_live: bool = False
    note: Optional[str] = None
    country: Optional[str] = None   # disambiguates same-named leagues on Betway


# ─────────────────────────────────────────────────────────────
# Risk gates — PURE, easy to test
# ─────────────────────────────────────────────────────────────
@dataclass
class RiskVerdict:
    ok: bool
    reasons: List[str] = field(default_factory=list)
    canonical_market_key: Optional[str] = None
    canonical_side: Optional[str] = None
    dry_run: bool = False

    def add(self, reason: str) -> None:
        self.reasons.append(reason)
        self.ok = False


def evaluate_risk_gates(
    req: SingleBetRequest,
    config: AutoBetConfig,
    *,
    open_positions: int,
    daily_realised_loss: float,
    placed_bets_count: int,
    duplicate_exists: bool,
) -> RiskVerdict:
    """Pure risk evaluator.  Caller is responsible for sourcing the
    runtime inputs (open positions, realised loss, duplicate flag)
    from Mongo.
    """
    v = RiskVerdict(ok=True)

    if not config.enabled:
        v.add("Auto-bet is disabled for this user (toggle it on in Config)")

    from hidden_picks import is_hidden
    if is_hidden(req.market_label, req.pick):
        v.add(f"'{req.market_label} {req.pick}' is switched off on this platform")

    # Stake
    if req.stake <= 0:
        v.add(f"Stake must be positive (got {req.stake})")
    elif req.stake > config.max_stake_per_bet:
        v.add(
            f"Stake {req.stake:.2f} exceeds max_stake_per_bet "
            f"{config.max_stake_per_bet:.2f}"
        )

    # Odds band
    if req.odds < config.min_odds:
        v.add(f"Odds {req.odds:.2f} below min_odds {config.min_odds:.2f}")
    if req.odds > config.max_odds:
        v.add(f"Odds {req.odds:.2f} above max_odds {config.max_odds:.2f}")

    # Daily loss stop
    if daily_realised_loss >= config.daily_loss_stop:
        v.add(
            f"Daily loss stop reached: realised loss "
            f"{daily_realised_loss:.2f} >= {config.daily_loss_stop:.2f}"
        )

    # Open positions
    if open_positions >= config.max_open_positions:
        v.add(
            f"Open positions {open_positions} >= max_open_positions "
            f"{config.max_open_positions}"
        )

    # Quantum confidence
    if (req.quantum_confidence or 0.0) < config.min_quantum_confidence:
        v.add(
            f"Quantum confidence {req.quantum_confidence or 0:.1f} < "
            f"min {config.min_quantum_confidence:.1f}"
        )

    # Event-match confidence (canonical resolver)
    if (req.event_match_confidence or 0.0) < config.min_event_match_confidence:
        v.add(
            f"Event-match confidence "
            f"{req.event_match_confidence or 0:.2f} < min "
            f"{config.min_event_match_confidence:.2f}"
        )

    # Market whitelist via canonical taxonomy
    parsed = _parse_market_label_tolerant(req.market_label) or {}
    canon_key = parsed.get("canonical_key")
    v.canonical_market_key = canon_key
    if not canon_key:
        v.add(f"Market label '{req.market_label}' is not in the canonical taxonomy")
    elif canon_key not in config.allowed_markets:
        v.add(
            f"Canonical market '{canon_key}' not allowed in config "
            f"(allowed: {', '.join(config.allowed_markets)})"
        )
    else:
        side = resolve_selection(canon_key, req.pick)
        if side is None:
            v.add(
                f"Selection '{req.pick}' is not a valid side for canonical "
                f"market '{canon_key}'"
            )
        else:
            v.canonical_side = side.value if hasattr(side, "value") else str(side)

    # Duplicate guard
    if duplicate_exists:
        v.add(
            f"Duplicate bet in last {config.duplicate_window_hours}h "
            f"for this fixture/market/selection"
        )

    # Decide dry-run mode (not a failure)
    v.dry_run = placed_bets_count < max(0, config.dry_run_first_n)

    return v


# ─────────────────────────────────────────────────────────────
# Ledger
# ─────────────────────────────────────────────────────────────
@dataclass
class LedgerSnapshot:
    total_bets: int
    open_positions: int
    settled_wins: int
    settled_losses: int
    settled_voids: int
    total_staked: float
    total_returned: float
    realised_pnl: float
    daily_realised_loss: float
    hit_rate: float
    roi_pct: float


def compute_ledger_snapshot(
    bets: List[Dict[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> LedgerSnapshot:
    """Compute summary stats from a list of auto-bet documents."""
    now = now or datetime.now(timezone.utc)
    day_cutoff = now - timedelta(hours=24)

    total = len(bets)
    open_n = 0
    wins = 0
    losses = 0
    voids = 0
    staked = 0.0
    returned = 0.0
    daily_loss = 0.0
    settled_staked = 0.0

    for b in bets:
        stake = float(b.get("stake") or 0)
        state = str(b.get("state") or "")
        verdict = (b.get("settlement") or {}).get("verdict")  # won/lost/void
        payout = float((b.get("settlement") or {}).get("payout") or 0)

        if state == AutoBetState.PLACED.value:
            open_n += 1
            staked += stake
        elif state == AutoBetState.SETTLED.value:
            staked += stake
            settled_staked += stake
            if verdict == "won":
                wins += 1
                returned += payout
            elif verdict == "lost":
                losses += 1
                try:
                    placed_at = _parse_iso(b.get("placed_at") or b.get("created_at"))
                    if placed_at and placed_at >= day_cutoff:
                        daily_loss += stake
                except Exception:
                    pass
            elif verdict == "void":
                voids += 1
                returned += stake  # void returns stake

    pnl = returned - staked
    graded = wins + losses
    hit_rate = (wins / graded * 100.0) if graded else 0.0
    roi = ((returned - settled_staked) / settled_staked * 100.0) if settled_staked else 0.0

    return LedgerSnapshot(
        total_bets=total,
        open_positions=open_n,
        settled_wins=wins,
        settled_losses=losses,
        settled_voids=voids,
        total_staked=round(staked, 2),
        total_returned=round(returned, 2),
        realised_pnl=round(pnl, 2),
        daily_realised_loss=round(daily_loss, 2),
        hit_rate=round(hit_rate, 2),
        roi_pct=round(roi, 2),
    )


def _parse_iso(s: Optional[str]) -> Optional[datetime]:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d
    except Exception:
        return None


# ─────────────────────────────────────────────────────────────
# Helpers for routes
# ─────────────────────────────────────────────────────────────
def build_canonical_envelope(req: SingleBetRequest, verdict: RiskVerdict) -> Dict[str, Any]:
    """Shape the canonical representation stored alongside the bet so
    settlement + dedup lookups work after Betway label drift."""
    return {
        "canonical_market_key": verdict.canonical_market_key,
        "canonical_side": verdict.canonical_side,
        "provider_market_label": req.market_label,
        "provider_pick": req.pick,
        "odds": req.odds,
        "stake": req.stake,
        "home_team": req.home_team,
        "away_team": req.away_team,
        "league": req.league,
        "country": req.country,
        "match_id": req.match_id,
        "kickoff_utc": req.kickoff_utc.isoformat() if req.kickoff_utc else None,
    }


def new_bet_id() -> str:
    return str(uuid.uuid4())


def dedup_key(match_id: str, canonical_market_key: Optional[str], canonical_side: Optional[str]) -> str:
    return f"{match_id}|{canonical_market_key or '?'}|{canonical_side or '?'}"
