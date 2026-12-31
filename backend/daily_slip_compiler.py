"""
Daily curated betslip compiler.

Two slips per day:

- **Morning slip** (`daily-{date}`) — built at 06:00 UTC, 20 legs spanning
  the full day's slate.  This is the headline curated combinaison.
- **Evening bonus slip** (`evening-{date}`) — built at 16:00 UTC, 10 legs
  drawn ONLY from fixtures that kick off after 16:00 UTC (late European
  evenings + South-American late kickoffs).  Catches high-confidence
  late-additions to the cache (UCL, Copa, Liga MX, MLS) that the morning
  compile missed.

Both slips:
- Block Corners and Cards markets (un-gradable — would inflate VOIDs).
- Honour per-market caps to keep diversity (DNB / DC can't monopolise).
- Persisted to `db.daily_slips` (same collection, distinct slip_ids).

Public API:
- `build_daily_slip_for_date(db, date, slot)` — (re)compile.
- `get_daily_slip(db, date, slot)` — read with auto-compile-on-miss.
- `list_daily_slips(db, days)` — history feed (returns BOTH slots per day).
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional
from hidden_picks import is_hidden, refresh as refresh_hidden

logger = logging.getLogger(__name__)

DAILY_SLIP_LEGS = 20            # morning slate size
EVENING_SLIP_LEGS = 10          # smaller, focused late-window slate
SMART_SLIP_LEGS = 5             # Iter 130 — premium 5-leg slip with strict admission rules
EVENING_CUTOFF_HOUR_UTC = 16    # only kickoffs >= this hour go into evening slip
MIN_CONFIDENCE = 60.0           # legacy hard cut — kept for downstream call-sites
ABSOLUTE_FLOOR = 50.0           # Iter 109 — anything below 50% (coin-flip) is junk; everything above goes into the candidate pool
MIN_LEGS_BEFORE_RELAX = 5       # If after gating we have fewer than this, drop the floor

# Markets we never want in the user-facing slip.
#  - Corners / Cards: un-gradable (no API-Sports stats on free plan), creates VOIDs.
#  - 1X2 / HT Result / Asian Handicap / Over/Under 2.5: chronic underperformers
#    in our 30-day rolling backtest (28-38% hit rate, far below the platform avg
#    of 58.5%).  Iter 130 blocks them from slip-leg candidacy entirely so the
#    slip-win probability isn't dragged down by markets that are basically noise.
MARKET_BLOCKLIST = {
    "Corners",
    "Cards",
    "1X2 Match Result",
    "HT Result",
    "Asian Handicap",
    "Over/Under 2.5",
}

# Iter 145u → 145w — Country / federation blocklist.  Default seed is
# read at module load, then `get_country_blocklist(db)` reconciles
# with `db.admin_settings.country_blocklist` so admins can ban/unban
# federations from `/admin/health` without code edits.
DEFAULT_COUNTRY_BLOCKLIST = {
    "russia",
}
COUNTRY_BLOCKLIST = set(DEFAULT_COUNTRY_BLOCKLIST)  # legacy alias used by tests / direct importers


async def get_country_blocklist(db) -> set:
    """Return the current admin-managed country blocklist (lowercased).

    Falls back to `DEFAULT_COUNTRY_BLOCKLIST` if the settings doc has
    never been seeded.  Idempotent — never mutates the DB.
    """
    try:
        doc = await db.admin_settings.find_one(
            {"key": "country_blocklist"}, {"_id": 0, "value": 1},
        )
    except Exception:
        return set(DEFAULT_COUNTRY_BLOCKLIST)
    if not doc or not isinstance(doc.get("value"), list):
        return set(DEFAULT_COUNTRY_BLOCKLIST)
    return {str(c).strip().lower() for c in doc["value"] if str(c).strip()}

# Iter 130 — Tightened admission rule.  A candidate's (league, market)
# pair must have at least this 30-day hit rate AND this many samples to
# survive the priority gate.  Below this we drop the leg even if its
# raw confidence looks high (it's miscalibrated for this league).
SMART_LEAGUE_MARKET_FLOOR_PCT = 60.0
SMART_LEAGUE_MARKET_MIN_SAMPLES = 30

# Per-slot confidence floor.  The smart slot is significantly tighter
# than the headline morning/evening slots so users get a high-hit-rate
# accumulator alongside the big-multiplier showcase slips.
PER_SLOT_MIN_CONFIDENCE: Dict[str, float] = {
    "morning": 60.0,
    "evening": 60.0,
    "smart":   72.0,
}

# Per-market caps — keeps the slip diverse so DNB / Double Chance can't
# monopolise every slot.  Sums to >= DAILY_SLIP_LEGS so the slip can
# always fill even if a couple of markets are dry.
MARKET_CAPS: Dict[str, int] = {
    "Draw No Bet (DNB)":         5,
    "Double Chance":             5,
    "Over/Under 2.5":            4,
    "Both Teams to Score (BTTS)": 4,
    "HT Both Teams to Score (BTTS)": 3,
    "HT Over/Under 0.5":         4,
    "Correct Score":             1,
    "Forebet • Match Result":    1,
    "Forebet • Goals Total":     1,
}
# Markets we always TRY to include at least one of (when a candidate
# meets the MIN_CONFIDENCE bar).  Drives diversity even if their best
# pick has slightly lower confidence than the 20th DNB pick.
ENSURE_PRESENT: List[str] = [
    "Both Teams to Score (BTTS)",
    "HT Both Teams to Score (BTTS)",
    "HT Over/Under 0.5",
    "Over/Under 2.5",
]


def _slip_id(date_str: str, slot: str = "morning") -> str:
    """Slip-id prefixes:
      - morning → `daily-` (legacy back-compat)
      - evening → `evening-`
      - smart   → `smart-`  (Iter 130 — premium 5-leg conservative slip)
    """
    if slot == "evening":
        return f"evening-{date_str}"
    if slot == "smart":
        return f"smart-{date_str}"
    return f"daily-{date_str}"


def _compute_combined_odds(legs: List[Dict[str, Any]]) -> float:
    """Multiply each leg's implied odds (1/p) and round to 2dp."""
    o = 1.0
    for leg in legs:
        c = max(0.01, min(0.99, float(leg.get("confidence", 50)) / 100))
        o *= 1.0 / c
    return round(o, 2)


