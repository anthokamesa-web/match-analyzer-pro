"""Iter 209c — Quarantine the fabricated-era settled cohort and rebuild
calibration + accuracy summary from clean data.

INVESTIGATION RESULT (from Iter 209b script):
  9,963 settled losses (and 14,673 settled hits) on the 6 fabrication-
  affected markets were generated BEFORE the Iter 207 / 207b cutoff at
  2026-06-19 02:25:32 UTC, when fake form / 64% BTTS / extended-markets
  baselines were stripped out of the engine.  Across ALL markets, 15,732
  misses pre-cutoff = 96% of the platform's all-time losses, and these
  are the rows currently driving the calibration table.

WHAT THIS SCRIPT DOES:
  1. Builds fixture_id -> earliest generated_at index from `predictions`
     and `quantum_predictions` collections.
  2. Moves every settled doc in `prediction_results` whose source
     fixture was generated BEFORE the cutoff (or has no matching
     generation log — conservatively treated as fabricated since we
     can't prove otherwise) into `prediction_results_quarantined`.
  3. Same for `quantum_prediction_results` -> `quantum_prediction_results_quarantined`.
  4. Rebuilds `db.market_calibration` + `db.team_market_calibration`
     from the now-clean Classic corpus.
  5. Rebuilds `db.quantum_market_calibration` + team table from the
     now-clean Quantum corpus.
  6. Rebuilds `db.accuracy_summary` from clean Classic data.
  7. Reports before/after numbers per market.

REVERSIBLE: Quarantined docs are moved (not deleted).  Restore via:
  db.prediction_results.insert_many(
      list(db.prediction_results_quarantined.find({})))

NOT A NEW FEATURE — strictly a data-hygiene + rebuild operation.
"""
import asyncio
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, "/app/backend")

from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")


# Cutoff derived from `git log` on deep_analyzer.py, multi_source_consensus.py,
# extended_markets.py, prediction_math.py — Iter 207b shipped 02:25:32 UTC.
CUTOFF = datetime(2026, 6, 19, 2, 25, 32, tzinfo=timezone.utc)


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


async def build_fid_index(coll):
    """fixture_id -> earliest generated_at."""
    fid_to_gen = {}
    cur = coll.find({}, {"fixture_id": 1, "generated_at": 1, "_id": 0})
    async for d in cur:
        fid = d.get("fixture_id")
        ga = _parse_iso(d.get("generated_at"))
        if fid is None or ga is None:
            continue
        prev = fid_to_gen.get(fid)
        if prev is None or ga < prev:
            fid_to_gen[fid] = ga
    return fid_to_gen


async def quarantine_collection(db, src_name: str, dst_name: str, fid_index: dict):
    """Move every doc from src whose fixture is fabricated-era (or
    lacks a generation record) into dst.  Returns counts."""
    src = db[src_name]
    dst = db[dst_name]

    moved = 0
    kept = 0
    moved_no_match = 0  # docs whose fixture had no entry in fid_index

    # Walk all source docs, batch-move the fabricated ones.
    batch = []
    BATCH_SIZE = 500
    ids_to_delete = []

    async for doc in src.find({}):
        fid = doc.get("fixture_id")
        gen_dt = fid_index.get(fid)
        if gen_dt is None:
            # Conservatively treat as fabricated
            should_quarantine = True
            moved_no_match += 1
        else:
            should_quarantine = gen_dt < CUTOFF

        if not should_quarantine:
            kept += 1
            continue

        # Stamp metadata so we know WHY this was quarantined.
        doc["_quarantined_at"] = datetime.now(timezone.utc).isoformat()
        doc["_quarantined_reason"] = (
            "iter209c_fabricated_pre_207b" if gen_dt is not None
            else "iter209c_no_matching_generation_doc"
        )
        if gen_dt is not None:
            doc["_original_generated_at"] = gen_dt.isoformat()
        batch.append(doc)
        ids_to_delete.append(doc["_id"])

        if len(batch) >= BATCH_SIZE:
            await dst.insert_many(batch)
            await src.delete_many({"_id": {"$in": ids_to_delete}})
            moved += len(batch)
            batch = []
            ids_to_delete = []

    if batch:
        await dst.insert_many(batch)
        await src.delete_many({"_id": {"$in": ids_to_delete}})
        moved += len(batch)

    return {"moved": moved, "kept": kept, "moved_without_gen_match": moved_no_match}


async def count_market_rows(coll):
    """Return total settled market rows and miss count."""
    total = 0
    misses = 0
    hits = 0
    async for doc in coll.find({}, {"results": 1, "_id": 0}):
        for r in doc.get("results", []) or []:
            o = r.get("outcome")
            if o is None:
                continue
            total += 1
            if o:
                hits += 1
            else:
                misses += 1
    return {"settled_rows": total, "hits": hits, "misses": misses}


