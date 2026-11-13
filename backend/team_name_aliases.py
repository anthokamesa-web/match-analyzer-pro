"""Shared ``team_name_aliases`` cache + helpers.

This module backs the Name-review feature: when Betway's event-card
finder can't locate a game whose team labels differ from what our
provider sends, the user confirms the correct Betway-side names and
we persist the pair in Mongo so both ``_team_in_text`` and the
event-card alias list used by the finder pick them up on the retry.

Design notes
~~~~~~~~~~~~
* Aliases are **shared across all users** (per the user's explicit
  decision on 2026-10-28): once admin A confirms "Al Shabab (SA)" is
  "Al-Shabab FC" on Betway, every account benefits on the next bet.
* The automation runs inside Playwright workers that don't carry the
  async Mongo client around.  We therefore maintain a short TTL
  in-memory cache populated via a lazy ``pymongo`` read from
  ``os.environ["MONGO_URL"]``.  Routes that *write* aliases call
  :func:`invalidate_cache` so the next automation tick re-reads.
"""
from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

ALIAS_COL = "team_name_aliases"
_CACHE_TTL_SEC = 60.0

_cache: Dict[str, Any] = {"loaded_at": 0.0, "by_our_norm": {}}
_pymongo_db = None


def _norm(s: str) -> str:
    """Match the normalisation used elsewhere: strip accents, lowercase,
    collapse non-alphanumerics to single spaces, strip edges."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


# ───────────── Candidate-name sanity (shared) ─────────────
#
# Used by:
#   * backend/betway_automation.py — filters `candidate_games` before
#     they land on the slip as Name-review options, so the live page's
#     scoreboard (scores, match clocks, LIVE/HT/FT, esoccer rows)
#     never gets offered as a "team name".
#   * backend/routes/autopilot_routes.py `resolve_name_review` —
#     refuses any `betway_name` that fails the same rules so a user
#     can't persist a bad alias into Mongo.
#
# One helper, one source of truth.
_CLOCK_RE = re.compile(r"^\d{1,3}['’:+]\s*(\d+)?$")  # 46', 90+2', 23:45
_SCORE_RE = re.compile(r"^\d+\s*[-:]\s*\d+$")          # 1-0, 2 : 1
_PURE_NUM_RE = re.compile(r"^[+\-]?\d+(?:\.\d+)?$")    # 0, 12, -3, 1.5
_LIVE_LABELS = {
    "live", "ht", "ft", "full time", "half time",
    "half-time", "full-time", "1h", "2h", "et", "pen", "pens",
    "aet", "finished", "postponed", "pos", "pp", "abandoned",
    "today", "tomorrow", "yesterday", "more bets",
}


def is_real_team_name(name: Optional[str]) -> bool:
    """Return True when ``name`` could plausibly be a football team.

    False for everything the Betway in-play page tends to leak when the
    bot lands on `/sports/live` by mistake — scores, match clocks
    (e.g. ``46'``), ``LIVE`` / ``HT`` / ``FT`` labels, esoccer rows
    (``Esoccer Battle…``) and bare numbers.  The rules intentionally
    sit alongside the alias cache so both the live-scrape path and the
    user-side resolve path reject identical garbage.
    """
    if not name:
        return False
    s = str(name).strip()
    if len(s) < 3:
        return False
    # Pure scores / numbers / clocks.
    if _PURE_NUM_RE.match(s) or _SCORE_RE.match(s) or _CLOCK_RE.match(s):
        return False
    # LIVE / HT / FT / "More Bets" markers.
    if s.lower() in _LIVE_LABELS:
        return False
    # esoccer rows (any form — virtual / battle / H2H / 10 mins play).
    if "esoccer" in s.lower():
        return False
    # Must contain at least 3 alphabetic chars somewhere.
    letters = sum(1 for c in s if c.isalpha())
    if letters < 3:
        return False
    return True


def _get_sync_db():
    global _pymongo_db
    if _pymongo_db is not None:
        return _pymongo_db
    url = os.environ.get("MONGO_URL")
    name = os.environ.get("DB_NAME")
    if not (url and name):
        return None
    try:
        from pymongo import MongoClient
        _pymongo_db = MongoClient(url, serverSelectionTimeoutMS=2000)[name]
        return _pymongo_db
    except Exception as e:
        logger.warning(f"team_name_aliases: pymongo init failed: {e}")
        return None


def _reload_sync() -> None:
    db = _get_sync_db()
    _cache["loaded_at"] = time.monotonic()
    if db is None:
        return
    try:
        by: Dict[str, str] = {}
        for d in db[ALIAS_COL].find({}, {"_id": 0, "our_name": 1, "betway_name": 1}):
            on = _norm(d.get("our_name") or "")
            bn = (d.get("betway_name") or "").strip()
            if on and bn:
                by[on] = bn
        _cache["by_our_norm"] = by
    except Exception as e:
        logger.warning(f"team_name_aliases: reload failed: {e}")


def _ensure_fresh() -> None:
    if time.monotonic() - _cache["loaded_at"] > _CACHE_TTL_SEC:
        _reload_sync()


def get_betway_alias(our_name: str) -> Optional[str]:
    """Return the Betway-side spelling for ``our_name`` (if any)."""
    _ensure_fresh()
    return _cache["by_our_norm"].get(_norm(our_name))


def invalidate_cache() -> None:
    """Force the next lookup to re-read from Mongo.  Called from the
    routes whenever an alias is created / updated / deleted."""
    _cache["loaded_at"] = 0.0


# ───────────── Async helpers (for FastAPI routes) ─────────────

async def list_aliases(db) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    cursor = db[ALIAS_COL].find({}, {"_id": 0}).sort("our_name_norm", 1)
    async for d in cursor:
        out.append(d)
    return out


async def upsert_alias(db, *, our_name: str, betway_name: str,
                        created_by: Optional[str] = None,
                        source: str = "user") -> Dict[str, Any]:
    our_name = (our_name or "").strip()
    betway_name = (betway_name or "").strip()
    if not our_name or not betway_name:
        raise ValueError("our_name and betway_name are required")
    now_iso = _now_iso()
    our_norm = _norm(our_name)
    existing = await db[ALIAS_COL].find_one({"our_name_norm": our_norm})
    if existing:
        update = {
            "our_name": our_name,
            "betway_name": betway_name,
            "updated_at": now_iso,
            "updated_by": created_by,
            "source": source,
        }
        await db[ALIAS_COL].update_one(
            {"our_name_norm": our_norm}, {"$set": update}
        )
        doc = {**existing, **update}
    else:
        import uuid
        doc = {
            "id": str(uuid.uuid4()),
            "our_name": our_name,
            "our_name_norm": our_norm,
            "betway_name": betway_name,
            "created_at": now_iso,
            "updated_at": now_iso,
            "created_by": created_by,
            "updated_by": created_by,
            "source": source,
        }
        await db[ALIAS_COL].insert_one(dict(doc))
    invalidate_cache()
    doc.pop("_id", None)
    return doc


async def delete_alias(db, alias_id: str) -> bool:
    res = await db[ALIAS_COL].delete_one({"id": alias_id})
    if res.deleted_count:
        invalidate_cache()
        return True
    return False


async def update_alias(db, alias_id: str, *, our_name: Optional[str] = None,
                        betway_name: Optional[str] = None,
                        updated_by: Optional[str] = None) -> Optional[Dict[str, Any]]:
    doc = await db[ALIAS_COL].find_one({"id": alias_id})
    if not doc:
        return None
    patch: Dict[str, Any] = {"updated_at": _now_iso(), "updated_by": updated_by}
    if our_name is not None:
        patch["our_name"] = our_name.strip()
        patch["our_name_norm"] = _norm(our_name)
    if betway_name is not None:
        patch["betway_name"] = betway_name.strip()
    await db[ALIAS_COL].update_one({"id": alias_id}, {"$set": patch})
    invalidate_cache()
    return {**doc, **patch, "_id": None}


def _now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()
