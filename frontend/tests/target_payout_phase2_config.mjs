// Phase 2 — unit tests for the pure config helpers used by
// TargetPayoutPage.js.  Runs under Node with jsdom-free execution
// (the helpers are pure).  Command:
//   node /app/frontend/tests/target_payout_phase2_config.mjs
//
// Expands on the spec example ($20 / $500 / Total Payout → 25.00).

import assert from "node:assert/strict";

// ESM import of the page module.  JSX makes direct import fail
// under Node without babel, so we grep the pure helpers out of the
// source and eval them in a minimal sandbox.
const fs = await import("node:fs/promises");
const src = await fs.readFile(
  new URL("../src/pages/TargetPayoutPage.js", import.meta.url), "utf8",
);
const slice = src
  .slice(
    src.indexOf("export const STAKE_MIN"),
    src.indexOf("// ─── Page"),
  )
  // Strip the UI-decoration arrays that reference lucide-react
  // icons (Target, Shield, …).  The pure math helpers don't need
  // them.
  .replace(
    /const\s+TARGET_TYPES\s*=\s*\[[\s\S]*?\];\s*/,
    "",
  )
  .replace(
    /const\s+RISK_PROFILES\s*=\s*\[[\s\S]*?\];\s*/,
    "",
  )
  .replace(/export\s+(function|const)\b/g, "$1");
const fn = new Function(
  slice +
    "\nreturn { requiredCombinedOdds, validateConfig, STAKE_MIN, STAKE_MAX, LEGS_MIN, LEGS_MAX };"
);
const mod = fn();

const { requiredCombinedOdds, validateConfig, STAKE_MIN,
        STAKE_MAX, LEGS_MIN, LEGS_MAX } = mod;

let pass = 0;

function test(name, fn) {
  try {
    fn();
    console.log(`  ✓ ${name}`);
    pass += 1;
  } catch (e) {
    console.error(`  ✗ ${name}\n      ${e.message}`);
    process.exitCode = 1;
  }
}

console.log("requiredCombinedOdds");
test("spec example: $20 / $500 / total_payout → 25.00", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 20, target: 500, targetType: "total_payout" }),
    25,
  );
});
test("net_profit: $20 / $500 → 26.00", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 20, target: 500, targetType: "net_profit" }),
    26,
  );
});
test("decimal stake: $12.5 / $100 / total → 8", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 12.5, target: 100, targetType: "total_payout" }),
    8,
  );
});
test("decimal stake: $12.5 / $100 / net_profit → 9", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 12.5, target: 100, targetType: "net_profit" }),
    9,
  );
});
test("non-positive stake → null", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 0, target: 500, targetType: "total_payout" }),
    null,
  );
  assert.equal(
    requiredCombinedOdds({ stake: -5, target: 500, targetType: "total_payout" }),
    null,
  );
});
test("non-positive target → null", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 10, target: 0, targetType: "total_payout" }),
    null,
  );
});
test("total_payout target below stake → null", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 100, target: 50, targetType: "total_payout" }),
    null,
  );
});
test("bogus targetType → null", () => {
  assert.equal(
    requiredCombinedOdds({ stake: 20, target: 500, targetType: "bogus" }),
    null,
  );
});

console.log("validateConfig");
test("spec example passes", () => {
  const { ok, errors } = validateConfig({
    stake: "20", target: "500", targetType: "total_payout",
    maxLegs: 8, riskProfile: "balanced",
  });
  assert.equal(ok, true, JSON.stringify(errors));
});
test("blank stake fails", () => {
  const { ok, errors } = validateConfig({
    stake: "", target: "500", targetType: "total_payout",
    maxLegs: 8, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.stake);
});
test("stake above max fails", () => {
  const { ok, errors } = validateConfig({
    stake: STAKE_MAX + 1, target: "500", targetType: "total_payout",
    maxLegs: 8, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.stake);
});
test("stake below min fails", () => {
  const { ok, errors } = validateConfig({
    stake: STAKE_MIN / 2, target: "500", targetType: "total_payout",
    maxLegs: 8, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.stake);
});
test("legs below LEGS_MIN fails", () => {
  const { ok, errors } = validateConfig({
    stake: "20", target: "500", targetType: "total_payout",
    maxLegs: LEGS_MIN - 1, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.maxLegs);
});
test("legs above LEGS_MAX fails", () => {
  const { ok, errors } = validateConfig({
    stake: "20", target: "500", targetType: "total_payout",
    maxLegs: LEGS_MAX + 1, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.maxLegs);
});
test("fractional legs fail (must be integer)", () => {
  const { ok, errors } = validateConfig({
    stake: "20", target: "500", targetType: "total_payout",
    maxLegs: 4.5, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.maxLegs);
});
test("bad target type fails", () => {
  const { ok, errors } = validateConfig({
    stake: "20", target: "500", targetType: "whatever",
    maxLegs: 8, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.targetType);
});
test("bad risk profile fails", () => {
  const { ok, errors } = validateConfig({
    stake: "20", target: "500", targetType: "total_payout",
    maxLegs: 8, riskProfile: "wild",
  });
  assert.equal(ok, false);
  assert.ok(errors.riskProfile);
});
test("total_payout target == stake fails", () => {
  const { ok, errors } = validateConfig({
    stake: "100", target: "100", targetType: "total_payout",
    maxLegs: 8, riskProfile: "balanced",
  });
  assert.equal(ok, false);
  assert.ok(errors.target);
});

console.log(`\n${pass} test(s) passed.`);
