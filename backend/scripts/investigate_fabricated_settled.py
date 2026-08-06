"""Forensic investigation script — Iter 209b.

Counts settled predictions that were generated under the
fabrication-prone pipeline (Iter ≤207a, i.e. anything generated BEFORE
the 2026-06-19 02:25 UTC cutoff when `deep_analyzer.py`,
`extended_markets.py`, and `prediction_math.py` were stripped of fake
defaults) and broke down by:
  - market type (which markets were affected by which fabrication source)
  - outcome (HIT / MISS)
  - confidence band (esp. the fabrication-output "fingerprint" bands)

INVESTIGATION ONLY — does NOT modify any data.
"""
import asyncio
import os
import sys

sys.path.insert(0, "/app/backend")

from datetime import datetime, timezone
from collections import defaultdict
from motor.motor_asyncio import AsyncIOMotorClient
from dotenv import load_dotenv

load_dotenv("/app/backend/.env")


# ── Cutoffs derived from git history ────────────────────────────────────
ITER207_CUTOFF = datetime(2026, 6, 19, 1, 58, 26, tzinfo=timezone.utc)
ITER207B_CUTOFF = datetime(2026, 6, 19, 2, 25, 32, tzinfo=timezone.utc)

# Markets affected by each fabrication source (per CHANGELOG diagnosis):
#   Iter 207 (deep_analyzer):  BTTS family + 1X2 (via fake team form)
#   Iter 207b (ext mkts):      Cards + Corners + DNB
FAB_MARKETS_ITER207 = {
    "Both Teams to Score (BTTS)",
    "BTTS",
    "HT BTTS",
    "1X2 Match Result",
}
FAB_MARKETS_ITER207B = {
    "Cards",
    "Corners",
    "Draw No Bet (DNB)",
}
ALL_FAB_MARKETS = FAB_MARKETS_ITER207 | FAB_MARKETS_ITER207B


def _parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


