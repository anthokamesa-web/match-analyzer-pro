"""autopilot_learning.py — 2026-11 self-learning feedback loop.

A rolling-window aggregator that reads the user's OWN settled Autopilot
legs (``auto_parlay_slips`` + ``auto_bet_tickets``) and feeds its
findings back into ``rank_candidates`` and ``_run_parlay_tick`` so the
picker gradually prefers leagues / markets / odds-bands / confidence
buckets that have actually paid off for THIS user.

Boundaries (set by the ticket):
  * Does NOT mutate ``calibration.py`` or the placement-failure
    blacklists (``betway_supported_leagues``, ``daily_leg_blacklist``).
  * Does NOT override the user's explicit ``min_confidence`` / allowed
    markets / league filters — it only adds a soft rank nudge plus a
    hard veto for pairs below a 45%-hit-rate-over-20-legs floor.
  * Fully disable-able via the ``autopilot_learning_settings`` doc —
    when ``enabled=False`` every function here is a no-op.

Collections (all created lazily on first write):
  * ``autopilot_learning_stats``     — rolled-up per-dimension stats
  * ``autopilot_learning_exclusions`` — hard veto list (league, market)
  * ``autopilot_learning_tuning``    — per-bucket min-confidence floor
  * ``autopilot_learning_settings``  — ``{enabled: bool}`` + metadata
  * ``autopilot_learning_misses``    — miss-analyzer verdicts per leg

Wired from ``cron_jobs.py``:
  * ``autopilot-learning@every-30m``  → ``run_30m_rebuild``
  * ``autopilot-learning@23:45 UTC`` → ``run_nightly_rebuild``
"""
from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)


# ───────────────────────── Pure helpers ─────────────────────────

def confidence_bucket(conf: Optional[float]) -> str:
    """Bucket a 0-100 confidence into one of 4 audit-friendly bands.
    Values below 55 are grouped into ``lt_55`` so the learner can
    separately flag low-conf legs that only ever enter via overrides.
    """
    if conf is None:
        return "unknown"
    try:
        c = float(conf)
    except (TypeError, ValueError):
        return "unknown"
    if c < 55.0:
        return "lt_55"
    if c < 65.0:
        return "55_65"
    if c < 75.0:
        return "65_75"
    if c < 85.0:
        return "75_85"
    return "gte_85"


def odds_band(odds: Optional[float]) -> str:
    """Bucket decimal odds into 5 bands.  Matches the Betway slip's
    own quick filters so the learner surfaces familiar numbers."""
    if odds is None:
        return "unknown"
    try:
        o = float(odds)
    except (TypeError, ValueError):
        return "unknown"
    if o < 1.50:
        return "lt_150"
    if o < 2.00:
        return "150_200"
    if o < 3.00:
        return "200_300"
    if o < 5.00:
        return "300_500"
    return "gte_500"


def _norm_pick_side(pick: Optional[str], canonical_side: Optional[str]) -> str:
    """Prefer the engine's ``canonical_side`` (e.g. ``home``) when set;
    fall back to the UI ``pick`` string lowered + trimmed."""
    if canonical_side:
        return str(canonical_side).strip().lower() or "unknown"
    return (str(pick or "").strip().lower() or "unknown")


def _norm(s: Optional[str]) -> str:
    return (str(s or "").strip().lower())


def wilson_lower_bound(hits: int, legs: int, z: float = 1.96) -> float:
    """95%-CI Wilson lower bound on a proportion.  Returns 0 when
    ``legs`` is 0 — the picker never multiplies by this blindly; it
    only applies the nudge once ``legs >= min_samples``.
    """
    if legs <= 0:
        return 0.0
    p = hits / legs
    denom = 1.0 + (z * z) / legs
    centre = p + (z * z) / (2 * legs)
    adj = z * math.sqrt((p * (1 - p) / legs) + (z * z) / (4 * legs * legs))
    return max(0.0, min(1.0, (centre - adj) / denom))


# ───────────────────────── Leg normalization ────────────────────

@dataclass
class _SettledLeg:
    """Flat view of a single settled Autopilot leg — the only shape
    consumed by the aggregator.  Built by ``_extract_settled_legs``
    so the aggregator stays testable with pure inputs."""
    source: str          # "auto_parlay_slips" | "auto_bet_tickets"
    slip_id: str
    leg_index: int
    settled_at: datetime
    league: str
    country: str
    market_label: str
    pick_side: str
    odds: float
    confidence: Optional[float]
    outcome: str         # "win" | "loss" | "void"
    fixture_id: Optional[int] = None
    match_id: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


_WIN_TOKENS = {"win", "won", "hit", "settled_win", "cashed"}
_LOSS_TOKENS = {"loss", "lost", "miss", "settled_loss", "failed", "lose"}
_VOID_TOKENS = {"void", "push", "cancelled", "refund", "refunded"}


def _tokenize_outcome(leg: Dict[str, Any]) -> Optional[str]:
    """Pick the strongest settled signal on a leg; leg may carry both
    ``outcome`` (settlement) and ``tracker`` (live-score heuristic).
    ``outcome`` always wins if set."""
    for key in ("outcome", "settlement", "settled_outcome"):
        v = _norm(leg.get(key))
        if v in _WIN_TOKENS: return "win"
        if v in _LOSS_TOKENS: return "loss"
        if v in _VOID_TOKENS: return "void"
    tr = _norm(leg.get("tracker"))
    if tr in _WIN_TOKENS: return "win"
    if tr in _LOSS_TOKENS: return "loss"
    if tr in _VOID_TOKENS: return "void"
    return None


