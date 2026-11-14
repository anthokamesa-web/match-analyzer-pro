// Iter 279 — Node unit test for `../src/lib/outcomeMerge`.
//
// Run with:  node tests/outcomeMerge.test.js
// Exits 0 on success, 1 on failure.  No Jest / Mocha / Babel needed.
//
// Scenarios (per the Iter 279 brief):
//   • Across every snapshot type — x5, top20, easywin, top20elite,
//     x5elite, top20master — a null live outcome must NEVER erase a
//     settled archived result.
//   • An authoritative True/False from the live payload DOES overwrite
//     (so a genuine wrong settlement can still be corrected).
//   • Absent key (key not in live map) keeps the archived outcome.
//   • Pick identity and confidence are preserved verbatim.
//   • `overlayOutcomeMap` honours the same three-state semantics.

const assert = require("assert");
const {
  refreshOutcomesFromLive,
  overlayOutcomeMap,
} = require("../src/lib/outcomeMerge");

const SNAPSHOT_TYPES = [
  "x5", "top20", "easywin", "top20elite", "x5elite", "top20master",
];

// ── helpers ─────────────────────────────────────────────────────────

function _pick(overrides) {
  return {
    match_id: "m-1",
    market_type: "Double Chance",
    prediction: "1X",
    confidence: 82.0,
    tier: "A",
    quality_score: 91.4,
    league_name: "EPL",
    league_country: "England",
    outcome: null,
    ...overrides,
  };
}

function _mkt(overrides) {
  return {
    match_id: "m-1",
    market_type: "Double Chance",
    prediction: "1X",
    outcome: null,
    ...overrides,
  };
}

let failures = 0;
function step(label, fn) {
  try {
    fn();
    console.log(`  ✓ ${label}`);
  } catch (e) {
    failures += 1;
    console.log(`  ✗ ${label}\n      ${e.message}`);
  }
}

// ── 1. null live cannot erase settled archived, per snapshot type ───

console.log("1. null live outcome does NOT erase a settled archived result");
for (const type of SNAPSHOT_TYPES) {
  step(type, () => {
    const archived = [_pick({ outcome: true, tier: "A" })];
    const live = [_mkt({ outcome: null })];   // absent evidence
    const merged = refreshOutcomesFromLive(archived, live);
    assert.strictEqual(merged.length, 1, "len preserved");
    assert.strictEqual(merged[0].outcome, true, "archived outcome preserved");
    // Identity + metadata intact.
    assert.strictEqual(merged[0].tier, "A");
    assert.strictEqual(merged[0].confidence, 82.0);
    assert.strictEqual(merged[0].match_id, "m-1");
  });
}

// ── 2. undefined live (key missing) keeps archived outcome ──────────

console.log("2. absent key (live map miss) keeps archived outcome");
for (const type of SNAPSHOT_TYPES) {
  step(type, () => {
    const archived = [_pick({ outcome: false })];
    const live = [];                           // no live data at all
    const merged = refreshOutcomesFromLive(archived, live);
    assert.strictEqual(merged[0].outcome, false);
  });
}

// ── 3. authoritative True/False DOES overwrite (correction path) ────

console.log("3. live True/False overrides archived (authoritative correction)");
for (const type of SNAPSHOT_TYPES) {
  step(`${type}: true→false correction`, () => {
    const archived = [_pick({ outcome: true })];
    const live = [_mkt({ outcome: false })];
    const merged = refreshOutcomesFromLive(archived, live);
    assert.strictEqual(merged[0].outcome, false);
  });
  step(`${type}: false→true correction`, () => {
    const archived = [_pick({ outcome: false })];
    const live = [_mkt({ outcome: true })];
    const merged = refreshOutcomesFromLive(archived, live);
    assert.strictEqual(merged[0].outcome, true);
  });
  step(`${type}: null archived + live true settles`, () => {
    const archived = [_pick({ outcome: null })];
    const live = [_mkt({ outcome: true })];
    const merged = refreshOutcomesFromLive(archived, live);
    assert.strictEqual(merged[0].outcome, true);
  });
}

// ── 4. Pick identity + confidence always preserved ──────────────────

console.log("4. identity and confidence preserved across merges");
step("preservation", () => {
  const archived = [_pick({
    match_id: "mx", prediction: "Over 2.5", market_type: "O/U",
    confidence: 77.5, quality_score: 83.2, red_flags: ["low_sample"],
    outcome: true,
  })];
  const live = [_mkt({
    match_id: "mx", prediction: "Over 2.5", market_type: "O/U",
    outcome: false,  // authoritative correction
  })];
  const merged = refreshOutcomesFromLive(archived, live);
  assert.strictEqual(merged[0].match_id, "mx");
  assert.strictEqual(merged[0].confidence, 77.5);
  assert.strictEqual(merged[0].quality_score, 83.2);
  assert.deepStrictEqual(merged[0].red_flags, ["low_sample"]);
  assert.strictEqual(merged[0].outcome, false);
});

// ── 5. Mixed batches: some absent, some null, some corrections ──────

console.log("5. mixed batch — per-pick decision");
step("mixed", () => {
  const archived = [
    _pick({ match_id: "a", outcome: true  }),   // live=null → keep true
    _pick({ match_id: "b", outcome: null  }),   // live=true → settle true
    _pick({ match_id: "c", outcome: true  }),   // live=false→ correct
    _pick({ match_id: "d", outcome: false }),   // no live entry → keep
  ];
  const live = [
    _mkt({ match_id: "a", outcome: null }),
    _mkt({ match_id: "b", outcome: true }),
    _mkt({ match_id: "c", outcome: false }),
    // no entry for d
  ];
  const merged = refreshOutcomesFromLive(archived, live);
  const by = Object.fromEntries(merged.map(m => [m.match_id, m.outcome]));
  assert.deepStrictEqual(by, { a: true, b: true, c: false, d: false });
});

// ── 6. overlayOutcomeMap honours the same semantics ─────────────────

console.log("6. overlayOutcomeMap three-state semantics");
step("overlay: null does not erase", () => {
  const archived = [_pick({ outcome: true })];
  const map = { "m-1|Double Chance|1X": null };
  const merged = overlayOutcomeMap(archived, map);
  assert.strictEqual(merged[0].outcome, true);
});
step("overlay: True corrects", () => {
  const archived = [_pick({ outcome: false })];
  const map = { "m-1|Double Chance|1X": true };
  const merged = overlayOutcomeMap(archived, map);
  assert.strictEqual(merged[0].outcome, true);
});
step("overlay: missing key keeps archived", () => {
  const archived = [_pick({ outcome: false })];
  const map = {};
  const merged = overlayOutcomeMap(archived, map);
  assert.strictEqual(merged[0].outcome, false);
});

// ── 7. Empty / nullish inputs don't crash ───────────────────────────

console.log("7. nullish inputs safe");
step("empty live markets with archived picks", () => {
  const archived = [_pick({ outcome: true })];
  const merged = refreshOutcomesFromLive(archived, []);
  assert.strictEqual(merged[0].outcome, true);
});
step("empty archived picks", () => {
  assert.deepStrictEqual(refreshOutcomesFromLive([], [_mkt({ outcome: true })]), []);
});
step("null archived", () => {
  assert.deepStrictEqual(refreshOutcomesFromLive(null, null), []);
});

if (failures > 0) {
  console.error(`\n${failures} assertion(s) failed.`);
  process.exit(1);
}
console.log("\nAll outcomeMerge tests passed.");