def _compute_slip_win_probability_pct(legs: List[Dict[str, Any]]) -> float:
    """Iter 130 — Probability that EVERY leg hits (true accumulator math).
    Returns a percentage in [0, 100].  For a 6-leg slip at 75% each:
    0.75^6 = 17.8%.  For a 20-leg slip at 73% each: 0.13%.
    Treats VOID-eligible markets the same as a hit (≈1.0 multiplier)
    because they refund stake on the accumulator."""
    if not legs:
        return 0.0
    p = 1.0
    for leg in legs:
        c = max(0.01, min(0.99, float(leg.get("confidence", 50)) / 100))
        p *= c
    return round(p * 100, 2)


def _is_evening_kickoff(kickoff_iso: Optional[str], date_str: str) -> bool:
    """True if kickoff is on/after EVENING_CUTOFF_HOUR_UTC on the target date,
    OR any time on the next day (covers late South-American kickoffs)."""
    if not kickoff_iso:
        return False
    try:
        ko = datetime.fromisoformat(str(kickoff_iso).replace("Z", "+00:00"))
    except Exception:
        return False
    target_date = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    cutoff = target_date.replace(hour=EVENING_CUTOFF_HOUR_UTC)
    next_day_end = target_date + timedelta(days=1, hours=6)  # cap so we don't pull deep into next afternoon
    return cutoff <= ko <= next_day_end