def _coerce_dt(v: Any) -> Optional[datetime]:
    if not v:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        s = str(v).replace("Z", "+00:00")
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def normalize_leg(
    slip: Dict[str, Any], leg: Dict[str, Any], *,
    source: str, leg_index: int,
) -> Optional[_SettledLeg]:
    """Return a ``_SettledLeg`` when the leg carries a usable outcome
    AND a non-null odds, else ``None``.  Pure — no DB access.
    """
    # 2026-11-II — never learn from legs that never made it onto a
    # real Betway bet (placement_failed, league_url_dead, etc.).
    if leg.get("failure_reason"):
        return None
    outcome = _tokenize_outcome(leg)
    if outcome is None or outcome == "void":
        return None   # void legs don't feed the learner
    try:
        odds = float(leg.get("placed_odds") or leg.get("odds") or 0.0)
    except (TypeError, ValueError):
        odds = 0.0
    if not (odds > 1.0) or odds != odds:   # reject NaN / <=1
        return None
    settled_at = (
        _coerce_dt(leg.get("settled_at"))
        or _coerce_dt(slip.get("settled_at"))
        or _coerce_dt(slip.get("updated_at"))
        or _coerce_dt(slip.get("placed_at"))
        or datetime.now(timezone.utc)
    )
    league = str(leg.get("league") or "").strip() or "Unknown League"
    country = str(leg.get("country") or "").strip() or ""
    market_label = str(
        leg.get("market_label") or leg.get("market_type") or leg.get("market_key") or ""
    ).strip() or "Unknown Market"
    pick_side = _norm_pick_side(leg.get("pick"), leg.get("canonical_side"))
    try:
        # 2026-11-II — Autopilot slip legs carry ``quantum_confidence``
        # (the Quantum Engine's calibrated 0-100 score); ``confidence``
        # is the Schedule-side display field.  Accept either so the
        # confidence buckets are never "unknown" on real slips.
        raw_conf = (leg.get("confidence")
                    if leg.get("confidence") is not None
                    else leg.get("quantum_confidence"))
        conf = float(raw_conf) if raw_conf is not None else None
    except (TypeError, ValueError):
        conf = None
    return _SettledLeg(
        source=source,
        slip_id=str(slip.get("id") or slip.get("_id") or ""),
        leg_index=leg_index,
        settled_at=settled_at,
        league=league,
        country=country,
        market_label=market_label,
        pick_side=pick_side,
        odds=odds,
        confidence=conf,
        outcome=outcome,
        fixture_id=(int(leg["fixture_id"]) if leg.get("fixture_id") is not None else None),
        match_id=(str(leg["match_id"]) if leg.get("match_id") else None),
        raw=dict(leg),
    )


# ───────────────────────── Aggregator (pure) ─────────────────────

def aggregate_stats(
    legs: Iterable[_SettledLeg],
) -> Dict[str, Dict[Tuple, Dict[str, Any]]]:
    """Group ``legs`` across the five dimensions.  Pure function —
    does no DB I/O so it's unit-testable with hand-built inputs.

    Returns a mapping from dimension name to
        ``{key_tuple: {legs, hits, hit_rate, wilson_lower, roi}}``.

    Dimensions:
        - ``league``:        (league, country)
        - ``market``:        (market_label,)
        - ``pick_side``:     (market_label, pick_side)
        - ``odds_band``:     (odds_band,)
        - ``conf_bucket``:   (conf_bucket,)
        - ``league_market``: (league, country, market_label) — the
                             pair the auto-exclusion rule operates on
    """
    buckets: Dict[str, Dict[Tuple, Dict[str, Any]]] = {
        "league": {}, "market": {}, "pick_side": {},
        "odds_band": {}, "conf_bucket": {}, "league_market": {},
    }

    def _tally(dim: str, key: Tuple, leg: _SettledLeg) -> None:
        row = buckets[dim].setdefault(key, {
            "legs": 0, "hits": 0,
            "profit": 0.0,   # +odds-1 per win, -1 per loss, 0 per void
        })
        row["legs"] += 1
        if leg.outcome == "win":
            row["hits"] += 1
            row["profit"] += (leg.odds - 1.0)
        elif leg.outcome == "loss":
            row["profit"] -= 1.0
        # void: do nothing (we already filtered them above)

    for leg in legs:
        ob = odds_band(leg.odds)
        cb = confidence_bucket(leg.confidence)
        _tally("league",         (leg.league, leg.country), leg)
        _tally("market",         (leg.market_label,), leg)
        _tally("pick_side",      (leg.market_label, leg.pick_side), leg)
        _tally("odds_band",      (ob,), leg)
        _tally("conf_bucket",    (cb,), leg)
        _tally("league_market",  (leg.league, leg.country, leg.market_label), leg)

    # Finalise rate + Wilson + ROI.
    for dim, rows in buckets.items():
        for key, row in rows.items():
            n = row["legs"]
            h = row["hits"]
            row["hit_rate"] = round(h / n, 4) if n else 0.0
            row["wilson_lower"] = round(wilson_lower_bound(h, n), 4)
            row["roi"] = round(row["profit"] / n, 4) if n else 0.0
            del row["profit"]
    return buckets


# ───────────────────── Score-adjust decision (pure) ──────────────

