# Iter 281 — Trustworthy history investigation
_Generated 2026-11-14T11:13:26.201737+00:00_ · read-only · no bets placed


## Part 1 · Record classification (actual bets vs predictions vs simulations)

- **betway_bets**: 85 rows, 0 with a non-null `bet_id_betway`. Every 'placed' row carries either `None` or the literal string `'None'` as the bookmaker receipt. **Classification:** not trustworthy as placed-bet evidence.
- **auto_bet_tickets**: 84 rows; 33 `dry_run=True`; 4 non-dry placed; 0 of those carry a non-null bookmaker receipt. **Classification:** overwhelmingly simulation; only 0 candidates for real bets.
- **auto_parlay_slips**: 12 placed total, of which 9 use a `__lctest_user__*` id and the canned `BW-RECEIPT-42` receipt. **Classification:** integration tests, not real bets.
- **betway_coach_slips**: 5 settled, 2 with a `test-settle-*` id (same stake / same payout). **Classification:** test fixtures, not real bets.
- **daily_slips**: 275 rows, 0 with `stake > 0`, none settled. **Classification:** unplaced recommendations.
- **x5_rollover_days**: 2 rows, 0 `state=placed`. **Classification:** engine state only — not individual bet receipts.

**Verdict:** there is **no trustworthy real-money settlement ledger** in this DB for any of the six menus.  ROI / net profit / paid return / void / refund state **cannot be measured** — they are not recorded.

## Part 2 · Field availability on the selection snapshots

| Field | Present | Share |
|---|---:|---:|
| `match_id` | 1,530/1,530 | 100.0% |
| `market_type` | 1,530/1,530 | 100.0% |
| `prediction` | 1,530/1,530 | 100.0% |
| `confidence` | 1,530/1,530 | 100.0% |
| `kickoff_iso` | 1,530/1,530 | 100.0% |
| `league_name` | 1,530/1,530 | 100.0% |
| `league_country` | 1,530/1,530 | 100.0% |
| `home` | 1,530/1,530 | 100.0% |
| `away` | 1,530/1,530 | 100.0% |
| `outcome` | 1,151/1,530 | 75.2% |
| `risk_level` | 1,530/1,530 | 100.0% |

**Not recorded on any pick** (cannot be measured — do not infer):
- fixture_id (added Iter 275h; absent on older picks)
- model / model_version
- selection_timestamp (per-pick; only parent `created_at`)
- quoted_decimal_odds
- accepted_decimal_odds
- stake
- paid_return
- void / refund state
- per-pick settlement_time (only snapshot-level `settled_at`)

## Part 3 · Per-menu coverage, duplicates and settlement

| Menu | Snapshots | Dates | Legs total | Legs settled | Settlement coverage | Leg hit-rate (Wilson 95% LCB) | Slips all-settled | Slip success | Dup (match,market,pred) within same day |
|---|---:|---|---:|---:|---:|---|---:|---:|---:|
| **top20** | 24 | 2026-06-22 → 2026-11-14 | 480 | 324 | 324/480 (67.5%) | 78.7% (LCB 74.7%) | 4/24 | 0.0% | 0 |
| **x5** | 37 | 2026-06-22 → 2026-11-14 | 449 | 382 | 382/449 (85.1%) | 85.6% (LCB 82.4%) | 13/37 | 30.8% | 0 |
| **easywin** | 21 | 2026-06-23 → 2026-11-14 | 241 | 174 | 174/241 (72.2%) | 73.6% (LCB 67.7%) | 3/21 | 33.3% | 0 |
| **top20elite** | 17 | 2026-08-31 → 2026-11-16 | 242 | 172 | 172/242 (71.1%) | 84.3% (LCB 79.2%) | 7/17 | 57.1% | 0 |
| **x5elite** | 14 | 2026-08-31 → 2026-11-14 | 114 | 99 | 99/114 (86.8%) | 87.9% (LCB 81.5%) | 12/14 | 33.3% | 0 |
| **top20master** | 1 | 2026-11-16 → 2026-11-16 | 1 | 0 | 0/1 (0.0%) | — | 0/1 | n/a | 0 |
| **t20elite** | 1 | 2026-10-27 → 2026-10-27 | 3 | 0 | 0/3 (0.0%) | — | 0/1 | n/a | 0 |