async def _collect_candidate_picks(
    db, date_str: str, slot: str = "morning"
) -> List[Dict[str, Any]]:
    """
    Pull every market from today's prediction cache(s) and flatten them
    into a candidate list.  When `slot=='evening'`, restrict to fixtures
    whose kickoff is >= 16:00 UTC on `date_str`.

    Iter 109 — the legacy filter rejected anything under MIN_CONFIDENCE
    here, which silently zero'd the candidate pool on lower-volatility
    days.  We now keep ALL chips above 50% (any pick at coin-flip or
    worse is genuinely useless) and let the adaptive-floor gate
    downstream relax dynamically when the pool is thin.
    """
    await refresh_hidden(db)
    cache_keys = [
        f"predictions_today_{date_str}",
        f"predictions_tomorrow_{date_str}",
    ]
    candidates: List[Dict[str, Any]] = []
    # Iter 145w — Load blocklist once per compile (admin-editable in
    # /admin/health → /api/admin/country-blocklist).
    country_blocklist = await get_country_blocklist(db)

    for ck in cache_keys:
        doc = await db.prediction_cache.find_one({"cache_key": ck}, {"_id": 0, "predictions": 1})
        if not doc:
            continue
        for entry in doc.get("predictions") or []:
            match = entry.get("match") or {}
            fid = match.get("fixture_id") or match.get("id")
            if not fid:
                continue
            kickoff = match.get("date")
            if slot == "evening" and not _is_evening_kickoff(kickoff, date_str):
                continue
            # Iter 145u + 145w — Country-level blocklist.  Russia is
            # excluded by default and admins can manage the full set
            # from the /admin/health page.
            league = match.get("league") or {}
            country_name = (league.get("country") or "").strip().lower()
            if country_name in country_blocklist:
                continue
            # Iter 275d — Betway-only league gate (same rule that
            # Schedule x5 / Top20 / EasyWin apply).  All curated slips
            # (Morning 20-leg / Evening Bonus / Smart 5-Leg) must be
            # placeable on Betway.  Runs BEFORE any admission / scoring
            # step so prediction logic is untouched.
            try:
                from betway_league_filter import is_league_betway_eligible
                if not is_league_betway_eligible(
                    league.get("name"), league.get("country"),
                ):
                    continue
            except Exception:
                pass
            for mk in entry.get("top_predictions") or []:
                mt = mk.get("market_type") or ""
                if mt in MARKET_BLOCKLIST or is_hidden(mt, mk.get("prediction")):
                    continue
                conf = float(mk.get("confidence") or 0)
                # Iter 109 — collect any pick above the absolute floor;
                # the slip-learning + adaptive layers downstream prune
                # further with full context.
                if conf < ABSOLUTE_FLOOR:
                    continue
                candidates.append({
                    "fixture_id": fid,
                    "home_team": (match.get("home_team") or {}).get("name"),
                    "away_team": (match.get("away_team") or {}).get("name"),
                    "league": (match.get("league") or {}).get("name"),
                    "league_id": (match.get("league") or {}).get("id"),
                    "country": (match.get("league") or {}).get("country"),
                    "kickoff": kickoff,
                    "market_type": mt,
                    "prediction": mk.get("prediction"),
                    "confidence": conf,
                    "risk_level": mk.get("risk_level"),
                    "rationale": mk.get("rationale"),
                    "odds": mk.get("odds"),
                })
    return candidates


def _select_top_n(candidates: List[Dict[str, Any]], n: int) -> List[Dict[str, Any]]:
    """
    Pick top-N legs honouring:
      - max 1 leg per fixture
      - per-market caps (MARKET_CAPS)
      - guarantee at least one leg per ENSURE_PRESENT market (when available)
      - sort by selection score within each constraint

    Iter 111 — Ranking now uses `selection_score` (raw confidence
    blended with the historical hit rate of this (league, market) pair
    from `db.market_calibration`) rather than raw confidence alone, so
    leagues' best-performing markets float to the top.  Falls back to
    raw confidence when `selection_score` is missing (back-compat).
    """
    def _rank(c: Dict[str, Any]) -> float:
        return -float(c.get("selection_score", c.get("confidence", 0)))
    candidates.sort(key=_rank)
    chosen: List[Dict[str, Any]] = []
    seen_fids: set = set()
    market_count: Dict[str, int] = {}

    def _can_add(c: Dict[str, Any], strict_caps: bool) -> bool:
        if c["fixture_id"] in seen_fids:
            return False
        mt = c.get("market_type") or "_"
        if strict_caps:
            cap = MARKET_CAPS.get(mt, 2)  # unknown markets default to cap 2
            if market_count.get(mt, 0) >= cap:
                return False
        return True

    def _add(c: Dict[str, Any]):
        chosen.append(c)
        seen_fids.add(c["fixture_id"])
        mt = c.get("market_type") or "_"
        market_count[mt] = market_count.get(mt, 0) + 1

    # Pass 1: guarantee one of each ENSURE_PRESENT market.
    for mt in ENSURE_PRESENT:
        for c in candidates:
            if c.get("market_type") != mt:
                continue
            if _can_add(c, strict_caps=True):
                _add(c)
                break
            if len(chosen) >= n:
                break
        if len(chosen) >= n:
            break

    # Pass 2: top-by-confidence honouring per-market caps.
    if len(chosen) < n:
        for c in candidates:
            if len(chosen) >= n:
                break
            if _can_add(c, strict_caps=True):
                _add(c)

    # Pass 3: relax caps to fill any remaining slots.
    if len(chosen) < n:
        for c in candidates:
            if len(chosen) >= n:
                break
            if _can_add(c, strict_caps=False):
                _add(c)

    return chosen