async def main():
    cli = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = cli[os.environ["DB_NAME"]]

    # ── 1. Build fixture_id → generated_at map from the predictions log ──
    print("=" * 70)
    print(" STEP 1 — Build fixture_id → generated_at index")
    print("=" * 70)
    fid_to_gen = {}
    cur = db.predictions.find({}, {"fixture_id": 1, "generated_at": 1, "_id": 0})
    n_pred = 0
    async for d in cur:
        fid = d.get("fixture_id")
        ga = _parse_iso(d.get("generated_at"))
        if fid is None or ga is None:
            continue
        # Multiple predictions can target the same fixture — keep the
        # EARLIEST generated_at as that's the original (fabricated) one.
        prev = fid_to_gen.get(fid)
        if prev is None or ga < prev:
            fid_to_gen[fid] = ga
        n_pred += 1
    print(f"Indexed {n_pred:,} prediction docs → {len(fid_to_gen):,} unique fixtures")

    # ── 2. Walk every settled prediction in prediction_results ───────────
    print()
    print("=" * 70)
    print(" STEP 2 — Walk prediction_results and bucket")
    print("=" * 70)

    # Counters
    total_results = 0
    total_settled = 0  # outcome is not None
    total_misses = 0   # outcome == False
    total_hits = 0     # outcome == True
    fixtures_seen = set()
    fixtures_no_gen = set()  # settled but no matching predictions doc

    by_market = defaultdict(lambda: {"total": 0, "hits": 0, "misses": 0,
                                     "pre207": 0, "pre207_hits": 0, "pre207_misses": 0,
                                     "post207": 0, "post207_hits": 0, "post207_misses": 0})

    # Confidence band tracking only for the "fingerprint" markets
    fingerprint_bands = defaultdict(lambda: {"total": 0, "misses": 0})

    async for doc in db.prediction_results.find({"results": {"$exists": True}},
                                                {"_id": 0, "fixture_id": 1, "results": 1, "settled_at": 1}):
        fid = doc.get("fixture_id")
        fixtures_seen.add(fid)
        gen_dt = fid_to_gen.get(fid)
        if gen_dt is None:
            fixtures_no_gen.add(fid)
        is_pre_207 = gen_dt is not None and gen_dt < ITER207_CUTOFF
        is_pre_207b = gen_dt is not None and gen_dt < ITER207B_CUTOFF

        for r in doc.get("results", []) or []:
            total_results += 1
            outcome = r.get("outcome")
            if outcome is None:
                continue
            total_settled += 1
            if outcome:
                total_hits += 1
            else:
                total_misses += 1

            mt = (r.get("market_type") or "Unknown").strip()
            slot = by_market[mt]
            slot["total"] += 1
            if outcome:
                slot["hits"] += 1
            else:
                slot["misses"] += 1

            # Determine if this market falls under the relevant cutoff
            if mt in FAB_MARKETS_ITER207:
                affected = is_pre_207
            elif mt in FAB_MARKETS_ITER207B:
                affected = is_pre_207b
            else:
                # Other markets — flag pre-207b as the conservative cutoff
                affected = is_pre_207b

            if affected:
                slot["pre207"] += 1
                if outcome:
                    slot["pre207_hits"] += 1
                else:
                    slot["pre207_misses"] += 1
            else:
                slot["post207"] += 1
                if outcome:
                    slot["post207_hits"] += 1
                else:
                    slot["post207_misses"] += 1

            # Fingerprint bands: BTTS-Yes ~60-68% (fake 64% default),
            # 1X2 ~50-60% (defaulted form), Cards ~55-65%
            if mt in ALL_FAB_MARKETS and affected:
                conf = float(r.get("confidence") or 0)
                band_low = int(conf // 5) * 5
                key = (mt, r.get("prediction"), band_low)
                fingerprint_bands[key]["total"] += 1
                if outcome is False:
                    fingerprint_bands[key]["misses"] += 1

    # ── 3. Summary print ────────────────────────────────────────────────
    print()
    print(f"Settled prediction docs walked       : {len(fixtures_seen):,}")
    print(f"  Fixtures missing a predictions doc : {len(fixtures_no_gen):,} "
          f"(generated_at unknown — conservatively treated as pre-cutoff)")
    print(f"Individual market rows total         : {total_results:,}")
    print(f"  with outcome graded                : {total_settled:,}")
    print(f"  HITS                               : {total_hits:,} "
          f"({(total_hits/total_settled*100 if total_settled else 0):.1f}%)")
    print(f"  MISSES                             : {total_misses:,} "
          f"({(total_misses/total_settled*100 if total_settled else 0):.1f}%)")

    print()
    print("=" * 70)
    print(" STEP 3 — Per-market breakdown (fabrication-affected markets only)")
    print("=" * 70)
    print(f"{'Market':<32} {'Pre-207 Misses':>14} {'Pre-207 Total':>14} "
          f"{'Miss %':>7}   {'Post-207 Total':>15}")
    print("-" * 95)
    fab_pre_misses_total = 0
    fab_pre_total = 0
    for mt in sorted(ALL_FAB_MARKETS):
        s = by_market.get(mt, {})
        if not s:
            continue
        pre = s.get("pre207", 0)
        pre_m = s.get("pre207_misses", 0)
        post = s.get("post207", 0)
        miss_pct = (pre_m / pre * 100) if pre else 0
        fab_pre_misses_total += pre_m
        fab_pre_total += pre
        print(f"{mt:<32} {pre_m:>14,} {pre:>14,} {miss_pct:>6.1f}%   {post:>15,}")
    print("-" * 95)
    print(f"{'TOTAL (fabrication-affected)':<32} {fab_pre_misses_total:>14,} "
          f"{fab_pre_total:>14,} "
          f"{(fab_pre_misses_total/fab_pre_total*100 if fab_pre_total else 0):>6.1f}%")

    print()
    print("=" * 70)
    print(" STEP 4 — All settled markets (full breakdown for context)")
    print("=" * 70)
    print(f"{'Market':<32} {'Total':>8} {'Misses':>8} {'Miss %':>7}   "
          f"{'Pre-207 Misses':>14}")
    print("-" * 80)
    grand_pre_misses = 0
    for mt, s in sorted(by_market.items(), key=lambda kv: -kv[1]["total"]):
        miss_pct = (s["misses"] / s["total"] * 100) if s["total"] else 0
        grand_pre_misses += s["pre207_misses"]
        flag = " ⚠" if mt in ALL_FAB_MARKETS else "  "
        print(f"{mt:<30}{flag} {s['total']:>8,} {s['misses']:>8,} "
              f"{miss_pct:>6.1f}%   {s['pre207_misses']:>14,}")
    print("-" * 80)
    print(f"{'GRAND TOTAL (pre-207 misses across ALL markets)':<58} "
          f"{grand_pre_misses:>14,}")

    print()
    print("=" * 70)
    print(" STEP 5 — Fingerprint bands (concentrated fabrication outputs)")
    print(" Top 12 (market, pick, confidence-band) cells where the legacy")
    print(" engine likely emitted the fake-default-driven confidence.")
    print("=" * 70)
    rows = []
    for (mt, pick, band), s in fingerprint_bands.items():
        if s["total"] < 20:
            continue
        rows.append((mt, pick, band, s["total"], s["misses"], s["misses"]/s["total"]*100))
    rows.sort(key=lambda x: -x[4])  # most misses first
    print(f"{'Market':<32} {'Pick':<14} {'Conf':<6} {'Total':>6} "
          f"{'Misses':>6} {'Miss%':>6}")
    print("-" * 80)
    for mt, pick, band, tot, mis, pct in rows[:12]:
        print(f"{mt:<32} {(pick or '')[:14]:<14} {band:>2}-{band+4:<3} "
              f"{tot:>6,} {mis:>6,} {pct:>5.1f}%")

    print()
    print("=" * 70)
    print(" KEY ANSWER")
    print("=" * 70)
    print(f"Total settled MISSES across the whole platform              : {total_misses:,}")
    print(f"Settled MISSES on FABRICATION-AFFECTED markets pre-cutoff   : {fab_pre_misses_total:,}")
    print(f"   (these are the picks where the engine was fed fake form/")
    print(f"    BTTS / cards baseline data — they were never going to win)")
    print(f"Settled HITS on those same fab-affected pre-cutoff markets  : "
          f"{fab_pre_total - fab_pre_misses_total:,}")
    print(f"Fab-affected pre-cutoff settled total                        : {fab_pre_total:,}")
    if fab_pre_total:
        print(f"Hit rate on fabricated-data picks                            : "
              f"{(fab_pre_total - fab_pre_misses_total)/fab_pre_total*100:.1f}%")

    cli.close()


if __name__ == "__main__":
    asyncio.run(main())
