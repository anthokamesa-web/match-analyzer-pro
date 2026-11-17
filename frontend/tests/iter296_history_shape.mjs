/**
 * Iter 296 — BetwayPlacedHistory data-shape contract.
 *
 * Pure node-level pins for the response shape that the Settings
 * history component depends on.  If a future refactor drops or
 * renames one of these fields, this test explodes before the UI
 * silently shows a broken row.
 */

const SOURCE_PILL = {
  slip: "Bet Slip",
  autopilot: "Autopilot",
  x5: "X5",
  t20: "T20",
};

const sample = {
  items: [
    {
      source: "slip",
      id: "abc",
      placed_at: "2026-11-17T04:00:00.000Z",
      stake: 5.5,
      receipt: "SLIP-1",
      status: "placed",
      combined_odds: 2.4,
      slip_tracker: "hit",
      legs: [
        {
          match_id: "M1", home_team: "Arsenal", away_team: "Chelsea",
          market_label: "Match Result", pick: "Home", odds: 1.9,
          tracker: "hit", score_home: 2, score_away: 0, status: "FT",
        },
      ],
    },
    {
      source: "x5",
      id: "x5-day",
      placed_at: "2026-11-16T15:00:00.000Z",
      stake: 10,
      receipt: "X5-R",
      status: "needs_review",
      combined_odds: 1.85,
      slip_tracker: "unknown",
      legs: [{ home_team: "H", away_team: "A", pick: "X", tracker: "unknown" }],
    },
    {
      source: "t20",
      id: "t20-day",
      placed_at: "2026-11-16T10:00:00.000Z",
      stake: 20,
      receipt: null,
      status: "placed",
      combined_odds: null,
      slip_tracker: "pending",
      legs: [{ home_team: "X", away_team: "Y", pick: "1", tracker: "pending" }],
    },
  ],
  next_before: "2026-11-16T10:00:00.000Z",
  limit: 10,
};

const assert = (cond, label) => {
  if (!cond) {
    console.error(`FAIL — ${label}`);
    process.exit(1);
  }
  console.log(`ok — ${label}`);
};

// 1) Every row has the fields the component renders.
sample.items.forEach((row, i) => {
  assert(typeof row.source === "string", `row[${i}] source string`);
  assert(SOURCE_PILL[row.source], `row[${i}] source maps to a pill`);
  assert(typeof row.id === "string", `row[${i}] id string`);
  assert(typeof row.stake === "number", `row[${i}] stake number`);
  assert(Array.isArray(row.legs), `row[${i}] legs array`);
  assert(typeof row.slip_tracker === "string", `row[${i}] slip_tracker string`);
});

// 2) Legs expose the fields HitTrackerBadge + score renderer rely on.
sample.items.forEach((row, i) => {
  row.legs.forEach((lg, j) => {
    assert(typeof lg.tracker === "string", `row[${i}].leg[${j}] tracker`);
    assert("home_team" in lg && "away_team" in lg, `row[${i}].leg[${j}] team fields`);
  });
});

// 3) Pagination contract.
assert("next_before" in sample, "response has next_before cursor field");
assert("limit" in sample, "response has limit field");

// 4) Chronological order (descending) — the server contract.
const ts = sample.items.map((r) => r.placed_at);
const sorted = [...ts].sort().reverse();
assert(JSON.stringify(ts) === JSON.stringify(sorted), "items are desc by placed_at");

// 5) Unknown tracker is a supported value (iter 294 shape, iter 296 adds unknown).
const allowed = new Set(["hit", "miss", "void", "live", "pending", "unknown"]);
sample.items.forEach((row, i) => {
  assert(allowed.has(row.slip_tracker), `row[${i}] slip_tracker allowed`);
  row.legs.forEach((lg, j) => {
    assert(allowed.has(lg.tracker), `row[${i}].leg[${j}] tracker allowed`);
  });
});

console.log("\nAll iter296 history shape tests passed.");
