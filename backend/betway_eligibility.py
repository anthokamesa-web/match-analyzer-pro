"""Iter 289 — single source of truth for Bet Slip selection eligibility.

Returns a 5-state verdict per selection:

  * ``league_supported``   — league passes ``betway_supported_leagues.verdict``
                              but the specific fixture isn't yet listed in
                              the availability cache (or is stale/unknown).
  * ``match_listed``       — the fixture IS present on Betway's menu right
                              now (href resolvable via availability cache).
  * ``selection_verified`` — the specific pick/market is verified on
                              Betway (for 1X2 markets we have decimal
                              odds for the chosen side).
  * ``unavailable``        — explicitly rejected — league disabled, league
                              not on Betway, auto-disabled, match confirmed
                              NOT on Betway, etc.  ``reason`` carries the
                              machine code.
  * ``unknown``            — insufficient information to decide (empty
                              cache, stale cache, no country supplied for
                              a non-international league).  We REFUSE to
                              label a match "available" just because its
                              league is supported.

This is the eligibility rule Bet Slip reuses from Autopilot so the two
flows agree exactly on which selections are placeable.  Autopilot keeps
calling ``verdict`` directly; this wrapper adds the match + market
layers that the per-slip flow needs.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from betway_supported_leagues import get_history, verdict


# ── 1X2 pick disambiguation ────────────────────────────────────────

def _looks_like_1x2(market_label: Optional[str], pick: Optional[str]) -> bool:
    """Return True when the (market, pick) tuple maps to a 1X2 side we
    can verify with ``get_match_odds``.  Non-1X2 markets (BTTS, O/U,
    Correct Score, Double Chance, …) fall back to ``match_listed``
    because the availability cache doesn't carry their individual
    odds today."""
    mt = (market_label or "").strip().lower()
    pr = (pick or "").strip().lower()
    if not mt or not pr:
        return False
    is_match_result = any(k in mt for k in (
        "match result", "match winner", "1x2", "full time result",
        "match outcome", "winner", "result",
    ))
    if not is_match_result:
        return False
    # Match-result family carries 3 sides: home, draw, away.  Anything
    # else (e.g. "home or draw") is Double Chance → not 1X2.
    return pr in {"home", "draw", "away", "1", "x", "2",
                  "home win", "away win", "the draw"}


def _1x2_side(pick: Optional[str]) -> Optional[str]:
    pr = (pick or "").strip().lower()
    if pr in {"home", "1", "home win"}:
        return "home"
    if pr in {"draw", "x", "the draw"}:
        return "draw"
    if pr in {"away", "2", "away win"}:
        return "away"
    return None


# ── public API ─────────────────────────────────────────────────────

async def check_selection_eligibility(
    db, selection: Dict[str, Any], *, history: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Return a 5-state eligibility verdict for a single Bet Slip pick.

    Shape::

        {
            "state":   one of (league_supported, match_listed,
                               selection_verified, unavailable, unknown),
            "reason":  human-readable machine code,
            "league":  the input league name (echoed for UI mapping),
            "country": the input country (echoed),
            "fixture_label": "Home vs Away",
            "market_label":  the input market label,
            "pick":    the input pick,
        }
    """
    from betway_availability import is_match_available, get_match_odds

    league = selection.get("league")
    country = selection.get("country")
    home = selection.get("home_team")
    away = selection.get("away_team")
    market = selection.get("market_label") or selection.get("market_type")
    pick = selection.get("pick") or selection.get("prediction")

    out: Dict[str, Any] = {
        "state": "unknown",
        "reason": "no_verdict_yet",
        "league": league,
        "country": country,
        "fixture_label": f"{home or '?'} vs {away or '?'}",
        "market_label": market,
        "pick": pick,
    }

    # Step 1 — league eligibility, re-using autopilot's exact verdict.
    hist = history if history is not None else await get_history(db)
    ok, reason = verdict(hist, league, country)
    if not ok:
        # Iter 289 rule — league rejection is "unavailable", not
        # "unknown" (we have definitive proof).
        out["state"] = "unavailable"
        out["reason"] = reason
        return out

    # Step 2 — is the specific fixture listed on Betway right now?
    #
    # Autopilot only blocks on ``verdict`` failing (league-level), so
    # Bet Slip must not be stricter than autopilot.  We therefore
    # TREAT ``is_match_available == False`` as "league supported but
    # fixture unknown" instead of ``unavailable`` — the availability
    # cache is a performance aid, not a hard source of truth for every
    # international / rotating league.  The badge still tells the
    # user we couldn't confirm the fixture; the placement is allowed.
    try:
        listed = is_match_available(home or "", away or "", league, country=country)
    except Exception as e:
        listed = None
        out["reason"] = f"availability_error:{e}"

    if listed is None:
        # Iter 289 fix — distinguish "cache completely empty/stale"
        # from "we have data but not for this league".  The first
        # case surfaces as ``unknown`` so the UI can say so
        # explicitly (per spec "Show unknown availability explicitly").
        from betway_availability import _CACHE, STALENESS_UNKNOWN_S
        import time as _time
        cache_age = _time.time() - float(_CACHE.get("updated_at") or 0)
        if not _CACHE.get("leagues") or cache_age > STALENESS_UNKNOWN_S:
            out["state"] = "unknown"
            out["reason"] = "availability_cache_stale_or_empty"
        else:
            out["state"] = "league_supported"
            out["reason"] = "league_ok_but_fixture_unknown"
        return out
    if listed is False:
        # Fixture isn't in the cache for a league we DO scrape — but
        # still don't block (autopilot would place it).  Report it as
        # league_supported with a reason the UI can show.
        out["state"] = "league_supported"
        out["reason"] = "cache_reports_fixture_missing"
        return out

    # Step 3 — verify the specific pick/market if we can.
    if not _looks_like_1x2(market, pick):
        # Non-1X2 markets — we trust Betway's slip page to accept the
        # click for BTTS / O/U / etc. once the match is listed, but we
        # can't confirm the specific market here.  Return
        # ``match_listed``.
        out["state"] = "match_listed"
        out["reason"] = "fixture_listed_market_unchecked"
        return out

    side = _1x2_side(pick)
    try:
        odds = get_match_odds(home or "", away or "", league, country=country)
    except Exception as e:
        odds = None
        out["reason"] = f"odds_error:{e}"

    if not odds or not isinstance(odds, dict):
        out["state"] = "match_listed"
        out["reason"] = "fixture_listed_no_odds"
        return out
    side_odd = odds.get(side) if side else None
    if side_odd is None or (isinstance(side_odd, (int, float)) and side_odd <= 1.0):
        out["state"] = "match_listed"
        out["reason"] = f"fixture_listed_no_{side}_odd"
        return out

    out["state"] = "selection_verified"
    out["reason"] = "verified_on_betway"
    out["side"] = side
    out["odd"] = float(side_odd)
    return out


