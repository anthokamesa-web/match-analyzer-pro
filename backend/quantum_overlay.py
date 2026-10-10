"""Iter 85 — Quantum overlay.

Merges Quantum engine predictions on top of the Classic engine's
prediction cache so every downstream consumer (Top20 Elite, Top20
Master, Easy Wins, Schedule, HomePage carousels, Match Details
dossier, Daily Double, etc.) reads Quantum's picks as the source of
truth — while Classic keeps running in parallel for the side-by-side
comparison view.

Design goals
------------
* Zero write-path duplication.  Downstream compilers already read
  `db.prediction_cache`; we only touch that one collection.
* Respect `headline_routing`.  For every market type, use the
  configured engine's pick.  When routing says "quantum" and quantum
  has a pick for that market on that fixture, quantum wins.
* Additive.  Markets Quantum publishes but Classic doesn't (e.g.
  Over/Under 1.5, Asian Handicap, Over/Under 3.5, Goal Before 15',
  HT O/U 1.5) appear in the dossier automatically.
* Non-destructive.  The original classic pick is preserved on the
  merged market as `classic_alt` so the compare view keeps working
  and QA can inspect drift.
* Cheap.  Reads `db.quantum_predictions` once per compile via one
  `find({fixture_id: {$in: [...]}}, {_id: 0, fixture_id, markets})`.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("quantum_overlay")


# Small alias map so classic's "1X2 Match Result" merges with
# quantum's "1X2" (both point at the same canonical market_type).
_MARKET_ALIAS: Dict[str, str] = {
    "1X2 Match Result": "1X2",
}


def _canonical(mt: Optional[str]) -> str:
    if not mt:
        return ""
    return _MARKET_ALIAS.get(mt, mt)


def _routing_for(mt: str, routing: Dict[str, str]) -> str:
    return (routing.get(mt) or routing.get(_canonical(mt)) or routing.get("default") or "classic").lower()


def _clone_market_from_quantum(qm: Dict[str, Any], classic_alt: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Return a dossier-shaped market dict sourced from a quantum pick."""
    merged = {
        "market_type": _canonical(qm.get("market_type")),
        "prediction": qm.get("prediction"),
        "confidence": qm.get("confidence"),
        "raw_confidence": qm.get("raw_confidence"),
        "risk_level": qm.get("risk_level") or "",
        "rationale": qm.get("rationale") or "",
        "odds": qm.get("odds"),
        "bookmaker": qm.get("bookmaker"),
        "_engine": "quantum",
        "_engine_version": qm.get("_engine_version"),
    }
    if classic_alt is not None:
        merged["classic_alt"] = {
            "prediction": classic_alt.get("prediction"),
            "confidence": classic_alt.get("confidence"),
            "risk_level": classic_alt.get("risk_level"),
        }
    return merged


def _stamp_engine_on_classic(cm: Dict[str, Any]) -> Dict[str, Any]:
    """Ensure every kept-classic pick advertises its source engine so
    the UI can badge it correctly."""
    if "_engine" not in cm:
        cm["_engine"] = "classic"
    return cm


