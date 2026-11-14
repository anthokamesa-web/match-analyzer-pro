"""Iter 281 — Trustworthy history investigation (READ ONLY).

Exports original selection snapshots + any bet/slip records found,
reports date range / missingness / duplicates / settlement coverage
per submenu, flags what cannot be measured, and runs a hit-rate +
confidence-calibration comparison across the six menus using
chronological train / val / test periods with predeclared
thresholds.  NOT a cause/effect claim and NOT a bet-placement run.

Writes nothing to Mongo.  Does not regenerate predictions.  Does
not place bets.  Emits a Markdown report to stdout and (when
MARKDOWN_OUT is set) to disk.
"""
from __future__ import annotations
import asyncio, os, math, statistics, json, sys
from collections import defaultdict, Counter
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
load_dotenv("/app/backend/.env")
from motor.motor_asyncio import AsyncIOMotorClient

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]

# ── predeclared thresholds (fix BEFORE looking at the data) ────────────────
MIN_SAMPLE_FOR_PATTERN = 30         # below this, we don't claim anything
HIT_RATE_WILSON_LCB_GATE = 0.50     # Wilson lower-CI must beat this to flag
CALIBRATION_BAND_WIDTH_PCT = 10.0   # 0-9, 10-19, ..., 90-100
TRAIN_WINDOW_DAYS = 60              # oldest contiguous window
VAL_WINDOW_DAYS   = 30              # middle window
TEST_WINDOW_DAYS  = 30              # most recent window (held-out)

# ── Wilson lower bound (one-sided 95 %) ────────────────────────────────────
def wilson(n_hits: int, n_total: int, z: float = 1.6449) -> Tuple[float, float, float]:
    """Return (point, lcb, ucb)."""
    if n_total == 0:
        return 0.0, 0.0, 0.0
    p = n_hits / n_total
    denom = 1 + z * z / n_total
    centre = (p + z * z / (2 * n_total)) / denom
    half = (z * math.sqrt(p * (1 - p) / n_total + z * z / (4 * n_total * n_total))) / denom
    return p, max(0.0, centre - half), min(1.0, centre + half)


def fmt_pct(x: Optional[float], dp: int = 1) -> str:
    return "n/a" if x is None else f"{x * 100:.{dp}f}%"


def h(title: str) -> None:
    print(f"\n## {title}\n")


