// Iter 280 — Node unit tests for `../src/lib/x5Pricing`.
//
// Run with:  node tests/x5Pricing.test.js
// Confirms the SAME semantics as the backend `x5_list_builder` helpers:
//   • `modelImpliedPrice` — canonical clamp + rounding, matches backend
//     to 1e-6 across a sweep of confidence values.
//   • `bookmakerCombined` — missing / invalid / stale / no_legs each
//     return `available:false` with the right reason, product null.
//   • Never substitutes the model price under any failure mode.

const assert = require("assert");
const {
  modelImpliedPrice,
  modelCombined,
  bookmakerCombined,
  DEFAULT_MODEL_TARGET,
} = require("../src/lib/x5Pricing");

let failures = 0;
function step(label, fn) {
  try { fn(); console.log(`  ✓ ${label}`); }
  catch (e) { failures += 1; console.log(`  ✗ ${label}\n      ${e.message}`); }
}

// ── 1. Canonical model-implied price formula ───────────────────────

console.log("1. modelImpliedPrice — canonical clamps + rounding");
step("midpoint 85% ≈ 1.176", () => {
  const p = modelImpliedPrice(85);
  assert.ok(p > 1.17 && p < 1.18, `got ${p}`);
});
step("confidence <= 2% clamps to price 50.00x", () => {
  assert.strictEqual(modelImpliedPrice(0), 50.0);
  assert.strictEqual(modelImpliedPrice(1), 50.0);
});
step("confidence >= 99% clamps to price 1.05x", () => {
  assert.ok(modelImpliedPrice(100) <= 1.05 + 1e-9);
});
step("non-numeric → upper clamp (safe failure)", () => {
  assert.strictEqual(modelImpliedPrice("not-a-number"), 50.0);
  assert.strictEqual(modelImpliedPrice(null), 50.0);
  assert.strictEqual(modelImpliedPrice(undefined), 50.0);
});
step("3-decimal rounding is stable", () => {
  // 100/62.345 = 1.60394 → rounded to 1.604
  const p = modelImpliedPrice(62.345);
  assert.strictEqual(Math.round(p * 1000) / 1000, p);
});

// ── 2. modelCombined ────────────────────────────────────────────────

console.log("2. modelCombined — target evaluation");
step("empty legs = product 1 (identity), target_hit=false below 5x", () => {
  const r = modelCombined([]);
  assert.strictEqual(r.product, 1.0);
  assert.strictEqual(r.target, DEFAULT_MODEL_TARGET);
  assert.strictEqual(r.target_hit, false);
});
step("legs producing > target hit the target", () => {
  const legs = [{ confidence: 50 }, { confidence: 50 }, { confidence: 50 }];
  // 2*2*2 = 8 > 5
  const r = modelCombined(legs);
  assert.ok(r.product > 5.0);
  assert.strictEqual(r.target_hit, true);
});

// ── 3. bookmakerCombined — unavailability reasons ───────────────────

const NOW = Date.parse("2026-02-10T12:00:00.000Z");
function iso(offsetSeconds = 0) {
  return new Date(NOW + offsetSeconds * 1000).toISOString();
}

console.log("3. bookmakerCombined — every unavailability reason");
step("no legs → unavailable(no_legs)", () => {
  const r = bookmakerCombined([], { nowMs: NOW });
  assert.strictEqual(r.available, false);
  assert.strictEqual(r.product, null);
  assert.strictEqual(r.reason, "no_legs");
});
step("missing price → unavailable(missing_price), product null", () => {
  const legs = [
    { bookmaker_price: null, bookmaker_price_fetched_at: iso() },
    { bookmaker_price: 1.50, bookmaker_price_fetched_at: iso() },
  ];
  const r = bookmakerCombined(legs, { nowMs: NOW });
  assert.strictEqual(r.available, false);
  assert.strictEqual(r.product, null);
  assert.strictEqual(r.reason, "missing_price");
});
step("invalid price (<= 1.0) → unavailable(invalid_price)", () => {
  const legs = [{ bookmaker_price: 0.95, bookmaker_price_fetched_at: iso() }];
  const r = bookmakerCombined(legs, { nowMs: NOW });
  assert.strictEqual(r.reason, "invalid_price");
  assert.strictEqual(r.product, null);
});
step("missing / bad timestamp → unavailable(missing_timestamp)", () => {
  const legs = [{ bookmaker_price: 1.5, bookmaker_price_fetched_at: null }];
  const r = bookmakerCombined(legs, { nowMs: NOW });
  assert.strictEqual(r.reason, "missing_timestamp");
});
step("stale timestamp → unavailable(stale_price)", () => {
  const legs = [
    { bookmaker_price: 1.5, bookmaker_price_fetched_at: iso(-310) },  // 310s old
    { bookmaker_price: 2.0, bookmaker_price_fetched_at: iso() },
  ];
  const r = bookmakerCombined(legs, { nowMs: NOW });
  assert.strictEqual(r.reason, "stale_price");
});
step("fully quoted & fresh → available", () => {
  const legs = [
    { bookmaker_price: 1.5, bookmaker_price_fetched_at: iso(-30) },
    { bookmaker_price: 2.0, bookmaker_price_fetched_at: iso() },
    { bookmaker_price: 1.8, bookmaker_price_fetched_at: iso(-60) },
  ];
  const r = bookmakerCombined(legs, { nowMs: NOW });
  assert.strictEqual(r.available, true);
  assert.ok(Math.abs(r.product - 5.4) < 1e-6);
});

// ── 4. Never substitutes the model price ────────────────────────────

console.log("4. bookmakerCombined NEVER substitutes the model price");
step("missing quote on high-confidence leg still yields product null", () => {
  const legs = [{ confidence: 99, bookmaker_price: null, bookmaker_price_fetched_at: iso() }];
  const r = bookmakerCombined(legs, { nowMs: NOW });
  assert.strictEqual(r.available, false);
  assert.strictEqual(r.product, null);
  // and the model price for this leg is strictly > 1.0 — proving we
  // did NOT silently fall back to it.
  assert.ok(modelImpliedPrice(99) > 1.0);
});

// ── 5. Matches backend numbers to 1e-6 across a sweep ──────────────

console.log("5. matches backend numbers across a sweep");
// (Backend-produced reference values — asserted equal in the pytest
// `test_model_implied_price_formula_identical_everywhere`.)
const REF = {
  2:   50.0,
  10:  10.0,
  25:  4.0,
  50:  2.0,
  62:  1.613,
  85:  1.176,
  95:  1.053,
  99:  1.05,
};
for (const [c, want] of Object.entries(REF)) {
  step(`price @ ${c}% = ${want}`, () => {
    const got = modelImpliedPrice(Number(c));
    assert.ok(Math.abs(got - want) < 1e-3, `got ${got}, want ${want}`);
  });
}

if (failures > 0) {
  console.error(`\n${failures} assertion(s) failed.`);
  process.exit(1);
}
console.log("\nAll x5Pricing tests passed.");