async def _apply_smart_signals(db, candidates: List[Dict[str, Any]]) -> None:
    """In-place adjust each candidate's confidence using xG trajectory
    (Due/Lucky) + lineup alerts (Star Player Out).

    Cheap-but-effective: we group candidates by fixture so each fixture
    only triggers the API calls once per compile — typically 20-40
    distinct fixtures across the 20-leg slip.
    """
    if not candidates:
        return
    import os
    api_key = os.environ.get("RAPIDAPI_KEY", "")
    if not api_key:
        return
    try:
        from xg_trajectory import get_match_trajectory_signals
        from lineup_monitor import get_lineup_alerts
    except Exception:
        return

    # Group by fixture so we fetch signals once per fixture.
    by_fid: Dict[int, List[Dict[str, Any]]] = {}
    for c in candidates:
        fid = c.get("fixture_id")
        if fid:
            by_fid.setdefault(int(fid), []).append(c)

    # Cache home/away ids per fixture from db.matches (one query for all).
    fids = list(by_fid.keys())
    teams_by_fid: Dict[int, Dict[str, Any]] = {}
    cur = db.matches.find(
        {"fixture_id": {"$in": fids}},
        {
            "_id": 0,
            "fixture_id": 1,
            "home_team.id": 1, "home_team.name": 1,
            "away_team.id": 1, "away_team.name": 1,
        },
    )
    async for m in cur:
        teams_by_fid[int(m["fixture_id"])] = m

    for fid, leg_group in by_fid.items():
        meta = teams_by_fid.get(fid) or {}
        home_id = (meta.get("home_team") or {}).get("id")
        away_id = (meta.get("away_team") or {}).get("id")
        home_name = (meta.get("home_team") or {}).get("name") or ""
        away_name = (meta.get("away_team") or {}).get("name") or ""
        if not (home_id and away_id):
            continue

        # 1. xG trajectory.
        try:
            sig = await get_match_trajectory_signals(db, api_key, home_id, away_id)
        except Exception:
            sig = {"home": None, "away": None}
        h_sig = (sig.get("home") or {}).get("signal")
        a_sig = (sig.get("away") or {}).get("signal")

        # 2. Lineup alerts.
        try:
            alerts = await get_lineup_alerts(db, api_key, fid, home_id, away_id)
        except Exception:
            alerts = []
        affected_sides = {a.get("team_side") for a in (alerts or [])}
        home_lineup = "home" in affected_sides
        away_lineup = "away" in affected_sides

        for leg in leg_group:
            mt = leg.get("market_type") or ""
            ptxt = (leg.get("prediction") or "").lower()
            old = float(leg.get("confidence") or 50)
            delta = 0.0
            tags = []

            is_goals = ("Over/Under" in mt or "BTTS" in mt or "Both Teams to Score" in mt or "HT O/U" in mt)
            is_result = any(k in mt for k in ("1X2", "Result", "Double Chance", "Draw No Bet", "DNB", "Asian Handicap"))
            favours_home = (home_name and home_name in (leg.get("prediction") or "")) or "home win" in ptxt or "home or" in ptxt or ptxt.startswith("home ")
            favours_away = (away_name and away_name in (leg.get("prediction") or "")) or "away win" in ptxt or "away or" in ptxt or ptxt.startswith("away ")

            # xG: DUE → +Over/BTTS, LUCKY → −Win-side
            any_due = h_sig == "DUE" or a_sig == "DUE"
            if any_due and is_goals and ("over" in ptxt or "yes" in ptxt):
                delta += 4.0
                tags.append("🎯 Due")
            if h_sig == "LUCKY" and is_result and favours_home:
                delta -= 4.0
                tags.append("🎲 Lucky")
            if a_sig == "LUCKY" and is_result and favours_away:
                delta -= 4.0
                tags.append("🎲 Lucky")

            # Lineup: star out → fade affected side, boost opp DC
            if is_result and home_lineup and favours_home:
                delta -= 5.0
                tags.append("🚨 Lineup")
            if is_result and away_lineup and favours_away:
                delta -= 5.0
                tags.append("🚨 Lineup")
            if (home_lineup or away_lineup) and "Over/Under 2.5" in mt and "over" in ptxt:
                delta -= 3.0
                tags.append("🚨 Lineup")

            if delta == 0:
                continue
            new = max(20.0, min(98.0, old + delta))
            if abs(new - old) < 0.5:
                continue
            leg["confidence"] = round(new, 1)
            leg["smart_signal_tags"] = tags
            r = leg.get("rationale") or ""
            sign = "↑" if delta > 0 else "↓"
            note = f" · {' '.join(tags)} {sign}{abs(round(delta, 1))}pp"
            if "🎯" not in r and "🎲" not in r and "🚨" not in r:
                leg["rationale"] = (r + note).strip(" ·")