## Part 4 · Shared-fixture exposure across menus (de-duplication)

- Distinct (date, match) tuples picked by ≥ 2 menus simultaneously: **363**
- Top overlapping menu pairs (same fixture picked on the same date):
  | Menu A | Menu B | Shared fixtures |
  |---|---|---:|
  | top20 | x5 | 207 |
  | easywin | top20 | 102 |
  | top20 | top20elite | 82 |
  | easywin | x5 | 73 |
  | top20elite | x5elite | 69 |
  | top20elite | x5 | 53 |
  | top20 | x5elite | 46 |
  | x5 | x5elite | 42 |
  | easywin | top20elite | 35 |
  | easywin | x5elite | 13 |
- **Implication:** menu-level ROI comparisons cannot treat the menus as independent — correlated exposure inflates apparent agreement.  Any pattern claim below requires reporting both the raw count AND the deduplicated unique-fixture count.

## Part 5 · Confidence calibration (settled legs only)


**top20** — 324 settled legs with confidence
  | Band | N | Mean conf | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|---:|
  | 40–49% | 1 | 47.9% | 0.0% | 0.0% | 73.0% |
  | 50–59% | 2 | 58.5% | 0.0% | 0.0% | 57.5% |
  | 60–69% | 3 | 68.5% | 100.0% | 52.6% | 100.0% |
  | 70–79% | 13 | 78.0% | 84.6% | 62.5% | 94.8% |
  | 80–89% | 187 | 84.7% | 80.7% | 75.6% | 85.0% |
  | 90–99% | 118 | 95.5% | 76.3% | 69.3% | 82.1% |

**x5** — 382 settled legs with confidence
  | Band | N | Mean conf | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|---:|
  | 50–59% | 1 | 59.4% | 100.0% | 27.0% | 100.0% |
  | 60–69% | 1 | 67.7% | 100.0% | 27.0% | 100.0% |
  | 70–79% | 12 | 76.8% | 75.0% | 51.3% | 89.5% |
  | 80–89% | 221 | 86.0% | 88.7% | 84.7% | 91.7% |
  | 90–99% | 147 | 94.8% | 81.6% | 75.8% | 86.3% |

**easywin** — 174 settled legs with confidence
  | Band | N | Mean conf | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|---:|
  | 70–79% | 55 | 77.2% | 70.9% | 60.0% | 79.8% |
  | 80–89% | 71 | 84.0% | 76.1% | 66.9% | 83.3% |
  | 90–99% | 48 | 96.3% | 72.9% | 61.4% | 82.0% |

**top20elite** — 172 settled legs with confidence
  | Band | N | Mean conf | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|---:|
  | 70–79% | 86 | 75.6% | 82.6% | 74.9% | 88.3% |
  | 80–89% | 75 | 83.3% | 86.7% | 78.9% | 91.9% |
  | 90–99% | 11 | 92.3% | 81.8% | 57.3% | 93.8% |

**x5elite** — 99 settled legs with confidence
  | Band | N | Mean conf | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|---:|
  | 70–79% | 45 | 78.3% | 86.7% | 76.2% | 92.9% |
  | 80–89% | 41 | 83.4% | 92.7% | 83.0% | 97.0% |
  | 90–99% | 13 | 93.9% | 76.9% | 54.2% | 90.4% |
- **top20master**: n=0 settled with confidence — too small to calibrate.
- **t20elite**: n=0 settled with confidence — too small to calibrate.

## Part 6 · Stratifications on the pooled settled set


**By market type**
  | Value | N | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|
  | HT BTTS | 447 | 87.5% | 84.7% | 89.8% |
  | Double Chance | 302 | 80.8% | 76.8% | 84.2% |
  | Draw No Bet (DNB) | 176 | 75.6% | 69.9% | 80.5% |
  | HT O/U 0.5 | 118 | 80.5% | 73.9% | 85.8% |
  | 1X2 Match Result | 91 | 74.7% | 66.6% | 81.4% |

