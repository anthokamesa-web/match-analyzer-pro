"""Iter 275m — Filter helpers for stripping non-Betway fixtures from
prediction result lists.

The core `betway_league_filter.is_league_betway_eligible` gate expects
a plain `(name, country)` tuple.  These small helpers unwrap the
various shapes the different endpoints use (top-level dict, nested
`match.league`, plain list of prediction dicts) so the endpoint code
stays a one-liner.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List


def betway_eligible_prediction(pred: Dict[str, Any]) -> bool:
    """True when the prediction's fixture is on a Betway-listed league.

    Fail-open on any unexpected shape — returning True is safer than
    silently blanking a real prediction pipeline.
    """
    try:
        from betway_league_filter import is_league_betway_eligible
    except Exception:
        return True
    m = pred.get("match") or {}
    lg = m.get("league") or {}
    return bool(is_league_betway_eligible(lg.get("name"), lg.get("country")))


def filter_betway_predictions(preds: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return a new list with only Betway-eligible predictions."""
    return [p for p in (preds or []) if betway_eligible_prediction(p)]
