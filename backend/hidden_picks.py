"""Platform-wide hidden picks (admin switchable, hidden by default).

A hidden pick is removed from every prediction feed, compiled slip,
automatic bet and accuracy figure.  Placed-bet records are never touched.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set

PICKS: Dict[str, str] = {
    "ht_under_05": "Half-Time Under 0.5",
    "ht_btts_yes": "Half-Time BTTS Yes",
    "ft_under_25": "Under 2.5 Goals",
}
COLLECTION = "hidden_picks_settings"
CACHE_TTL_S = 30

_state: Dict[str, Any] = {"hidden": set(PICKS), "loaded_at": 0.0}

_HT_RE = re.compile(r"\bht\b|half[\s-]?time|1st half|first half|\bfh\b")
_2H_RE = re.compile(r"2nd half|second half|\b2h\b")
_TEAM_RE = re.compile(r"\bhome\b|\baway\b|team total|\bteam\b")
_OTHER_STAT_RE = re.compile(r"corner|card|booking|shot|foul|offside|throw")


def classify(market: Any, pick: Any) -> Optional[str]:
    """Return the hidden-pick key this (market, pick) belongs to, or None."""
    mk = str(market or "").strip().lower().replace("_", " ")
    pk = str(pick or "").strip().lower()
    text = f"{mk} {pk}"
    if not text.strip() or _2H_RE.search(text) or _OTHER_STAT_RE.search(text):
        return None
    is_ht = bool(_HT_RE.search(text))
    is_btts = "btts" in mk or "both teams" in mk
    if is_ht and is_btts:
        side = pk or mk.rsplit(" ", 1)[-1]
        return "ht_btts_yes" if side.startswith("yes") else None
    if _TEAM_RE.search(mk) or _TEAM_RE.search(pk):
        return None
    # With no pick the side must be named in the market itself ("HT Under 0.5").
    side_text = pk or mk.replace("over/under", "").replace("o/u", "")
    if "under" not in side_text:
        return None
    if is_ht and ("0.5" in side_text or (pk in ("under", "under ht") and "0.5" in mk)):
        return "ht_under_05"
    if not is_ht and ("2.5" in side_text or (pk == "under" and "2.5" in mk)):
        return "ft_under_25"
    return None


def is_hidden(market: Any, pick: Any) -> bool:
    key = classify(market, pick)
    return bool(key and key in _state["hidden"])


def pick_fields(d: Dict[str, Any]) -> tuple:
    market = (d.get("market_type") or d.get("market_label") or d.get("market")
              or d.get("market_name") or d.get("market_key") or "")
    pick = d.get("prediction") or d.get("pick") or d.get("selection") or ""
    return market, pick


def is_hidden_row(d: Dict[str, Any]) -> bool:
    return isinstance(d, dict) and is_hidden(*pick_fields(d))


def drop_hidden(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [r for r in (rows or []) if not is_hidden_row(r)]


async def refresh(db, force: bool = False) -> Set[str]:
    now = time.time()
    if not force and now - _state["loaded_at"] < CACHE_TTL_S:
        return _state["hidden"]
    hidden = set(PICKS)
    try:
        async for d in getattr(db, COLLECTION).find({}, {"_id": 0, "key": 1, "hidden": 1}):
            if d.get("key") in PICKS and d.get("hidden") is False:
                hidden.discard(d["key"])
    except Exception:
        # Settings unreadable: keep the last known state (hidden by default).
        return _state["hidden"]
    _state["hidden"] = hidden
    _state["loaded_at"] = now
    return hidden


async def list_settings(db) -> List[Dict[str, Any]]:
    hidden = await refresh(db, force=True)
    return [{"key": k, "label": v, "hidden": k in hidden} for k, v in PICKS.items()]


async def set_hidden(db, key: str, hidden: bool, admin_email: Optional[str]) -> List[Dict[str, Any]]:
    if key not in PICKS:
        raise ValueError("unknown pick")
    await db[COLLECTION].update_one(
        {"key": key},
        {"$set": {"key": key, "hidden": bool(hidden), "updated_by": admin_email,
                  "updated_at": datetime.now(timezone.utc).isoformat()}},
        upsert=True,
    )
    return await list_settings(db)


# ── Response scrubbing ────────────────────────────────────────────────
_MARKET_KEYS = ("market_type", "market_label", "market", "market_name", "market_key")
_PICK_KEYS = ("prediction", "pick", "selection")
_BET_RECORD_KEYS = ("stake", "placed_at", "bet_id_betway", "betway_bet_id")


def _is_pick_dict(d: Dict[str, Any]) -> bool:
    # A pick row names a market; the side may sit in the pick field or in the label ("HT BTTS - Yes").
    return any(k in d for k in _MARKET_KEYS)


def scrub(obj: Any) -> Any:
    """Remove hidden picks from any nested JSON payload (bet records are left intact)."""
    if isinstance(obj, list):
        return [scrub(x) for x in obj if not (
            isinstance(x, dict) and _is_pick_dict(x) and not any(b in x for b in _BET_RECORD_KEYS)
            and is_hidden_row(x))]
    if not isinstance(obj, dict) or any(k in obj for k in _BET_RECORD_KEYS):
        return obj
    out = {}
    for k, v in obj.items():
        if isinstance(v, dict) and not any(b in v for b in _BET_RECORD_KEYS):
            if _is_pick_dict(v) and is_hidden_row(v):
                continue
            if not any(m in v for m in _MARKET_KEYS) and any(p in v for p in _PICK_KEYS) \
                    and is_hidden(k, v.get("prediction") or v.get("pick")):
                continue
        if isinstance(k, str) and isinstance(v, (dict, list)) and k not in _MARKET_KEYS and is_hidden(k, ""):
            continue
        out[k] = scrub(v)
    return out


def mongo_row_filter(prefix: str = "results.") -> Dict[str, Any]:
    """$match stage body that drops hidden rows after $unwind of results."""
    ors: List[Dict[str, Any]] = []
    h = _state["hidden"]
    mt, pr = f"{prefix}market_type", f"{prefix}prediction"
    if "ht_under_05" in h:
        ors.append({mt: {"$regex": r"^HT .*0\.5", "$options": "i"}, pr: {"$regex": r"^under", "$options": "i"}})
    if "ht_btts_yes" in h:
        ors.append({mt: {"$regex": r"^HT BTTS", "$options": "i"}, pr: {"$regex": r"^yes", "$options": "i"}})
    if "ft_under_25" in h:
        ors.append({mt: {"$regex": r"^Over/Under 2\.5", "$options": "i"}, pr: {"$regex": r"^under 2\.5", "$options": "i"}})
    return {"$nor": ors} if ors else {}