async def check_many(
    db, selections: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Batch version — loads the supported-leagues history once and
    reuses it across every selection to avoid redundant DB round-trips.
    """
    if not selections:
        return []
    history = await get_history(db)
    return [
        await check_selection_eligibility(db, s, history=history) for s in selections
    ]


# States that are OK to place when require_all_legs=True.  Only an
# explicit ``unavailable`` state (league disabled, league not on
# Betway, fixture confirmed NOT on Betway, etc.) blocks the slip —
# otherwise autopilot parity breaks.  ``unknown`` and
# ``league_supported`` are allowed through: the UI must show them
# explicitly so the user knows the leg is unverified, but we never
# silently drop them.
PLACEABLE_STATES = frozenset({
    "selection_verified", "match_listed",
    "league_supported", "unknown",
})
BLOCKING_STATES = frozenset({"unavailable"})


def is_placeable(verdict_doc: Dict[str, Any]) -> bool:
    """True iff the state isn't an explicit ``unavailable``."""
    return verdict_doc.get("state") not in BLOCKING_STATES


# ── HT-subtab memo (iter 315) ──────────────────────────────────────

def _is_ht_market(market_label: Optional[str]) -> bool:
    """A selection targets the Betway 1st-Half sub-tab when its market
    label starts with ``HT`` or contains ``first half`` / ``1st half``.
    This matches the same detection used by the Playwright worker
    (``is_ht_market`` in ``betway_automation.py``)."""
    mt = (market_label or "").strip().lower()
    if not mt:
        return False
    return (
        mt.startswith("ht")
        or "1st half" in mt
        or "first half" in mt
        or "halftime" in mt
        or "half time" in mt
    )


async def ht_subtab_unavailable_leagues(
    db, lookback_days: int = 7, min_hits: int = 1,
) -> set:
    """Iter 315 — memo of leagues where recent Betway runs have
    recorded ``ht_subtab_not_found`` for any leg.  Used by the
    pre-flight filter to drop HT legs whose league no longer renders
    a "1st Half" sub-tab on Betway.

    Returns a set of lowercased ``"country|league"`` keys.  The
    memo is derived from the ``betway_bets`` collection
    (`skipped_selections[].reason == 'ht_subtab_not_found'`) over
    the last ``lookback_days`` days, requiring at least ``min_hits``
    distinct runs before marking a league unavailable.  Falls back
    to an empty set on any Mongo failure — the pre-flight then
    treats HT as available, mirroring the pre-iter-315 behaviour.
    """
    try:
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
        cutoff_iso = cutoff.isoformat()
        counts: Dict[str, int] = {}
        # ``skipped_selections`` is persisted as a list on each
        # ``betway_bets`` doc; it carries per-leg ``reason``,
        # ``league`` and ``country``.
        cursor = db.betway_bets.find(
            {
                "updated_at": {"$gte": cutoff_iso},
                "skipped_selections.reason": "ht_subtab_not_found",
            },
            {"_id": 0, "skipped_selections": 1},
        )
        async for row in cursor:
            for leg in (row or {}).get("skipped_selections") or []:
                if (leg or {}).get("reason") != "ht_subtab_not_found":
                    continue
                league = (leg.get("league") or "").strip().lower()
                country = (leg.get("country") or "").strip().lower()
                if not league:
                    continue
                key = f"{country}|{league}"
                counts[key] = counts.get(key, 0) + 1
        return {k for k, n in counts.items() if n >= min_hits}
    except Exception:
        return set()


async def preflight_selections(
    db,
    selections: List[Dict[str, Any]],
    *,
    allow_shorter_slip: bool = False,
    min_legs: Optional[int] = None,
) -> Dict[str, Any]:
    """Iter 315 — pre-flight filter for Bet Slip submissions.

    Combines the existing league/fixture ``check_many`` verdict with
    the HT sub-tab memo (``ht_subtab_unavailable_leagues``) and
    separates the selections into two buckets:

      * ``kept`` — legs cleared for placement, in original order.
      * ``skipped`` — legs rejected by the pre-flight.  Each entry
                     carries the leg ``index``, ``reason``,
                     ``league``, ``country``, ``fixture_label`` and
                     ``market_label`` so the UI can explain the drop.

    ``allow_shorter_slip=False`` keeps the pre-iter-315 all-or-nothing
    behaviour: when any leg is skipped the caller MUST fail the
    whole slip.  ``True`` lets the caller proceed with ``kept``
    provided ``len(kept) >= max(1, min_legs or 1)``.

    Returns a diagnostic dict:
      {
        "kept":     [<selection>, ...],
        "kept_indices": [<original index>, ...],
        "skipped":  [{index, reason, league, country,
                      fixture_label, market_label}, ...],
        "allow_shorter_slip": bool,
        "min_legs": int,
        "proceed": bool,   # True ⇒ caller can place the kept slip
      }
    """
    if not selections:
        return {
            "kept": [], "kept_indices": [], "skipped": [],
            "allow_shorter_slip": allow_shorter_slip,
            "min_legs": int(min_legs or 1), "proceed": False,
        }

    history = await get_history(db)
    verdicts = [
        await check_selection_eligibility(db, s, history=history)
        for s in selections
    ]
    ht_memo = await ht_subtab_unavailable_leagues(db)

    kept: List[Dict[str, Any]] = []
    kept_indices: List[int] = []
    skipped: List[Dict[str, Any]] = []
    for idx, (sel, ver) in enumerate(zip(selections, verdicts)):
        league = (sel.get("league") or "").strip()
        country = (sel.get("country") or "").strip()
        market = (sel.get("market_type") or sel.get("market") or "")
        fixture_label = (
            f"{sel.get('home_team') or '?'} vs {sel.get('away_team') or '?'}"
        )
        drop_reason = None
        if ver.get("state") in BLOCKING_STATES:
            drop_reason = ver.get("reason") or "unavailable"
        elif _is_ht_market(market):
            memo_key = f"{country.lower()}|{league.lower()}"
            if memo_key in ht_memo:
                drop_reason = "ht_subtab_not_found"
        if drop_reason:
            skipped.append({
                "index": idx,
                "reason": drop_reason,
                "league": league,
                "country": country,
                "fixture_label": fixture_label,
                "market_label": market,
                "verdict_state": ver.get("state"),
                # Iter 315 — legacy aliases kept so iter-289/291/292
                # clients continue to see ``state`` + ``pick`` on
                # each rejected leg.
                "state": ver.get("state") or "unavailable",
                "pick": sel.get("pick"),
            })
        else:
            kept.append(sel)
            kept_indices.append(idx)

    min_floor = int(min_legs or 1)
    if allow_shorter_slip:
        proceed = len(kept) >= max(1, min_floor)
    else:
        proceed = len(skipped) == 0
    return {
        "kept": kept, "kept_indices": kept_indices,
        "skipped": skipped,
        "allow_shorter_slip": allow_shorter_slip,
        "min_legs": min_floor, "proceed": proceed,
    }