**By prediction side**
  | Value | N | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|
  | HT BTTS · No | 447 | 87.5% | 84.7% | 89.8% |
  | Double Chance · Home Win or Draw | 200 | 86.0% | 81.5% | 89.6% |
  | Draw No Bet (DNB) · Home Win (Draw Refunded) | 148 | 75.0% | 68.7% | 80.4% |
  | HT O/U 0.5 · Over 0.5 | 118 | 80.5% | 73.9% | 85.8% |
  | Double Chance · Away Win or Draw | 99 | 69.7% | 61.7% | 76.7% |
  | 1X2 Match Result · Home Win | 85 | 75.3% | 66.9% | 82.1% |
  | Draw No Bet (DNB) · Away Win (Draw Refunded) | 28 | 78.6% | 63.6% | 88.5% |

**By country**
  | Value | N | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|
  | World | 148 | 78.4% | 72.3% | 83.4% |
  | Brazil | 118 | 89.0% | 83.3% | 92.9% |
  | Argentina | 77 | 90.9% | 84.0% | 95.0% |
  | USA | 72 | 83.3% | 74.9% | 89.3% |
  | England | 70 | 74.3% | 64.9% | 81.9% |
  | Italy | 38 | 84.2% | 72.3% | 91.6% |
  | Iran | 37 | 81.1% | 68.5% | 89.4% |
  | Egypt | 30 | 96.7% | 86.4% | 99.3% |
  | Venezuela | 29 | 75.9% | 61.0% | 86.3% |
  | Australia | 27 | 77.8% | 62.4% | 88.0% |
  | Turkey | 27 | 88.9% | 75.2% | 95.5% |
  | Japan | 21 | 66.7% | 48.7% | 80.8% |
  | Germany | 18 | 72.2% | 52.9% | 85.8% |
  | Kuwait | 16 | 100.0% | 85.5% | 100.0% |
  | Netherlands | 16 | 68.8% | 48.2% | 83.9% |
  | Finland | 15 | 80.0% | 59.1% | 91.7% |
  | Greece | 15 | 86.7% | 66.6% | 95.5% |
  | Estonia | 14 | 92.9% | 73.4% | 98.4% |
  | Sweden | 14 | 78.6% | 56.8% | 91.1% |
  | Portugal | 14 | 85.7% | 64.7% | 95.2% |
  | Belgium | 14 | 85.7% | 64.7% | 95.2% |
  | Chile | 13 | 76.9% | 54.2% | 90.4% |
  | Russia | 13 | 100.0% | 82.8% | 100.0% |
  | Switzerland | 13 | 92.3% | 71.8% | 98.3% |
  | Ukraine | 13 | 69.2% | 46.5% | 85.4% |
  | Tunisia | 12 | 83.3% | 60.1% | 94.3% |
  | Spain | 11 | 72.7% | 48.0% | 88.5% |

**By confidence band (10%)**
  | Value | N | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|
  | 80–89% | 595 | 84.7% | 82.1% | 87.0% |
  | 90–99% | 334 | 78.1% | 74.2% | 81.6% |
  | 70–79% | 211 | 80.1% | 75.2% | 84.2% |

**By kickoff lead time**
  | Value | N | Hit-rate | Wilson LCB | Wilson UCB |
  |---|---:|---:|---:|---:|
  | past-kickoff | 438 | 84.0% | 80.9% | 86.7% |
  | 12-24h | 252 | 79.0% | 74.4% | 82.9% |
  | 24h+ | 170 | 79.4% | 73.9% | 84.0% |
  | 6-12h | 117 | 84.6% | 78.4% | 89.3% |
  | 2-6h | 105 | 82.9% | 76.0% | 88.1% |
  | 0-2h | 69 | 78.3% | 69.1% | 85.3% |

## Part 7 · Chronological train / val / test · predeclared thresholds

- Latest date in data: `2026-11-16`
- Train: `2026-07-19` ≤ d < `2026-09-17`  (len 60 d)
- Val  : `2026-09-17` ≤ d < `2026-10-17`  (len 30 d)
- Test : `2026-10-17` ≤ d ≤ `2026-11-16`  (len 30 d)
- Predeclared promising-pattern gate: N ≥ 30 AND Wilson LCB > 50% on TRAIN, then re-test on VAL and TEST.

  | Menu | Split | N settled | Hit-rate | Wilson LCB |
  |---|---|---:|---:|---:|
  | top20 | train | 216 | 81.0% | 76.3% |
  | top20 | val | 7 | 42.9% | 18.6% |
  | top20 | test | 14 | 78.6% | 56.8% |
  | x5 | train | 181 | 81.8% | 76.6% |
  | x5 | val | 8 | 75.0% | 46.0% |
  | x5 | test | 56 | 83.9% | 74.3% |
  | easywin | train | 92 | 76.1% | 68.1% |
  | easywin | test | 16 | 56.2% | 36.5% |
  | top20elite | train | 127 | 84.3% | 78.2% |
  | top20elite | test | 45 | 84.4% | 73.6% |
  | x5elite | train | 75 | 89.3% | 82.0% |
  | x5elite | test | 24 | 83.3% | 67.6% |

