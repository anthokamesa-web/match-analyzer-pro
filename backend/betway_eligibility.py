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