AUTO_EXCLUDE_MIN_LEGS = 20
AUTO_EXCLUDE_HIT_RATE = 0.45
MIN_SCORE_NUDGE_SAMPLES = 15
BUCKET_RAISE_MIN_LEGS = 20
BUCKET_HIT_RATE_FLOOR = 0.50   # below this we add +5pp to the bucket's floor
BUCKET_RAISE_POINTS = 5.0       # pp


@dataclass
class LearningState:
    """Snapshot consumed by ``rank_candidates`` / ``_run_parlay_tick``
    so a single tick does zero DB reads for the learner."""
    enabled: bool = True
    # Stats keyed by (league, country, market_label).  Values are the
    # ``league_market`` row shape from ``aggregate_stats``.
    pair_stats: Dict[Tuple[str, str, str], Dict[str, Any]] = field(default_factory=dict)
    # Hard exclusions — same key shape.
    excluded_pairs: Set[Tuple[str, str, str]] = field(default_factory=set)
    # Bucket tuning: (bucket) -> min_confidence_pp.  The picker
    # enforces ``cand.confidence >= floor`` on top of the user's
    # own ``min_confidence`` config.
    bucket_floor: Dict[str, float] = field(default_factory=dict)
    generated_at: Optional[datetime] = None

    def is_excluded(self, league: str, country: str, market_label: str) -> bool:
        return (
            _norm(league), _norm(country), _norm(market_label),
        ) in self.excluded_pairs

    def pair_lookup(self, league: str, country: str, market_label: str
                     ) -> Optional[Dict[str, Any]]:
        return self.pair_stats.get(
            (_norm(league), _norm(country), _norm(market_label))
        )

    def bucket_min_conf(self, conf: Optional[float]) -> float:
        return float(self.bucket_floor.get(confidence_bucket(conf), 0.0))


def adjust_candidate_score(
    base_score: float,
    *,
    league: str,
    country: str,
    market_label: str,
    confidence: Optional[float],
    state: LearningState,
    min_samples: int = MIN_SCORE_NUDGE_SAMPLES,
) -> Tuple[Optional[float], Dict[str, Any]]:
    """Return ``(new_score, meta)``.  When the candidate is excluded
    (hard veto) or fails the bucket's raised min-conf floor, returns
    ``(None, meta)`` so the caller drops it.

    Pure — no DB access.  Call sites are expected to tolerate a
    ``LearningState(enabled=False)`` snapshot as a full no-op.
    """
    meta: Dict[str, Any] = {"applied": False, "reason": None,
                             "samples": 0, "wilson_lower": None,
                             "multiplier": 1.0}
    if not state.enabled:
        return base_score, meta

    if state.is_excluded(league, country, market_label):
        meta["reason"] = "auto_excluded_pair"
        return None, meta

    floor = state.bucket_min_conf(confidence)
    if floor > 0 and (confidence is None or float(confidence) < floor):
        meta["reason"] = "below_bucket_min_confidence"
        meta["bucket_floor"] = floor
        return None, meta

    row = state.pair_lookup(league, country, market_label)
    if not row or int(row.get("legs") or 0) < min_samples:
        return base_score, meta

    # Wilson lower is on [0, 1].  Map to a multiplier in [0.7, 1.2]:
    #   wilson 0.25 (very poor)  → 0.70
    #   wilson 0.50 (median)     → 0.95
    #   wilson 0.60 (good)       → 1.05
    #   wilson 0.75+ (excellent) → 1.20
    # Clamp so a hot streak can't 10x a candidate.
    wl = float(row.get("wilson_lower") or 0.0)
    mult = max(0.70, min(1.20, 0.5 + wl))
    new_score = round(float(base_score) * mult, 4)
    meta.update({
        "applied": True,
        "samples": int(row.get("legs") or 0),
        "wilson_lower": wl,
        "multiplier": round(mult, 4),
        "hit_rate": row.get("hit_rate"),
        "roi": row.get("roi"),
    })
    return new_score, meta