async def build_daily_slip_for_date(
    db,
    date_str: Optional[str] = None,
    slot: str = "morning",
) -> Dict[str, Any]:
    """
    Compile (or recompile) the daily curated slip for the given date+slot.
    Returns the persisted slip document.

    `slot`:
      - `"morning"` → 20 legs, all-day window.  Default.
      - `"evening"` → 10 legs, kickoff >= 16:00 UTC.
      - `"smart"`   → 5 legs, strict (conf>=72% + league-market hit-rate
                      gate).  Iter 130 — runs alongside the morning slip
                      to give users a high-probability accumulator.
    """
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if slot not in ("morning", "evening", "smart"):
        slot = "morning"

    target_legs = {
        "morning": DAILY_SLIP_LEGS,
        "evening": EVENING_SLIP_LEGS,
        "smart":   SMART_SLIP_LEGS,
    }[slot]

    # Smart slip pulls from the FULL day's slate (not the late window),
    # just like morning does.  The conservativeness comes from the
    # tighter admission rules, not the kickoff window.
    candidate_slot = "evening" if slot == "evening" else "morning"
    candidates = await _collect_candidate_picks(db, date_str, slot=candidate_slot)

    # === Iter 86 — Slip-learning gate, with Iter 109 floor relaxation ===
    # Build admit rules from past slip outcomes and an adaptive
    # confidence floor.  Rejects candidates whose (market, league,
    # trust-bucket) signature has under-performed in past slips, and
    # raises the floor when recent slip hit-rate is low.
    #
    # Iter 109 — when the gate produces fewer than MIN_LEGS_BEFORE_RELAX
    # admitted candidates, we step the floor down 5% at a time (5
    # attempts) so the user always gets a slip, even on quiet days.
    try:
        from slip_learning import (
            build_slip_admit_rules,
            is_safe_for_slip,
            compute_adaptive_floor,
        )
        rules = await build_slip_admit_rules(db)
        adaptive_floor = await compute_adaptive_floor(db)
        all_candidates = list(candidates)
        before = len(all_candidates)
        admitted: List[Dict[str, Any]] = []

        for relax_step in range(6):  # try at most 6 floors: floor, -5, -10, ..., -25
            floor = max(ABSOLUTE_FLOOR, adaptive_floor - relax_step * 5)
            admitted = [
                c for c in all_candidates
                if float(c.get("confidence") or 0) >= floor
                and is_safe_for_slip(rules, c.get("market_type"), c.get("league"), c.get("confidence", 0))
            ]
            if len(admitted) >= MIN_LEGS_BEFORE_RELAX:
                if relax_step > 0:
                    logger.info(
                        f"[slip-learning] {date_str} ({slot}): floor relaxed "
                        f"to {floor}% (step {relax_step}) to fill thin pool"
                    )
                    adaptive_floor = floor
                break

        candidates = admitted
        logger.info(
            f"[slip-learning] {date_str} ({slot}): admitted "
            f"{len(candidates)}/{before} candidates "
            f"(floor={adaptive_floor}%, rules={len(rules)})"
        )
    except Exception as e:
        logger.warning(f"[slip-learning] gate skipped: {e}")
        adaptive_floor = MIN_CONFIDENCE
        rules = {}

    # === Iter 76 — xG trajectory + lineup alerts boost/fade ===
    # Re-rank candidates by adjusting each candidate's confidence based
    # on per-team xG trajectory (Due/Lucky) and per-fixture lineup
    # alerts (Star Player Out).  We do this BEFORE _select_top_n so
    # adjusted confidences flow into the cap-aware selector.
    await _apply_smart_signals(db, candidates)

    # === Iter 111 — Per-league best-market prioritisation ===
    # Annotate every candidate with a `selection_score` that blends raw
    # confidence with the historical hit rate of this (league, market)
    # pair in `db.market_calibration`.  Markets that have been
    # high-performing in this specific league float to the top of the
    # ranking, low-performing markets sink — exactly matching the user
    # spec "best prediction market of that league based on accuracy
    # data we already have".  Best-effort; failures fall back to raw
    # confidence so the slip is never blocked.
    try:
        from slip_market_priority import build_priority_table, score_candidate
        priority_table = await build_priority_table(db)
        league_market_priority_used = bool(priority_table)
        for c in candidates:
            s = score_candidate(
                priority_table,
                c.get("league"),
                c.get("market_type"),
                float(c.get("confidence") or 0),
                league_id=c.get("league_id"),
            )
            c["selection_score"] = s["score"]
            c["league_edge"] = s["league_edge"]
            c["league_samples"] = s["samples"]
            c["score_shift"] = s["shift"]
    except Exception as e:
        logger.warning(f"[slip-priority] market priority step skipped: {e}")
        league_market_priority_used = False
        for c in candidates:
            c.setdefault("selection_score", float(c.get("confidence") or 0))

    # === Iter 130 — Smart-slot strict admission gate ===
    # On the smart slot ONLY we additionally require:
    #   1. Per-leg confidence ≥ 72%
    #   2. The (league, market) pair has historical hit rate ≥ 60%
    #      with at least 30 prior samples (uses slip_market_priority data
    #      via `league_edge`+`league_samples` already attached above).
    # If <5 legs pass we relax the league-market gate (keep the confidence
    # gate) to ensure the slip still publishes on quiet days.
    #
    # Phase A2 — percentage/fraction unit fix.  ``league_edge`` is
    # produced by ``slip_market_priority.score_candidate`` which stores
    # hit rates in **percentage points** (0–100 scale, not 0–1).  The
    # earlier code divided the floor by 100 and compared a percentage
    # value against a fraction, so a 45% edge trivially passed a
    # "60% threshold".  Compare percentage-vs-percentage explicitly.
    # Phase C5 — defaults (overridden inside the smart-slot block when
    # we actually computed them) so the slip doc can reference them
    # unconditionally without raising UnboundLocalError on non-smart slots.
    smart_publish_mode = "strict"
    smart_relaxed_filters: List[str] = []
    if slot == "smart":
        strict_floor = PER_SLOT_MIN_CONFIDENCE.get("smart", 72.0)
        hit_rate_floor_pct = float(SMART_LEAGUE_MARKET_FLOOR_PCT)  # percentage points
        def _passes_smart_gate(c: Dict[str, Any]) -> bool:
            if float(c.get("confidence") or 0) < strict_floor:
                return False
            edge_pct = c.get("league_edge")   # percentage-points (0-100)
            samples = int(c.get("league_samples") or 0)
            if edge_pct is None or samples < SMART_LEAGUE_MARKET_MIN_SAMPLES:
                # No reliable history — disallow.  We'd rather skip than
                # take a wild guess on the smart slot.
                return False
            return float(edge_pct) >= hit_rate_floor_pct
        strict = [c for c in candidates if _passes_smart_gate(c)]
        # Phase C5 — record whether we had to relax any filter, and which
        # one.  The default MUST be strict; relaxation is a last-resort
        # fallback that keeps the slip publishing on quiet days but
        # MUST be surfaced to the operator so trust in historical floors
        # is never silently eroded.
        if len(strict) >= target_legs:
            candidates = strict
            logger.info(
                f"[smart-slip] {date_str}: strict gate kept {len(strict)} candidates "
                f"(conf >= {strict_floor}%, league-market hit rate >= "
                f"{SMART_LEAGUE_MARKET_FLOOR_PCT}%, samples >= {SMART_LEAGUE_MARKET_MIN_SAMPLES})"
            )
        else:
            relaxed = [
                c for c in candidates
                if float(c.get("confidence") or 0) >= strict_floor
            ]
            candidates = relaxed
            smart_publish_mode = "relaxed"
            smart_relaxed_filters = [
                f"league_market_hit_rate_floor_{SMART_LEAGUE_MARKET_FLOOR_PCT}pct",
                f"league_market_min_samples_{SMART_LEAGUE_MARKET_MIN_SAMPLES}",
            ]
            logger.warning(
                f"[smart-slip] {date_str}: RELAXED publish — "
                f"league-market gate dropped ({len(strict)} strict "
                f"< {target_legs} target) → kept {len(relaxed)} legs by "
                f"confidence floor only.  Filters relaxed: "
                f"{smart_relaxed_filters}"
            )

    legs = _select_top_n(candidates, target_legs)

    # Per-market breakdown so the UI / API consumers can see the mix.
    market_mix: Dict[str, int] = {}
    for leg in legs:
        mt = leg.get("market_type") or "_"
        market_mix[mt] = market_mix.get(mt, 0) + 1

    slip = {
        "slip_id": _slip_id(date_str, slot),
        "slot": slot,
        "date": date_str,
        "scope": "platform",
        "compiled_at": datetime.now(timezone.utc).isoformat(),
        "legs_count": len(legs),
        "legs": legs,
        "market_mix": market_mix,
        "combined_odds": _compute_combined_odds(legs),
        # Iter 130 — Transparent win probability so the UI can show
        # "Slip-win chance: X%" instead of just the multiplier.
        "slip_win_probability_pct": _compute_slip_win_probability_pct(legs),
        "min_leg_confidence": min((leg["confidence"] for leg in legs), default=None),
        "max_leg_confidence": max((leg["confidence"] for leg in legs), default=None),
        "avg_leg_confidence": (
            round(sum(leg["confidence"] for leg in legs) / len(legs), 1) if legs else None
        ),
        "status": "OPEN",
        # Iter 86 — slip-learning telemetry
        "adaptive_floor": adaptive_floor,
        "learning_rules_count": len(rules),
        # Iter 111 — market-priority telemetry: flags whether the league
        # × market accuracy data was consulted when ranking legs.
        "league_market_priority": league_market_priority_used,
        # Phase C5 — audit which filters (if any) were relaxed to let
        # this slip publish.  Smart-slot slips only; non-smart slots
        # keep both fields at their defaults.
        "publish_mode": smart_publish_mode,
        "relaxed_filters": smart_relaxed_filters,
    }

    # Iter 122 — Never persist a 0-leg slip. If the candidate pool is
    # empty (e.g., it's late evening and only finished matches remain),
    # leave nothing in `daily_slips` so the frontend's EveningPlaceholder
    # can show an honest "no bonus tonight" message instead of an
    # empty/misleading card. The next cron tick will retry.
    if not legs:
        logger.info(
            f"[daily-slip] {date_str} ({slot}): 0 legs after filtering — skipping persistence"
        )
        # Clean up any pre-existing empty doc with this slip_id so the UI
        # doesn't keep rendering a stale 0-leg card.
        await db.daily_slips.delete_one({"slip_id": _slip_id(date_str, slot), "legs_count": 0})
        return slip

    await db.daily_slips.update_one(
        {"slip_id": slip["slip_id"]},
        {"$set": slip},
        upsert=True,
    )
    logger.info(
        f"[daily-slip] {date_str} ({slot}): compiled {len(legs)} legs, "
        f"avg conf {slip['avg_leg_confidence']}%, combined odds @{slip['combined_odds']}"
    )
    return slip