**Patterns passing the predeclared gate on TRAIN:**
  | Menu | TRAIN N | TRAIN LCB | VAL hit-rate (N) | TEST hit-rate (N) |
  |---|---:|---:|---|---|
  | top20 | 216 | 76.3% | 42.9% (N=7, LCB 18.6%) | 78.6% (N=14, LCB 56.8%) |
  | x5 | 181 | 76.6% | 75.0% (N=8, LCB 46.0%) | 83.9% (N=56, LCB 74.3%) |
  | easywin | 92 | 68.1% | — | 56.2% (N=16, LCB 36.5%) |
  | top20elite | 127 | 78.2% | — | 84.4% (N=45, LCB 73.6%) |
  | x5elite | 75 | 82.0% | — | 83.3% (N=24, LCB 67.6%) |

**Caveat:** `test` is held out from this analysis pass.  A pattern that passes TRAIN + VAL must be re-checked on TEST before any downstream use.

## Part 8 · Point-in-time integrity (CRITICAL)

**Finding 8a — settlements after snapshot capture**

- Snapshots sampled: **115**
- Rows in `prediction_results`: **447,437**
- Snapshots with ≥ 1 `prediction_results.settled_at > snapshot.created_at`: **0/115**
- Every result row in the DB was settled AT OR BEFORE each sampled snapshot was captured.  Because `prediction_results` has no `created_at` column, we cannot distinguish 'settled before kickoff' (impossible — bug) from 'settled before snapshot' (normal — for most snapshots the match had already played).  See Finding 8b.

**Finding 8b — snapshot vs earliest-leg kickoff (THE REAL PROBLEM)**

| Relationship | Count | Share |
|---|---:|---:|
| snapshot.created_at **BEFORE** every leg's kickoff (truly prospective) | 41 | 35.7% |
| snapshot.created_at **AFTER** at least one leg's kickoff (post-hoc) | 74 | 64.3% |

- Offset distribution (snapshot.created_at − earliest leg kickoff):
  - min: -152.4 h
  - p25: -6.0 h
  - median: **+6.9 h**
  - p75: +20.2 h
  - max: +85.8 h

**Implication:** for the majority of snapshots we cannot claim their picks were prospective at the moment of selection.  Any hit-rate or calibration number computed over those snapshots **may be contaminated** by after-the-fact selection — at least some legs were chosen when their outcome was already knowable (match already in play or finished).  Iter 276's historical-date guard and Iter 277's kickoff-based eligibility filter prevent NEW snapshots from being created this way; legacy snapshots do not retroactively acquire those guarantees.

**Honest subset for comparison:** restrict any trustworthy menu-vs-menu comparison to the **41 / 115** snapshots where every leg's kickoff was in the future at `created_at`.  With that subset most menus fall below our predeclared `N ≥ 30` gate.

## Part 9 · What cannot be measured from this data

- **ROI, net profit, paid return, void / refund state, accepted odds, stake, settlement time per bet** — not recorded on any menu.  The DB does not contain a trustworthy real-money bet ledger.
- **Model / model-version per pick** — not stamped on snapshot legs; we cannot attribute hit-rate changes to a specific model revision.
- **Executable bookmaker odds at selection time** — only model-implied prices exist (`100/confidence`, see Iter 280).  These are informational, not placeable.
- **Confidence calibration beyond the sampled bands** — some bands have n < 10; we flag those as *under-sampled* rather than estimating a hit-rate.
- **Slip-level ROI for the three accumulator menus (x5, x5elite, top20master)** — we can compute leg hit-rate and whole-slip all-won share, but without a quoted combined bookmaker price per slip there is no honest net-return number.

---
_Report end — no DB writes, no bets placed, no predictions regenerated._