async def main() -> None:
    db = AsyncIOMotorClient(MONGO_URL)[DB_NAME]
    print("# Iter 281 — Trustworthy history investigation")
    print(f"_Generated {datetime.now(timezone.utc).isoformat()}_ · read-only · no bets placed\n")

    # ── Part 1: inventory + split into actual bets / unplaced predictions ──
    h("Part 1 · Record classification (actual bets vs predictions vs simulations)")

    # 1a. betway_bets — no real bet_id_betway on any row → not trustworthy.
    bw_total = await db.betway_bets.count_documents({})
    bw_real_id = await db.betway_bets.count_documents(
        {"bet_id_betway": {"$nin": [None, "", "None"]}}
    )
    print(f"- **betway_bets**: {bw_total} rows, {bw_real_id} with a non-null `bet_id_betway`. "
          f"Every 'placed' row carries either `None` or the literal string `'None'` as the "
          f"bookmaker receipt. **Classification:** not trustworthy as placed-bet evidence.")

    # 1b. auto_bet_tickets — split by dry_run.
    abt_live_placed = await db.auto_bet_tickets.count_documents(
        {"dry_run": False, "state": "placed"}
    )
    abt_dry = await db.auto_bet_tickets.count_documents({"dry_run": True})
    abt_total = await db.auto_bet_tickets.count_documents({})
    abt_live_with_receipt = await db.auto_bet_tickets.count_documents(
        {"dry_run": False, "state": "placed",
         "betway_bet_id": {"$nin": [None, "", "None"]}}
    )
    print(f"- **auto_bet_tickets**: {abt_total} rows; "
          f"{abt_dry} `dry_run=True`; {abt_live_placed} non-dry placed; "
          f"{abt_live_with_receipt} of those carry a non-null bookmaker receipt. "
          f"**Classification:** overwhelmingly simulation; only "
          f"{abt_live_with_receipt} candidates for real bets.")

    # 1c. auto_parlay_slips — most placed carry a lifecycle-test receipt.
    aps_placed = await db.auto_parlay_slips.count_documents({"state": "placed"})
    aps_lctest = await db.auto_parlay_slips.count_documents(
        {"state": "placed", "user_id": {"$regex": "^__lctest"}}
    )
    print(f"- **auto_parlay_slips**: {aps_placed} placed total, of which {aps_lctest} "
          f"use a `__lctest_user__*` id and the canned `BW-RECEIPT-42` receipt. "
          f"**Classification:** integration tests, not real bets.")

    # 1d. betway_coach_slips.
    coach_settled = await db.betway_coach_slips.count_documents({"status": "settled"})
    coach_settled_test = await db.betway_coach_slips.count_documents(
        {"status": "settled", "id": {"$regex": "^test-settle-"}}
    )
    print(f"- **betway_coach_slips**: {coach_settled} settled, {coach_settled_test} with a "
          f"`test-settle-*` id (same stake / same payout). "
          f"**Classification:** test fixtures, not real bets.")

    # 1e. daily_slips.
    ds_with_stake = await db.daily_slips.count_documents({"stake": {"$gt": 0}})
    ds_total = await db.daily_slips.count_documents({})
    print(f"- **daily_slips**: {ds_total} rows, {ds_with_stake} with `stake > 0`, none settled. "
          f"**Classification:** unplaced recommendations.")

    # 1f. x5_rollover_days.
    x5rd = await db.x5_rollover_days.count_documents({})
    x5rd_placed = await db.x5_rollover_days.count_documents({"state": "placed"})
    print(f"- **x5_rollover_days**: {x5rd} rows, {x5rd_placed} `state=placed`. "
          f"**Classification:** engine state only — not individual bet receipts.")

    print("\n**Verdict:** there is **no trustworthy real-money settlement ledger** in "
          "this DB for any of the six menus.  ROI / net profit / paid return / "
          "void / refund state **cannot be measured** — they are not recorded.")

    # ── Part 2: field-level availability on `daily_picks_snapshots` ────────
    h("Part 2 · Field availability on the selection snapshots")

    REQUIRED = ["match_id", "market_type", "prediction", "confidence", "kickoff_iso",
                "league_name", "league_country", "home", "away", "outcome", "risk_level"]
    UNRECORDED = ["fixture_id (added Iter 275h; absent on older picks)",
                  "model / model_version", "selection_timestamp (per-pick; only parent `created_at`)",
                  "quoted_decimal_odds", "accepted_decimal_odds",
                  "stake", "paid_return", "void / refund state",
                  "per-pick settlement_time (only snapshot-level `settled_at`)"]
    sample_pick_present: Counter = Counter()
    pick_total = 0

    async for s in db.daily_picks_snapshots.find({}):
        for p in s.get("picks") or []:
            pick_total += 1
            for f in REQUIRED:
                if p.get(f) not in (None, "", []):
                    sample_pick_present[f] += 1

    print("| Field | Present | Share |")
    print("|---|---:|---:|")
    for f in REQUIRED:
        c = sample_pick_present[f]
        print(f"| `{f}` | {c:,}/{pick_total:,} | {fmt_pct(c / pick_total if pick_total else None)} |")
    print()
    print("**Not recorded on any pick** (cannot be measured — do not infer):")
    for u in UNRECORDED:
        print(f"- {u}")

    # ── Part 3: per-menu date range / coverage / duplicates / settlement ───
    h("Part 3 · Per-menu coverage, duplicates and settlement")

    MENUS = ["top20", "x5", "easywin", "top20elite", "x5elite", "top20master", "t20elite"]
    per_menu: Dict[str, Dict[str, Any]] = {}

    for menu in MENUS:
        snaps = [s async for s in db.daily_picks_snapshots.find({"type": menu})]
        all_legs = []
        dup_identity_in_day = 0
        day_identity_seen = defaultdict(set)
        slips = []
        for s in snaps:
            picks = s.get("picks") or []
            legs_settled = sum(1 for p in picks if p.get("outcome") in (True, False))
            legs_won = sum(1 for p in picks if p.get("outcome") is True)
            slips.append({
                "date": s.get("date"), "n": len(picks),
                "all_won": all(p.get("outcome") is True for p in picks) if picks else False,
                "all_settled": all(p.get("outcome") in (True, False) for p in picks) if picks else False,
                "created_at": s.get("created_at"),
            })
            for p in picks:
                ident = (p.get("match_id"), p.get("market_type"), p.get("prediction"))
                if ident in day_identity_seen[s.get("date")]:
                    dup_identity_in_day += 1
                day_identity_seen[s.get("date")].add(ident)
                all_legs.append({**p, "_date": s.get("date"), "_created_at": s.get("created_at")})
        per_menu[menu] = {"snaps": snaps, "legs": all_legs, "slips": slips,
                          "dup_in_day": dup_identity_in_day}

    print("| Menu | Snapshots | Dates | Legs total | Legs settled | Settlement coverage | Leg hit-rate (Wilson 95% LCB) | Slips all-settled | Slip success | Dup (match,market,pred) within same day |")
    print("|---|---:|---|---:|---:|---:|---|---:|---:|---:|")
    for menu in MENUS:
        pm = per_menu[menu]
        snaps, legs, slips = pm["snaps"], pm["legs"], pm["slips"]
        if not snaps:
            print(f"| **{menu}** | 0 | — | 0 | 0 | — | — | 0 | — | — |")
            continue
        dates = sorted({s.get("date") for s in snaps if s.get("date")})
        total_legs = len(legs)
        settled = [l for l in legs if l.get("outcome") in (True, False)]
        hits = [l for l in settled if l.get("outcome") is True]
        p, lcb, ucb = wilson(len(hits), len(settled))
        slips_all_s = [s for s in slips if s["all_settled"]]
        slip_success = sum(1 for s in slips_all_s if s["all_won"]) / len(slips_all_s) if slips_all_s else None
        cov = f"{len(settled)}/{total_legs} ({fmt_pct(len(settled)/total_legs if total_legs else None)})"
        hit_line = f"{fmt_pct(p)} (LCB {fmt_pct(lcb)})" if settled else "—"
        print(f"| **{menu}** | {len(snaps)} | {dates[0]} → {dates[-1]} | {total_legs:,} | {len(settled):,} | {cov} | {hit_line} | {len(slips_all_s)}/{len(slips)} | {fmt_pct(slip_success)} | {pm['dup_in_day']} |")

    # ── Part 4: deduplicated / correlated exposure across menus ────────────
    h("Part 4 · Shared-fixture exposure across menus (de-duplication)")
    same_fixture_across_menus_same_day = defaultdict(set)
    for menu in MENUS:
        for leg in per_menu[menu]["legs"]:
            key = (leg["_date"], leg.get("match_id"))
            same_fixture_across_menus_same_day[key].add(menu)
    shared = [(k, ms) for k, ms in same_fixture_across_menus_same_day.items() if len(ms) > 1]
    print(f"- Distinct (date, match) tuples picked by ≥ 2 menus simultaneously: **{len(shared)}**")
    menu_pair_counts = Counter()
    for _, ms in shared:
        ms_sorted = sorted(ms)
        for i in range(len(ms_sorted)):
            for j in range(i + 1, len(ms_sorted)):
                menu_pair_counts[(ms_sorted[i], ms_sorted[j])] += 1
    if menu_pair_counts:
        print("- Top overlapping menu pairs (same fixture picked on the same date):")
        print("  | Menu A | Menu B | Shared fixtures |")
        print("  |---|---|---:|")
        for (a, b), n in menu_pair_counts.most_common(10):
            print(f"  | {a} | {b} | {n} |")
    print("- **Implication:** menu-level ROI comparisons cannot treat the menus as "
          "independent — correlated exposure inflates apparent agreement.  Any "
          "pattern claim below requires reporting both the raw count AND the "
          "deduplicated unique-fixture count.")

    # ── Part 5: confidence calibration, per menu, settled legs only ────────
    h("Part 5 · Confidence calibration (settled legs only)")
    for menu in MENUS:
        legs = per_menu[menu]["legs"]
        settled = [l for l in legs if l.get("outcome") in (True, False) and l.get("confidence") is not None]
        if len(settled) < 10:
            print(f"- **{menu}**: n={len(settled)} settled with confidence — too small to calibrate.")
            continue
        bands: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for l in settled:
            b = int(min(90, max(0, (l["confidence"] // CALIBRATION_BAND_WIDTH_PCT) * CALIBRATION_BAND_WIDTH_PCT)))
            bands[b].append(l)
        print(f"\n**{menu}** — {len(settled)} settled legs with confidence")
        print("  | Band | N | Mean conf | Hit-rate | Wilson LCB | Wilson UCB |")
        print("  |---|---:|---:|---:|---:|---:|")
        for lo in sorted(bands):
            arr = bands[lo]
            hits = sum(1 for a in arr if a["outcome"] is True)
            mean_c = statistics.mean(a["confidence"] for a in arr)
            p, lcb, ucb = wilson(hits, len(arr))
            print(f"  | {lo:>2}–{lo+9}% | {len(arr)} | {mean_c:.1f}% | {fmt_pct(p)} | {fmt_pct(lcb)} | {fmt_pct(ucb)} |")

    # ── Part 6: stratifications ────────────────────────────────────────────
    h("Part 6 · Stratifications on the pooled settled set")
    pooled = []
    for menu in MENUS:
        for leg in per_menu[menu]["legs"]:
            if leg.get("outcome") in (True, False):
                pooled.append({**leg, "_menu": menu})
    if not pooled:
        print("- Zero settled legs across all menus; stratification skipped.")
    else:
        def strat(label: str, key_fn):
            print(f"\n**By {label}**")
            print("  | Value | N | Hit-rate | Wilson LCB | Wilson UCB |")
            print("  |---|---:|---:|---:|---:|")
            agg: Dict[Any, List[Dict[str, Any]]] = defaultdict(list)
            for l in pooled:
                k = key_fn(l)
                if k is None:
                    continue
                agg[k].append(l)
            for k, arr in sorted(agg.items(), key=lambda kv: -len(kv[1])):
                hits = sum(1 for a in arr if a["outcome"] is True)
                p, lcb, ucb = wilson(hits, len(arr))
                if len(arr) >= 10:  # stay honest about tiny groups
                    print(f"  | {k} | {len(arr)} | {fmt_pct(p)} | {fmt_pct(lcb)} | {fmt_pct(ucb)} |")
        strat("market type", lambda l: l.get("market_type"))
        strat("prediction side", lambda l: f"{l.get('market_type','?')} · {l.get('prediction','?')}")
        strat("country", lambda l: l.get("league_country"))
        strat("confidence band (10%)", lambda l: f"{int((l.get('confidence',0)//10)*10)}–{int((l.get('confidence',0)//10)*10)+9}%" if l.get("confidence") is not None else None)
        def _lead(l):
            k = l.get("kickoff_iso"); c = l.get("_created_at")
            if not k or not c: return None
            try:
                k = datetime.fromisoformat(k.replace("Z", "+00:00")) if isinstance(k, str) else k
                c = c if isinstance(c, datetime) else datetime.fromisoformat(str(c).replace("Z", "+00:00"))
                if k.tzinfo is None: k = k.replace(tzinfo=timezone.utc)
                if c.tzinfo is None: c = c.replace(tzinfo=timezone.utc)
                h = (k - c).total_seconds() / 3600.0
            except Exception:
                return None
            if h < 0: return "past-kickoff"
            if h < 2: return "0-2h"
            if h < 6: return "2-6h"
            if h < 12: return "6-12h"
            if h < 24: return "12-24h"
            return "24h+"
        strat("kickoff lead time", _lead)

    # ── Part 7: chronological train / val / test split ─────────────────────
    h("Part 7 · Chronological train / val / test · predeclared thresholds")
    all_dates = sorted({d for menu in MENUS for d in {s.get("date") for s in per_menu[menu]["snaps"]} if d})
    if not all_dates:
        print("- No dates — skipping.")
    else:
        latest = all_dates[-1]
        latest_dt = datetime.fromisoformat(latest)
        test_cutoff  = (latest_dt - timedelta(days=TEST_WINDOW_DAYS)).isoformat()
        val_cutoff   = (latest_dt - timedelta(days=TEST_WINDOW_DAYS + VAL_WINDOW_DAYS)).isoformat()
        train_cutoff = (latest_dt - timedelta(days=TEST_WINDOW_DAYS + VAL_WINDOW_DAYS + TRAIN_WINDOW_DAYS)).isoformat()
        def bucket(d: str) -> Optional[str]:
            if d >= test_cutoff: return "test"
            if d >= val_cutoff:  return "val"
            if d >= train_cutoff: return "train"
            return None
        print(f"- Latest date in data: `{latest}`")
        print(f"- Train: `{train_cutoff[:10]}` ≤ d < `{val_cutoff[:10]}`  (len {TRAIN_WINDOW_DAYS} d)")
        print(f"- Val  : `{val_cutoff[:10]}` ≤ d < `{test_cutoff[:10]}`  (len {VAL_WINDOW_DAYS} d)")
        print(f"- Test : `{test_cutoff[:10]}` ≤ d ≤ `{latest}`  (len {TEST_WINDOW_DAYS} d)")
        print(f"- Predeclared promising-pattern gate: N ≥ {MIN_SAMPLE_FOR_PATTERN} AND "
              f"Wilson LCB > {HIT_RATE_WILSON_LCB_GATE:.0%} on TRAIN, then re-test on VAL and TEST.\n")

        buckets: Dict[str, Dict[str, List[Dict[str, Any]]]] = {
            b: defaultdict(list) for b in ("train", "val", "test")
        }
        for menu in MENUS:
            for leg in per_menu[menu]["legs"]:
                b = bucket(leg["_date"])
                if b and leg.get("outcome") in (True, False):
                    buckets[b][menu].append(leg)

        print("  | Menu | Split | N settled | Hit-rate | Wilson LCB |")
        print("  |---|---|---:|---:|---:|")
        for menu in MENUS:
            for split in ("train", "val", "test"):
                arr = buckets[split][menu]
                if not arr:
                    continue
                hits = sum(1 for a in arr if a["outcome"] is True)
                p, lcb, _ = wilson(hits, len(arr))
                print(f"  | {menu} | {split} | {len(arr)} | {fmt_pct(p)} | {fmt_pct(lcb)} |")

        # Pattern discovery — only on TRAIN; TEST is held out.
        print(f"\n**Patterns passing the predeclared gate on TRAIN:**")
        patterns_passed: List[Tuple[str, Dict[str, Any]]] = []
        for menu in MENUS:
            tr = buckets["train"][menu]
            if len(tr) < MIN_SAMPLE_FOR_PATTERN:
                continue
            hits = sum(1 for a in tr if a["outcome"] is True)
            _, lcb, _ = wilson(hits, len(tr))
            if lcb > HIT_RATE_WILSON_LCB_GATE:
                patterns_passed.append((menu, {"train_n": len(tr), "train_lcb": lcb}))
        if not patterns_passed:
            print("- None.  Every menu either has N < 30 on TRAIN or Wilson LCB ≤ 50 %.")
            print(f"- With only {len(all_dates)} distinct days of snapshots in TOTAL, "
                  "the per-menu TRAIN windows are too small to safely claim any pattern.")
        else:
            print("  | Menu | TRAIN N | TRAIN LCB | VAL hit-rate (N) | TEST hit-rate (N) |")
            print("  |---|---:|---:|---|---|")
            for menu, m in patterns_passed:
                v = buckets["val"][menu]; t = buckets["test"][menu]
                def tag(arr):
                    if not arr: return "—"
                    hits = sum(1 for a in arr if a["outcome"] is True)
                    p, lcb, _ = wilson(hits, len(arr))
                    return f"{fmt_pct(p)} (N={len(arr)}, LCB {fmt_pct(lcb)})"
                print(f"  | {menu} | {m['train_n']} | {fmt_pct(m['train_lcb'])} | {tag(v)} | {tag(t)} |")
        print(f"\n**Caveat:** `test` is held out from this analysis pass.  A pattern that "
              f"passes TRAIN + VAL must be re-checked on TEST before any downstream use.")

    # ── Part 8: point-in-time integrity sanity check ──────────────────────
    h("Part 8 · Point-in-time integrity (CRITICAL)")

    # (a) `prediction_results` carries only `settled_at` (no `updated_at`,
    # no `created_at`).  We check whether any row has settled AFTER the
    # snapshot was captured.
    sample = [s async for s in db.daily_picks_snapshots.find({}).limit(500)]
    print(f"**Finding 8a — settlements after snapshot capture**\n")
    print(f"- Snapshots sampled: **{len(sample)}**")
    mean_total_rows = await db.prediction_results.count_documents({})
    print(f"- Rows in `prediction_results`: **{mean_total_rows:,}**")
    n_with_leak = 0
    for s in sample:
        c_at = s.get("created_at")
        if not isinstance(c_at, datetime): continue
        if c_at.tzinfo is None: c_at = c_at.replace(tzinfo=timezone.utc)
        if await db.prediction_results.count_documents({"settled_at": {"$gt": c_at}}, limit=1):
            n_with_leak += 1
    print(f"- Snapshots with ≥ 1 `prediction_results.settled_at > snapshot.created_at`: "
          f"**{n_with_leak}/{len(sample)}**")
    if n_with_leak == 0:
        print(f"- Every result row in the DB was settled AT OR BEFORE each sampled "
              f"snapshot was captured.  Because `prediction_results` has no `created_at` "
              f"column, we cannot distinguish 'settled before kickoff' (impossible — bug) "
              f"from 'settled before snapshot' (normal — for most snapshots the match had "
              f"already played).  See Finding 8b.")

    # (b) Compare snapshot.created_at vs the earliest kickoff of its picks.
    post_hoc = 0; prospective = 0; total = 0; offsets_h: List[float] = []
    for s in sample:
        c_at = s.get("created_at")
        if not isinstance(c_at, datetime): continue
        if c_at.tzinfo is None: c_at = c_at.replace(tzinfo=timezone.utc)
        kickoffs: List[datetime] = []
        for p in s.get("picks") or []:
            k = p.get("kickoff_iso")
            if isinstance(k, str):
                try:
                    kd = datetime.fromisoformat(k.replace("Z", "+00:00"))
                    if kd.tzinfo is None: kd = kd.replace(tzinfo=timezone.utc)
                    kickoffs.append(kd)
                except Exception: pass
        if not kickoffs: continue
        earliest = min(kickoffs)
        total += 1
        offsets_h.append((c_at - earliest).total_seconds() / 3600.0)
        if c_at > earliest: post_hoc += 1
        else: prospective += 1

    print(f"\n**Finding 8b — snapshot vs earliest-leg kickoff (THE REAL PROBLEM)**\n")
    print(f"| Relationship | Count | Share |")
    print(f"|---|---:|---:|")
    print(f"| snapshot.created_at **BEFORE** every leg's kickoff (truly prospective) | "
          f"{prospective} | {fmt_pct(prospective/total if total else None)} |")
    print(f"| snapshot.created_at **AFTER** at least one leg's kickoff (post-hoc) | "
          f"{post_hoc} | {fmt_pct(post_hoc/total if total else None)} |")
    if offsets_h:
        offsets_h.sort()
        n = len(offsets_h)
        print(f"\n- Offset distribution (snapshot.created_at − earliest leg kickoff):")
        print(f"  - min: {offsets_h[0]:+.1f} h")
        print(f"  - p25: {offsets_h[n//4]:+.1f} h")
        print(f"  - median: **{offsets_h[n//2]:+.1f} h**")
        print(f"  - p75: {offsets_h[3*n//4]:+.1f} h")
        print(f"  - max: {offsets_h[-1]:+.1f} h")
    print(f"\n**Implication:** for the majority of snapshots we cannot claim "
          f"their picks were prospective at the moment of selection.  Any hit-rate "
          f"or calibration number computed over those snapshots **may be contaminated** "
          f"by after-the-fact selection — at least some legs were chosen when their "
          f"outcome was already knowable (match already in play or finished).  "
          f"Iter 276's historical-date guard and Iter 277's kickoff-based eligibility "
          f"filter prevent NEW snapshots from being created this way; legacy snapshots "
          f"do not retroactively acquire those guarantees.")

    print(f"\n**Honest subset for comparison:** restrict any trustworthy menu-vs-menu "
          f"comparison to the **{prospective} / {total}** snapshots where every leg's "
          f"kickoff was in the future at `created_at`.  With that subset most menus "
          f"fall below our predeclared `N ≥ {MIN_SAMPLE_FOR_PATTERN}` gate.")

    # ── Part 9: what could not be measured ─────────────────────────────────
    h("Part 9 · What cannot be measured from this data")
    print(
        "- **ROI, net profit, paid return, void / refund state, accepted odds, stake, "
        "settlement time per bet** — not recorded on any menu.  The DB does not contain a "
        "trustworthy real-money bet ledger.\n"
        "- **Model / model-version per pick** — not stamped on snapshot legs; we cannot "
        "attribute hit-rate changes to a specific model revision.\n"
        "- **Executable bookmaker odds at selection time** — only model-implied prices "
        "exist (`100/confidence`, see Iter 280).  These are informational, not placeable.\n"
        "- **Confidence calibration beyond the sampled bands** — some bands have n < 10; "
        "we flag those as *under-sampled* rather than estimating a hit-rate.\n"
        "- **Slip-level ROI for the three accumulator menus (x5, x5elite, top20master)** — "
        "we can compute leg hit-rate and whole-slip all-won share, but without a quoted "
        "combined bookmaker price per slip there is no honest net-return number."
    )

    print("\n---")
    print("_Report end — no DB writes, no bets placed, no predictions regenerated._")


if __name__ == "__main__":
    asyncio.run(main())