async def get_daily_slip(
    db, date_str: Optional[str] = None, slot: str = "morning"
) -> Optional[Dict[str, Any]]:
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if slot not in ("morning", "evening", "smart"):
        slot = "morning"
    doc = await db.daily_slips.find_one({"slip_id": _slip_id(date_str, slot)}, {"_id": 0})
    if not doc:
        # Auto-compile on miss.  For the evening slot, only auto-compile
        # if we're already past the cutoff hour — otherwise return None
        # so the UI can hide the "Tonight's bonus" card pre-16:00 UTC.
        if slot == "evening":
            now = datetime.now(timezone.utc)
            today_str = now.strftime("%Y-%m-%d")
            if date_str == today_str and now.hour < EVENING_CUTOFF_HOUR_UTC:
                return None
        return await build_daily_slip_for_date(db, date_str, slot=slot)
    return doc


async def list_daily_slips(db, days: int = 30) -> List[Dict[str, Any]]:
    """
    Return last `days` daily slips, newest first.  Includes morning,
    evening AND smart slips.  Within a single day, morning sorts before
    evening sorts before smart (alphabetical by slot key).
    """
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    cursor = db.daily_slips.find(
        {"date": {"$gte": cutoff}},
        {"_id": 0},
    ).sort([("date", -1), ("slot", 1)]).limit((days + 5) * 3)
    return await cursor.to_list((days + 5) * 3)