async def main():
    cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = cli[os.environ["DB_NAME"]]

    print("=" * 72)
    print(" Iter 209c — Quarantine + rebuild from fabricated-era cleanse")
    print(f" Cutoff: {CUTOFF.isoformat()} (Iter 207b deploy)")
    print("=" * 72)

    # ── BEFORE snapshot ─────────────────────────────────────────────────
    print()
    print(">> BEFORE — Classic prediction_results")
    before_classic = await count_market_rows(db.prediction_results)
    print(f"   docs={await db.prediction_results.count_documents({})}, "
          f"settled rows={before_classic['settled_rows']:,}, "
          f"hits={before_classic['hits']:,}, misses={before_classic['misses']:,}")

    print(">> BEFORE — Quantum quantum_prediction_results")
    before_quantum = await count_market_rows(db.quantum_prediction_results)
    print(f"   docs={await db.quantum_prediction_results.count_documents({})}, "
          f"settled rows={before_quantum['settled_rows']:,}, "
          f"hits={before_quantum['hits']:,}, misses={before_quantum['misses']:,}")

    # ── Build indexes ───────────────────────────────────────────────────
    print()
    print(">> Building fixture->generated_at indexes …")
    classic_idx = await build_fid_index(db.predictions)
    print(f"   classic: {len(classic_idx):,} unique fixtures")
    quantum_idx = await build_fid_index(db.quantum_predictions)
    print(f"   quantum: {len(quantum_idx):,} unique fixtures")

    # ── Quarantine ──────────────────────────────────────────────────────
    print()
    print(">> Quarantining fabricated-era prediction_results …")
    res_c = await quarantine_collection(
        db, "prediction_results", "prediction_results_quarantined", classic_idx
    )
    print(f"   moved={res_c['moved']:,} (of which {res_c['moved_without_gen_match']:,} "
          f"had no matching generation doc), kept={res_c['kept']:,}")

    print(">> Quarantining fabricated-era quantum_prediction_results …")
    res_q = await quarantine_collection(
        db, "quantum_prediction_results", "quantum_prediction_results_quarantined",
        quantum_idx,
    )
    print(f"   moved={res_q['moved']:,} (of which {res_q['moved_without_gen_match']:,} "
          f"had no matching generation doc), kept={res_q['kept']:,}")

    # ── Rebuild calibration tables ──────────────────────────────────────
    print()
    print(">> Rebuilding Classic calibration table from clean corpus …")
    from calibration import rebuild_calibration_table
    classic_cal = await rebuild_calibration_table(db)
    print(f"   rows_written={classic_cal['rows_written']:,}, "
          f"markets_tracked={classic_cal['markets_tracked']}, "
          f"high_delta_markets={classic_cal['high_delta_markets']}, "
          f"very_high_delta={classic_cal['very_high_delta_markets']}")

    print(">> Rebuilding Quantum calibration table from clean corpus …")
    try:
        from quantum_calibration import rebuild_quantum_calibration_table
        quantum_cal = await rebuild_quantum_calibration_table(db)
        print(f"   rows_written={quantum_cal.get('rows_written', 0):,}, "
              f"markets_tracked={quantum_cal.get('markets_tracked', 0)}")
    except Exception as e:
        print(f"   Quantum calibration rebuild SKIPPED: {e}")
        quantum_cal = {}

    print(">> Rebuilding accuracy_summary from clean corpus …")
    from accuracy_tracker import rebuild_accuracy_summary
    summary = await rebuild_accuracy_summary(db)
    print(f"   total={summary['total_predictions']:,}, "
          f"correct={summary['correct_predictions']:,}, "
          f"accuracy={summary['accuracy_rate']}%")

    # ── AFTER snapshot ──────────────────────────────────────────────────
    print()
    print(">> AFTER — Classic prediction_results (clean)")
    after_classic = await count_market_rows(db.prediction_results)
    print(f"   docs={await db.prediction_results.count_documents({})}, "
          f"settled rows={after_classic['settled_rows']:,}, "
          f"hits={after_classic['hits']:,}, misses={after_classic['misses']:,}")

    print(">> AFTER — Quantum quantum_prediction_results (clean)")
    after_quantum = await count_market_rows(db.quantum_prediction_results)
    print(f"   docs={await db.quantum_prediction_results.count_documents({})}, "
          f"settled rows={after_quantum['settled_rows']:,}, "
          f"hits={after_quantum['hits']:,}, misses={after_quantum['misses']:,}")

    print()
    print("=" * 72)
    print(" PER-MARKET DELTA (Classic)")
    print("=" * 72)
    print(f"{'Market':<32} {'Before':>8} {'After':>8} {'Removed':>9} {'Clean Hit%':>10}")
    print("-" * 72)
    # Compute per-market before from the live summary (we already moved data — re-derive after)
    # We recompute by-market from the live clean data + quarantine.
    market_before = {}
    market_after = {}
    async for doc in db.prediction_results_quarantined.find({}, {"results": 1, "_id": 0}):
        for r in doc.get("results", []) or []:
            o = r.get("outcome")
            if o is None:
                continue
            mt = r.get("market_type") or "Unknown"
            market_before.setdefault(mt, {"t": 0, "h": 0})
            market_before[mt]["t"] += 1
            if o:
                market_before[mt]["h"] += 1
    async for doc in db.prediction_results.find({}, {"results": 1, "_id": 0}):
        for r in doc.get("results", []) or []:
            o = r.get("outcome")
            if o is None:
                continue
            mt = r.get("market_type") or "Unknown"
            market_after.setdefault(mt, {"t": 0, "h": 0})
            market_after[mt]["t"] += 1
            if o:
                market_after[mt]["h"] += 1

    all_markets = sorted(set(market_before) | set(market_after))
    for mt in all_markets:
        b = market_before.get(mt, {"t": 0, "h": 0})
        a = market_after.get(mt, {"t": 0, "h": 0})
        before_t = b["t"] + a["t"]
        after_t = a["t"]
        removed = b["t"]
        clean_hr = (a["h"] / a["t"] * 100) if a["t"] else 0
        print(f"{mt:<32} {before_t:>8,} {after_t:>8,} {removed:>9,} {clean_hr:>9.1f}%")

    print()
    print("Done.  All consumers of `prediction_results` (calibration loop, "
          "accuracy summary, per-team stats, slate compilers, slip learning) "
          "will now read from the CLEAN dataset.")

    cli.close()


if __name__ == "__main__":
    asyncio.run(main())