def decide_auto_exclusions(
    pair_stats: Dict[Tuple, Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Emit the (league, country, market_label) tuples that cross the
    auto-exclusion threshold.  Pure; the rebuild job merges these
    into Mongo (preserving manual-restore flags).
    """
    out: List[Dict[str, Any]] = []
    for (league, country, market_label), row in pair_stats.items():
        legs = int(row.get("legs") or 0)
        hit_rate = float(row.get("hit_rate") or 0.0)
        if legs >= AUTO_EXCLUDE_MIN_LEGS and hit_rate < AUTO_EXCLUDE_HIT_RATE:
            out.append({
                "league": league,
                "country": country,
                "market_label": market_label,
                "legs": legs,
                "hit_rate": hit_rate,
                "wilson_lower": row.get("wilson_lower"),
                "roi": row.get("roi"),
                "reason": "auto_low_hit_rate",
            })
    return out


def decide_bucket_floors(
    bucket_stats: Dict[Tuple, Dict[str, Any]],
) -> Dict[str, float]:
    """For each confidence bucket where hit rate < 50% over ≥20 legs,
    raise the bucket's minimum confidence floor by 5 points.  Returns
    ``{bucket_name: new_floor_pp}``.
    """
    floors: Dict[str, float] = {}
    # Map a bucket name back to the bottom of its range so "add +5pp"
    # has a concrete meaning.
    bucket_mins = {"lt_55": 50.0, "55_65": 55.0, "65_75": 65.0,
                    "75_85": 75.0, "gte_85": 85.0, "unknown": 0.0}
    for (bucket,), row in bucket_stats.items():
        if bucket not in bucket_mins:
            continue
        legs = int(row.get("legs") or 0)
        hit_rate = float(row.get("hit_rate") or 0.0)
        if legs >= BUCKET_RAISE_MIN_LEGS and hit_rate < BUCKET_HIT_RATE_FLOOR:
            floors[bucket] = bucket_mins[bucket] + BUCKET_RAISE_POINTS
    return floors


# ───────────────────────── DB I/O ───────────────────────────────

_SETTINGS_ID = "singleton"
_STATE_CACHE: Dict[str, Any] = {"loaded_at": None, "state": None, "ttl_s": 120}


async def is_enabled(db) -> bool:
    doc = await db.autopilot_learning_settings.find_one(
        {"_id": _SETTINGS_ID}, {"_id": 0, "enabled": 1},
    )
    if not doc:
        return True   # default-on; the toggle endpoint can turn it off
    return bool(doc.get("enabled", True))


async def set_enabled(db, enabled: bool) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    await db.autopilot_learning_settings.update_one(
        {"_id": _SETTINGS_ID},
        {"$set": {"enabled": bool(enabled), "updated_at": now},
         "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    _STATE_CACHE["loaded_at"] = None   # bust cache
    return {"enabled": bool(enabled), "updated_at": now}


async def _extract_settled_legs(
    db, *, window_days: int,
    since: Optional[datetime] = None,
) -> List[_SettledLeg]:
    cutoff = since or (datetime.now(timezone.utc) - timedelta(days=window_days))
    cutoff_iso = cutoff.isoformat()
    out: List[_SettledLeg] = []

    # ── auto_parlay_slips ──
    # 2026-11-II — only learn from slips that were actually placed on
    # Betway.  Drafts, rejects, failures without a placed_at and
    # needs_review tickets never produced real settlement data.
    placed_states = ["placed", "settled", "won", "lost", "pushed", "void",
                      "cashed_out", "cashout"]
    cursor = db.auto_parlay_slips.find(
        {"updated_at": {"$gte": cutoff_iso},
         "placed_at": {"$ne": None},
         "state": {"$in": placed_states}},
        {"_id": 0, "id": 1, "legs": 1, "updated_at": 1, "placed_at": 1,
         "settled_at": 1, "state": 1},
    )
    async for slip in cursor:
        for i, leg in enumerate(slip.get("legs") or []):
            nl = normalize_leg(slip, leg, source="auto_parlay_slips",
                                 leg_index=i)
            if nl:
                out.append(nl)

    # ── auto_bet_tickets — single-leg tickets, settlement on the doc ──
    cursor = db.auto_bet_tickets.find(
        {"updated_at": {"$gte": cutoff_iso},
         "placed_at": {"$ne": None},
         "settlement": {"$exists": True, "$ne": None}},
        {"_id": 0, "id": 1, "request": 1, "canonical": 1, "settlement": 1,
         "updated_at": 1, "placed_at": 1, "odds": 1, "state": 1,
         "failure_reason": 1},
    )
    async for t in cursor:
        if t.get("failure_reason"):
            continue
        req = t.get("request") or {}
        can = t.get("canonical") or {}
        settlement = t.get("settlement") or {}
        synthetic_leg = {
            "league": req.get("league"),
            "country": req.get("country"),
            "market_label": can.get("market_label") or req.get("market"),
            "market_key": can.get("market_key"),
            "pick": can.get("pick") or req.get("pick"),
            "canonical_side": can.get("canonical_side"),
            "odds": t.get("odds") or can.get("odds"),
            "confidence": can.get("confidence")
                          or can.get("quantum_confidence"),
            "outcome": settlement.get("outcome"),
            "fixture_id": req.get("fixture_id"),
            "match_id": req.get("match_id"),
        }
        slip_shim = {"id": t.get("id"), "updated_at": t.get("updated_at"),
                      "placed_at": t.get("placed_at"),
                      "settled_at": settlement.get("settled_at")}
        nl = normalize_leg(slip_shim, synthetic_leg,
                            source="auto_bet_tickets", leg_index=0)
        if nl:
            out.append(nl)

    return out


async def rebuild_stats(db, *, window_days: int,
                         persist_outcomes: bool = True) -> Dict[str, Any]:
    """Core rebuild job — scan settled legs in the given window,
    aggregate, persist, and update auto-exclusions / bucket floors.

    Idempotent: wipes the previous ``window_days`` rows before
    reinserting the fresh set.  Manual exclusions
    (``restored=False``) are preserved across runs.

    When ``persist_outcomes`` is True (the default), we first run
    the leg settler so the aggregator sees the freshest
    hit/miss/void results.
    """
    settler_result: Dict[str, Any] = {}
    if persist_outcomes:
        try:
            from autopilot_leg_settler import persist_settled_outcomes
            settler_result = await persist_settled_outcomes(db, limit=500)
        except Exception as e:
            logger.exception(f"[autopilot-learning] settler failed: {e}")
            settler_result = {"ok": False, "error": str(e)[:200]}
    legs = await _extract_settled_legs(db, window_days=window_days)
    stats = aggregate_stats(legs)
    now_iso = datetime.now(timezone.utc).isoformat()
    # Per-rebuild batch id — readers filter on this so stale rows
    # from a previous aggregation stop influencing the picker
    # WITHOUT a hard delete.  Old rows stay in the collection for
    # audit; we just set ``is_stale=True`` on everything that wasn't
    # part of this batch.
    import uuid as _uuid
    batch_id = f"{window_days}d-{_uuid.uuid4().hex[:12]}"

    # Soft-mark every prior row for this window as stale.  The
    # upsert loop below immediately overwrites the rows that still
    # have evidence in this batch; anything left ``is_stale=True``
    # is ignored by ``get_learning_state`` / ``get_overview``.
    await db.autopilot_learning_stats.update_many(
        {"window_days": window_days, "is_stale": {"$ne": True}},
        {"$set": {"is_stale": True, "stale_at": now_iso}},
    )

    # Persist stats — one doc per (dimension, key, window_days),
    # upserted by a deterministic ``_id`` so the row updates in
    # place across rebuilds.
    def _row_id(dim: str, key: Tuple) -> str:
        parts = [dim, str(window_days)] + [_norm(x) for x in key]
        return "|".join(parts)

    docs_written = 0
    for dim, rows in stats.items():
        for key, row in rows.items():
            await db.autopilot_learning_stats.update_one(
                {"_id": _row_id(dim, key)},
                {"$set": {
                    "dimension": dim,
                    "key": list(key),
                    "window_days": window_days,
                    "legs": row["legs"],
                    "hits": row["hits"],
                    "hit_rate": row["hit_rate"],
                    "wilson_lower": row["wilson_lower"],
                    "roi": row["roi"],
                    "batch_id": batch_id,
                    "is_stale": False,
                    "stale_at": None,
                    "updated_at": now_iso,
                }, "$setOnInsert": {"created_at": now_iso}},
                upsert=True,
            )
            docs_written += 1

    # 30-day window is the one that drives auto-exclusions + floors.
    excl_new = 0
    floors_updated = 0
    if window_days == 30:
        candidates = decide_auto_exclusions(stats.get("league_market", {}))
        current_keys: Set[Tuple[str, str, str]] = set()
        for ex in candidates:
            key = (_norm(ex["league"]), _norm(ex["country"]),
                    _norm(ex["market_label"]))
            current_keys.add(key)
            # Preserve any manual restore — if a user restored the pair,
            # don't re-exclude it until a FRESH batch of poor legs comes in.
            existing = await db.autopilot_learning_exclusions.find_one(
                {"_id": f"{key[0]}|{key[1]}|{key[2]}"},
                {"_id": 0, "restored": 1, "restored_at": 1,
                  "legs_at_restore": 1},
            )
            if existing and existing.get("restored") \
                    and int(existing.get("legs_at_restore") or 0) >= ex["legs"]:
                continue
            await db.autopilot_learning_exclusions.update_one(
                {"_id": f"{key[0]}|{key[1]}|{key[2]}"},
                {"$set": {
                    "league": ex["league"], "country": ex["country"],
                    "market_label": ex["market_label"],
                    "legs": ex["legs"], "hit_rate": ex["hit_rate"],
                    "wilson_lower": ex["wilson_lower"], "roi": ex["roi"],
                    "reason": "auto_low_hit_rate",
                    "restored": False,
                    "updated_at": now_iso,
                }, "$setOnInsert": {"created_at": now_iso}},
                upsert=True,
            )
            excl_new += 1
        # Bucket-floor tuning.
        floors = decide_bucket_floors(stats.get("conf_bucket", {}))
        await db.autopilot_learning_tuning.update_one(
            {"_id": "bucket_floors"},
            {"$set": {"floors": floors, "updated_at": now_iso}},
            upsert=True,
        )
        floors_updated = len(floors)

    _STATE_CACHE["loaded_at"] = None   # bust the ``LearningState`` cache
    # Persist a tiny "state-of-the-world" marker so the UI can tell
    # the user WHEN the aggregator last ran (and WHAT it saw).
    try:
        await db.autopilot_learning_settings.update_one(
            {"_id": _SETTINGS_ID},
            {"$set": {
                f"last_rebuild_{window_days}d_at": now_iso,
                f"last_rebuild_{window_days}d_settled_legs": len(legs),
                "last_rebuild_at": now_iso,
                "updated_at": now_iso,
            }, "$setOnInsert": {"created_at": now_iso}},
            upsert=True,
        )
    except Exception as e:
        logger.warning(f"[autopilot-learning] marker write failed: {e}")
    return {
        "window_days": window_days,
        "settled_legs_scanned": len(legs),
        "stats_rows": docs_written,
        "batch_id": batch_id,
        "new_or_updated_exclusions": excl_new,
        "bucket_floors": floors_updated,
        "generated_at": now_iso,
        "settler": settler_result,
    }


async def restore_exclusion(db, pair_id: str) -> Dict[str, Any]:
    """Flip ``restored=True`` and record the sample size at restore
    time so the next rebuild doesn't instantly re-exclude it.
    """
    now = datetime.now(timezone.utc).isoformat()
    existing = await db.autopilot_learning_exclusions.find_one(
        {"_id": pair_id}, {"_id": 0, "legs": 1},
    )
    if not existing:
        return {"ok": False, "reason": "not_found"}
    await db.autopilot_learning_exclusions.update_one(
        {"_id": pair_id},
        {"$set": {"restored": True, "restored_at": now,
                   "legs_at_restore": int(existing.get("legs") or 0),
                   "updated_at": now}},
    )
    _STATE_CACHE["loaded_at"] = None
    return {"ok": True, "restored_at": now}


async def get_learning_state(db, *, force_reload: bool = False) -> LearningState:
    """Load (and cache for 2 min) the rank-time snapshot."""
    now = datetime.now(timezone.utc)
    if not force_reload and _STATE_CACHE.get("state") \
            and _STATE_CACHE.get("loaded_at") \
            and (now - _STATE_CACHE["loaded_at"]).total_seconds() \
            < _STATE_CACHE["ttl_s"]:
        return _STATE_CACHE["state"]

    enabled = await is_enabled(db)
    state = LearningState(enabled=enabled, generated_at=now)
    if not enabled:
        _STATE_CACHE["state"] = state
        _STATE_CACHE["loaded_at"] = now
        return state

    # pair_stats (30-day league_market)
    cursor = db.autopilot_learning_stats.find(
        {"window_days": 30, "dimension": "league_market",
         "is_stale": {"$ne": True}},
        {"_id": 0, "key": 1, "legs": 1, "hits": 1, "hit_rate": 1,
         "wilson_lower": 1, "roi": 1},
    )
    async for doc in cursor:
        key = tuple(_norm(x) for x in (doc.get("key") or []))
        if len(key) != 3:
            continue
        state.pair_stats[key] = {
            "legs": doc.get("legs"), "hits": doc.get("hits"),
            "hit_rate": doc.get("hit_rate"),
            "wilson_lower": doc.get("wilson_lower"),
            "roi": doc.get("roi"),
        }

    # Hard exclusions (non-restored only)
    cursor = db.autopilot_learning_exclusions.find(
        {"restored": {"$ne": True}},
        {"_id": 0, "league": 1, "country": 1, "market_label": 1},
    )
    async for doc in cursor:
        state.excluded_pairs.add((
            _norm(doc.get("league")),
            _norm(doc.get("country")),
            _norm(doc.get("market_label")),
        ))

    # Bucket floors
    tuning = await db.autopilot_learning_tuning.find_one(
        {"_id": "bucket_floors"}, {"_id": 0, "floors": 1},
    )
    if tuning and isinstance(tuning.get("floors"), dict):
        state.bucket_floor = {str(k): float(v) for k, v in tuning["floors"].items()}

    _STATE_CACHE["state"] = state
    _STATE_CACHE["loaded_at"] = now
    return state


# ───────────────────────── Miss reasoning ────────────────────────

_PLACED_SLIP_STATES = {
    "placed", "settled", "won", "lost", "pushed", "void",
    "cashed_out", "cashout",
}

# 2026-11-IV — ``analyze_miss`` pulls fixture data from Mongo across
# several collections and may call RAPIDAPI_KEY-backed season
# backfills.  Cap each call so one slow fixture can't block the
# whole 30-min cycle.
_ANALYZE_MISS_TIMEOUT_S = 60.0

# Permanent miss_reason written when the fixture simply can't be
# resolved via match_id → fixture_id.  Prevents the same leg from
# being retried every 30 min forever.
_MISS_REASON_FIXTURE_NOT_FOUND = "fixture_not_found"


async def _resolve_fixture_id(db, leg: Dict[str, Any]) -> Optional[int]:
    """Return a usable ``fixture_id`` for an Autopilot leg.

    Autopilot slip legs carry ``match_id`` (which is the
    ``matches.id`` string) plus ``kickoff_utc``, but no
    ``fixture_id`` of their own.  The miss analyzer keys on
    ``fixture_id`` (int), so we look it up on demand.
    """
    fid = leg.get("fixture_id")
    try:
        if fid is not None:
            return int(fid)
    except (TypeError, ValueError):
        pass
    match_id = leg.get("match_id") or leg.get("matches_id")
    if not match_id:
        return None
    try:
        m = await db.matches.find_one(
            {"id": match_id},
            {"_id": 0, "fixture_id": 1},
        )
    except Exception:
        return None
    if not m:
        return None
    try:
        return int(m.get("fixture_id")) if m.get("fixture_id") is not None else None
    except (TypeError, ValueError):
        return None


async def tag_recent_missed_legs(db, *, limit: int = 100,
                                   api_key: Optional[str] = None,
                                   ) -> Dict[str, Any]:
    """Run the existing ``miss_analyzer.analyze_miss`` against every
    missed Autopilot leg that doesn't have a ``miss_reason`` yet, and
    save the verdict on the leg.

    2026-11-IV hardening:
      * Only scans legs on actually-placed slips.
      * Skips legs that recorded a placement failure.
      * Resolves ``fixture_id`` from ``match_id`` when missing.
      * Falls back through ``kickoff_utc`` / ``kickoff_iso`` /
        ``kickoff``.
      * Falls back through ``confidence`` / ``quantum_confidence``.
      * Wraps each analyze_miss call in a 60-second timeout.
      * On ``None`` result, stamps ``miss_reason: fixture_not_found``
        with a timestamp so the leg isn't retried forever.
    """
    try:
        from miss_analyzer import analyze_miss
    except Exception as e:
        return {"ok": False, "reason": f"miss_analyzer_unavailable: {e}"}

    processed = 0
    tagged = 0
    fixture_not_found = 0
    timeouts = 0
    cursor = db.auto_parlay_slips.find(
        {
            # 2026-11-IV — only placed slips.  Draft / rejected
            # slips never produced a real loss worth analysing.
            "placed_at": {"$ne": None},
            "state": {"$in": list(_PLACED_SLIP_STATES)},
            "legs": {"$elemMatch":
                    {"outcome": {"$in": list(_LOSS_TOKENS)},
                     "miss_reason": {"$exists": False}}},
        },
        {"_id": 0, "id": 1, "legs": 1},
    ).limit(limit)
    async for slip in cursor:
        changed = False
        legs = slip.get("legs") or []
        for i, leg in enumerate(legs):
            if _tokenize_outcome(leg) != "loss":
                continue
            if leg.get("miss_reason"):
                continue
            # 2026-11-IV — a leg that never cleared placement isn't
            # a "miss" in the analytics sense; it never carried a
            # real stake.
            if leg.get("failure_reason"):
                continue
            processed += 1

            fixture_id = await _resolve_fixture_id(db, leg)
            kickoff = (leg.get("kickoff_utc")
                        or leg.get("kickoff_iso")
                        or leg.get("kickoff"))
            confidence = (leg.get("confidence")
                           if leg.get("confidence") is not None
                           else leg.get("quantum_confidence"))
            pick_shim = {
                "fixture_id": fixture_id,
                "kickoff": kickoff,
                "market_type": leg.get("market_label")
                    or leg.get("market_type"),
                "prediction": leg.get("pick"),
                "confidence": confidence,
                "league": leg.get("league"),
                "country": leg.get("country"),
            }

            dossier: Optional[Dict[str, Any]] = None
            try:
                dossier = await asyncio.wait_for(
                    analyze_miss(db, pick_shim, api_key=api_key),
                    timeout=_ANALYZE_MISS_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                timeouts += 1
                dossier = {"verdict": None,
                            "error": "analyzer_timeout"}
            except Exception as e:
                dossier = {"verdict": None,
                            "error": f"analyzer_crashed: {e}"[:160]}

            if dossier and (dossier.get("verdict")
                             or dossier.get("summary")
                             or dossier.get("tags")
                             or dossier.get("root_causes")):
                verdict = dossier.get("verdict") or dossier.get("summary")
                tags = dossier.get("tags") or dossier.get("root_causes") or []
                leg["miss_reason"] = (
                    str(verdict)[:220] if verdict else "analyzed_no_verdict"
                )
                leg["miss_tags"] = list(tags)[:5]
                leg["miss_reason_at"] = datetime.now(timezone.utc).isoformat()
                tagged += 1
                changed = True
            else:
                # analyze_miss returned None (fixture couldn't be
                # resolved) or returned an error envelope — persist
                # a permanent miss_reason so the next rebuild
                # doesn't try this leg again.
                leg["miss_reason"] = _MISS_REASON_FIXTURE_NOT_FOUND
                leg["miss_tags"] = []
                leg["miss_reason_at"] = datetime.now(timezone.utc).isoformat()
                if dossier and dossier.get("error"):
                    leg["miss_analyzer_error"] = str(dossier["error"])[:160]
                fixture_not_found += 1
                changed = True

        if changed and slip.get("id"):
            await db.auto_parlay_slips.update_one(
                {"id": slip["id"]},
                {"$set": {"legs": legs,
                           "miss_tagged_at": datetime.now(timezone.utc).isoformat()}},
            )
    return {
        "ok": True,
        "processed": processed,
        "tagged": tagged,
        "fixture_not_found": fixture_not_found,
        "timeouts": timeouts,
    }


# ───────────────────────── Admin overview ────────────────────────

async def get_overview(db, *, top_n: int = 10) -> Dict[str, Any]:
    """Shape the payload powering the Autopilot Learning panel.
    Falls back gracefully when no data is present yet."""
    enabled = await is_enabled(db)

    async def _top(dim: str, key_fields: int, sort_key: str,
                    reverse: bool, min_legs: int = 10):
        cursor = db.autopilot_learning_stats.find(
            {"dimension": dim, "window_days": 30,
              "legs": {"$gte": min_legs},
              "is_stale": {"$ne": True}},
            {"_id": 0, "key": 1, "legs": 1, "hits": 1,
              "hit_rate": 1, "wilson_lower": 1, "roi": 1},
        )
        rows = []
        async for d in cursor:
            rows.append(d)
        rows.sort(key=lambda r: (r.get(sort_key) or 0), reverse=reverse)
        return rows[:top_n]

    best_leagues = await _top("league", 2, "wilson_lower", True)
    worst_leagues = await _top("league", 2, "hit_rate", False)
    best_markets = await _top("market", 1, "wilson_lower", True)
    worst_markets = await _top("market", 1, "hit_rate", False)

    # Exclusions (non-restored + restored).
    exclusions: List[Dict[str, Any]] = []
    cursor = db.autopilot_learning_exclusions.find({}, {"_id": 1,
        "league": 1, "country": 1, "market_label": 1, "legs": 1,
        "hit_rate": 1, "wilson_lower": 1, "roi": 1, "reason": 1,
        "restored": 1, "restored_at": 1, "updated_at": 1,
        "created_at": 1,
    })
    async for d in cursor:
        exclusions.append({**d, "pair_id": d.pop("_id")})

    # Recent misses — last 30 tagged.
    recent_misses: List[Dict[str, Any]] = []
    cursor = db.auto_parlay_slips.find(
        {"legs.miss_reason": {"$exists": True}},
        {"_id": 0, "id": 1, "legs": 1, "miss_tagged_at": 1},
    ).sort("miss_tagged_at", -1).limit(30)
    async for s in cursor:
        for leg in s.get("legs") or []:
            if not leg.get("miss_reason"):
                continue
            recent_misses.append({
                "slip_id": s.get("id"),
                "league": leg.get("league"),
                "market": leg.get("market_label"),
                "pick": leg.get("pick"),
                "odds": leg.get("odds"),
                "miss_reason": leg.get("miss_reason"),
                "miss_tags": leg.get("miss_tags") or [],
                "tagged_at": leg.get("miss_reason_at"),
            })
            if len(recent_misses) >= 30:
                break

    # Bucket floors
    tuning = await db.autopilot_learning_tuning.find_one(
        {"_id": "bucket_floors"}, {"_id": 0, "floors": 1, "updated_at": 1},
    ) or {}

    # Status marker — "N settled legs · last rebuild <time>".  Written
    # at the end of every rebuild_stats pass so the UI never has to
    # guess.
    settings_doc = await db.autopilot_learning_settings.find_one(
        {"_id": _SETTINGS_ID},
        {"_id": 0, "last_rebuild_at": 1,
         "last_rebuild_30d_at": 1, "last_rebuild_30d_settled_legs": 1,
         "last_rebuild_90d_at": 1, "last_rebuild_90d_settled_legs": 1},
    ) or {}
    settled_legs_30d = int(settings_doc.get("last_rebuild_30d_settled_legs") or 0)
    last_rebuild_at = (settings_doc.get("last_rebuild_30d_at")
                       or settings_doc.get("last_rebuild_at"))

    # 2026-11-IV — empty-state progress: show the biggest sample
    # we've accumulated per dimension so the user can see the
    # learner working toward the auto-exclusion threshold instead
    # of staring at "Not enough data yet" indefinitely.
    progress = await _largest_sample_progress(db)

    return {
        "enabled": enabled,
        "settled_legs_30d": settled_legs_30d,
        "settled_legs_90d": int(
            settings_doc.get("last_rebuild_90d_settled_legs") or 0),
        "last_rebuild_at": last_rebuild_at,
        "last_rebuild_30d_at": settings_doc.get("last_rebuild_30d_at"),
        "last_rebuild_90d_at": settings_doc.get("last_rebuild_90d_at"),
        "best_leagues": best_leagues,
        "worst_leagues": worst_leagues,
        "best_markets": best_markets,
        "worst_markets": worst_markets,
        "exclusions": exclusions,
        "bucket_floors": tuning.get("floors") or {},
        "bucket_floors_updated_at": tuning.get("updated_at"),
        "recent_misses": recent_misses,
        "progress": progress,
    }


async def _largest_sample_progress(db) -> Dict[str, Any]:
    """Return the largest ``legs`` sample we've accumulated per
    dimension so the UI can render "largest pair: 14/20 legs".

    ``AUTO_EXCLUDE_MIN_LEGS`` is the goal for pair-level rows; the
    per-dimension top-row thresholds all live at 10 for display.
    """
    out: Dict[str, Any] = {
        "target_legs": AUTO_EXCLUDE_MIN_LEGS,
        "largest_pair": None,
        "largest_league": None,
        "largest_market": None,
    }
    try:
        async def _max(dim: str) -> Optional[Dict[str, Any]]:
            cursor = db.autopilot_learning_stats.find(
                {"dimension": dim, "window_days": 30,
                 "is_stale": {"$ne": True}},
                {"_id": 0, "key": 1, "legs": 1, "hits": 1,
                 "hit_rate": 1},
            ).sort("legs", -1).limit(1)
            async for d in cursor:
                return d
            return None
        pair = await _max("league_market")
        if pair:
            out["largest_pair"] = pair
        lg = await _max("league")
        if lg:
            out["largest_league"] = lg
        mk = await _max("market")
        if mk:
            out["largest_market"] = mk
    except Exception as e:
        logger.warning(f"[autopilot-learning] progress query failed: {e}")
    return out


# ───────────────────────── Cron entry points ─────────────────────

async def run_30m_rebuild(db) -> Dict[str, Any]:
    """Short-cadence rebuild: 30-day window only (the one that drives
    auto-exclusions and bucket-floor tuning).  Safe to run alongside
    user traffic — uses targeted queries and a wipe-before-insert
    strategy (no partial-update races).

    2026-11-IV — also runs ``tag_recent_missed_legs`` so the
    "Recent miss reasons" panel fills in between nightly cycles.
    """
    try:
        if not await is_enabled(db):
            return {"skipped": "disabled"}
        import os
        api_key = os.environ.get("RAPIDAPI_KEY")
        out = await rebuild_stats(db, window_days=30)
        try:
            miss = await tag_recent_missed_legs(db, limit=50,
                                                 api_key=api_key)
        except Exception as e:
            miss = {"ok": False, "error": str(e)[:200]}
        return {**out, "miss_tagging": miss}
    except Exception as e:
        logger.exception(f"[autopilot-learning] 30m rebuild failed: {e}")
        return {"error": str(e)[:200]}


async def run_nightly_rebuild(db, *, api_key: Optional[str] = None) -> Dict[str, Any]:
    """Deep rebuild: both 30d and 90d windows, plus miss-analyzer
    tagging of any newly-missed Autopilot legs.  Run at 23:45 UTC
    so the evening-settle job has completed first.
    """
    try:
        if not await is_enabled(db):
            return {"skipped": "disabled"}
        out30 = await rebuild_stats(db, window_days=30)
        out90 = await rebuild_stats(db, window_days=90)
        miss = await tag_recent_missed_legs(db, limit=200, api_key=api_key)
        return {"ok": True, "window_30d": out30,
                 "window_90d": out90, "miss_tagging": miss}
    except Exception as e:
        logger.exception(f"[autopilot-learning] nightly rebuild failed: {e}")
        return {"error": str(e)[:200]}