def merge_quantum_into_predictions(
    predictions: List[Dict[str, Any]],
    quantum_by_fid: Dict[int, Dict[str, Any]],
    headline_routing: Dict[str, str],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Merge quantum picks into each prediction's `top_predictions`
    list according to `headline_routing`.

    Returns `(merged_predictions, stats)` where `stats` reports:
      * fixtures_merged      → how many fixtures had a quantum pick applied
      * markets_replaced     → per-market replacement count
      * markets_added        → per-market fresh-add count (classic didn't have it)
      * markets_kept_classic → per-market kept-classic count (routing == classic)
    """
    stats = {
        "fixtures_merged": 0,
        "fixtures_touched": 0,
        "markets_replaced": {},
        "markets_added": {},
        "markets_kept_classic": {},
    }

    def _bump(bucket: str, mt: str) -> None:
        stats[bucket][mt] = (stats[bucket].get(mt) or 0) + 1

    out: List[Dict[str, Any]] = []
    for p in predictions:
        fid = (p.get("match") or {}).get("fixture_id") or (p.get("match") or {}).get("id") or p.get("fixture_id")
        if fid is None:
            out.append(p)
            continue
        stats["fixtures_touched"] += 1

        classic_markets = p.get("top_predictions") or p.get("markets") or []
        # Iter 85 — Index classic by canonical market_type so alias
        # collisions (e.g. "1X2 Match Result" ↔ "1X2") merge into one.
        classic_by_ct: Dict[str, Dict[str, Any]] = {}
        for cm in classic_markets:
            ct = _canonical(cm.get("market_type"))
            if ct and ct not in classic_by_ct:
                classic_by_ct[ct] = cm

        q_doc = quantum_by_fid.get(int(fid)) if isinstance(fid, (int, str)) else None
        try:
            fid_int = int(fid)
        except (TypeError, ValueError):
            fid_int = None
        if fid_int is not None:
            q_doc = quantum_by_fid.get(fid_int) or q_doc

        if not q_doc:
            # No quantum coverage — leave classic picks alone but stamp
            # them so the UI knows they came from Classic.
            p = dict(p)
            p["top_predictions"] = [_stamp_engine_on_classic(dict(cm)) for cm in classic_markets]
            out.append(p)
            continue

        stats["fixtures_merged"] += 1
        quantum_markets = q_doc.get("markets") or []
        quantum_by_ct: Dict[str, Dict[str, Any]] = {}
        for qm in quantum_markets:
            ct = _canonical(qm.get("market_type"))
            if ct and ct not in quantum_by_ct:
                quantum_by_ct[ct] = qm

        merged_markets: List[Dict[str, Any]] = []
        emitted: set = set()

        # Walk the union of canonical market types, preserving classic
        # ordering first (for stable dossier layout) then appending
        # quantum-only ones at the bottom.
        for ct in list(classic_by_ct.keys()) + [ct for ct in quantum_by_ct if ct not in classic_by_ct]:
            if ct in emitted:
                continue
            emitted.add(ct)
            cm = classic_by_ct.get(ct)
            qm = quantum_by_ct.get(ct)
            route = _routing_for(ct, headline_routing)

            if route == "quantum" and qm:
                merged_markets.append(_clone_market_from_quantum(qm, classic_alt=cm))
                if cm is not None:
                    _bump("markets_replaced", ct)
                else:
                    _bump("markets_added", ct)
            elif route == "best" and cm and qm:
                # Highest confidence wins; loser recorded as alt.
                c_conf = float(cm.get("confidence") or 0)
                q_conf = float(qm.get("confidence") or 0)
                if q_conf >= c_conf:
                    merged_markets.append(_clone_market_from_quantum(qm, classic_alt=cm))
                    _bump("markets_replaced", ct)
                else:
                    kept = _stamp_engine_on_classic(dict(cm))
                    kept["quantum_alt"] = {
                        "prediction": qm.get("prediction"),
                        "confidence": qm.get("confidence"),
                        "risk_level": qm.get("risk_level"),
                    }
                    merged_markets.append(kept)
                    _bump("markets_kept_classic", ct)
            elif cm:
                # route == "classic" or unknown, or quantum missing → keep classic.
                merged_markets.append(_stamp_engine_on_classic(dict(cm)))
                _bump("markets_kept_classic", ct)
            elif qm:
                # Only quantum has this market; add it unconditionally so
                # dossier surfaces coverage classic doesn't have.
                merged_markets.append(_clone_market_from_quantum(qm))
                _bump("markets_added", ct)

        p = dict(p)
        p["top_predictions"] = merged_markets
        # Iter 85 — expose the meta so the UI can badge which engine
        # each fixture leans on.
        p["_engine_overlay"] = {
            "quantum_meta": q_doc.get("meta"),
            "quantum_generated_at": q_doc.get("generated_at"),
            "quantum_markets_count": len(quantum_by_ct),
            "classic_markets_count": len(classic_by_ct),
        }
        out.append(p)

    return out, stats


async def load_quantum_index(db, fixture_ids: Iterable[int]) -> Dict[int, Dict[str, Any]]:
    """Batch-load the latest quantum prediction per fixture id.

    We rely on the natural insertion order of quantum_predictions
    (generated_at ascending as fixtures are analysed).  For a single
    fixture the latest quantum row is what we want; use `$group` to
    pick the last-generated per fid in one round-trip.
    """
    fids = [int(f) for f in fixture_ids if f is not None]
    if not fids:
        return {}
    pipe = [
        {"$match": {"fixture_id": {"$in": fids}}},
        {"$sort": {"generated_at": 1}},
        {"$group": {
            "_id": "$fixture_id",
            "doc": {"$last": "$$ROOT"},
        }},
    ]
    out: Dict[int, Dict[str, Any]] = {}
    async for row in db.quantum_predictions.aggregate(pipe):
        d = row.get("doc") or {}
        d.pop("_id", None)
        out[int(row["_id"])] = d
    return out


async def apply_quantum_overlay(db, predictions: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Convenience wrapper — pulls routing config + quantum index and
    calls `merge_quantum_into_predictions`.

    Safe on empty inputs and degrades gracefully if quantum has no
    data for any fixture (returns the classic list untouched but with
    engine badges stamped)."""
    if not predictions:
        return predictions, {"fixtures_merged": 0}
    try:
        from quantum_engine.engine_config import get_engine_config
        cfg = await get_engine_config(db)
        routing = cfg.get("headline_routing") or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[quantum_overlay] engine_config unavailable: %s", e)
        routing = {"default": "classic"}

    fids: List[int] = []
    for p in predictions:
        fid = (p.get("match") or {}).get("fixture_id") or (p.get("match") or {}).get("id") or p.get("fixture_id")
        try:
            fids.append(int(fid))
        except (TypeError, ValueError):
            continue

    try:
        idx = await load_quantum_index(db, fids)
    except Exception as e:  # noqa: BLE001
        logger.warning("[quantum_overlay] quantum index load failed: %s", e)
        idx = {}

    merged, stats = merge_quantum_into_predictions(predictions, idx, routing)
    logger.info(
        "[quantum_overlay] merged %d/%d fixtures — replaced=%s added=%s",
        stats["fixtures_merged"], stats["fixtures_touched"],
        stats["markets_replaced"], stats["markets_added"],
    )
    return merged, stats


async def overlay_quantum_on_markets_map(
    db, preds_by_fid: Dict[int, List[Dict[str, Any]]]
) -> Dict[int, List[Dict[str, Any]]]:
    """Iter 85c — Flat variant of the overlay for endpoints that
    already have a `{fixture_id: [markets, …]}` map (e.g.
    /api/schedule/day which reads `db.predictions` directly instead
    of going through `db.prediction_cache`).

    Returns a new map with the same shape.  Each market list gets
    the same treatment as `merge_quantum_into_predictions`:
      * Every market is stamped with `_engine`.
      * Markets where routing says "quantum" are replaced by quantum's
        pick (with `classic_alt` for the compare view).
      * Quantum-only markets are appended.
      * Classic-only markets survive.
    """
    if not preds_by_fid:
        return preds_by_fid
    try:
        from quantum_engine.engine_config import get_engine_config
        cfg = await get_engine_config(db)
        routing = cfg.get("headline_routing") or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[quantum_overlay] engine_config unavailable: %s", e)
        routing = {"default": "classic"}

    fids = [int(f) for f in preds_by_fid.keys() if f is not None]
    try:
        q_idx = await load_quantum_index(db, fids)
    except Exception as e:  # noqa: BLE001
        logger.warning("[quantum_overlay] quantum index load failed: %s", e)
        q_idx = {}

    # Wrap each list into a prediction-shaped dict, run the merger,
    # unpack.  Keeps the merge logic in ONE place.
    fake_preds = [{"fixture_id": fid, "top_predictions": markets or []}
                  for fid, markets in preds_by_fid.items()]
    merged, _stats = merge_quantum_into_predictions(fake_preds, q_idx, routing)
    out: Dict[int, List[Dict[str, Any]]] = {}
    for p in merged:
        try:
            fid = int(p.get("fixture_id"))
        except (TypeError, ValueError):
            continue
        out[fid] = p.get("top_predictions") or []
    return out
