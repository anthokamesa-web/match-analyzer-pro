/**
 * Iter 294 — Same-game parlay UI logic.
 *
 * Verifies the per-group computation used by BetSlipDrawer.js that
 * detects a same-game slip (2+ legs sharing the same fixture_id)
 * and HIDES the calculated combined odds + returns for that group.
 *
 * We replicate the exact logic from the drawer so the public
 * contract is pinned: shared fixture_id → sameGame=true → decimal
 * and payout become null regardless of per-leg odds availability.
 */

const groupMetrics = (picks, pickDecimalOdds, stakeNum) => {
  const seen = new Set();
  let sameGame = false;
  picks.forEach((p) => {
    const fid = String(p.fixture_id || "").trim();
    if (!fid) return;
    if (seen.has(fid)) sameGame = true;
    seen.add(fid);
  });
  let prod = 1;
  let known = 0;
  picks.forEach((p) => {
    const o = pickDecimalOdds[p.id];
    if (o && o > 1) {
      prod *= o;
      known += 1;
    }
  });
  const complete = known === picks.length && picks.length > 0;
  return {
    sameGame,
    decimal: sameGame ? null : (complete ? prod : null),
    payout: sameGame ? null : (complete ? stakeNum * prod : null),
    profit: sameGame ? null : (complete ? stakeNum * prod - stakeNum : null),
  };
};

const assert = (cond, label) => {
  if (!cond) {
    console.error(`FAIL — ${label}`);
    process.exit(1);
  }
  console.log(`ok — ${label}`);
};

// 1) Normal 2-leg multi-fixture slip with odds → combined + payout shown.
{
  const picks = [
    { id: "p1", fixture_id: "F-1" },
    { id: "p2", fixture_id: "F-2" },
  ];
  const odds = { p1: 1.9, p2: 2.1 };
  const r = groupMetrics(picks, odds, 10);
  assert(r.sameGame === false, "multi-fixture: sameGame false");
  assert(Math.abs(r.decimal - 3.99) < 1e-9, "multi-fixture: decimal ≈ 3.99");
  assert(Math.abs(r.payout - 39.9) < 1e-9, "multi-fixture: payout ≈ 39.9");
}

// 2) Two legs share fixture_id → sameGame true, decimal/payout hidden.
{
  const picks = [
    { id: "p1", fixture_id: "F-1" },
    { id: "p2", fixture_id: "F-1" },
  ];
  const odds = { p1: 1.9, p2: 2.1 };
  const r = groupMetrics(picks, odds, 10);
  assert(r.sameGame === true, "same-game: sameGame true");
  assert(r.decimal === null, "same-game: decimal hidden");
  assert(r.payout === null, "same-game: payout hidden");
  assert(r.profit === null, "same-game: profit hidden");
}

// 3) 15-leg SGP (all legs share one fixture) — decimal/payout always hidden.
{
  const picks = Array.from({ length: 15 }).map((_, i) => ({
    id: `p${i}`, fixture_id: "SGP-99",
  }));
  const odds = Object.fromEntries(picks.map((p) => [p.id, 1.9]));
  const r = groupMetrics(picks, odds, 5);
  assert(r.sameGame === true, "15-leg SGP: sameGame true");
  assert(r.decimal === null, "15-leg SGP: decimal hidden");
  assert(r.payout === null, "15-leg SGP: payout hidden");
}

// 4) Missing/empty fixture_ids do NOT flag same-game.
{
  const picks = [
    { id: "p1", fixture_id: "" },
    { id: "p2", fixture_id: null },
    { id: "p3", fixture_id: "F-9" },
  ];
  const odds = { p1: 2, p2: 2, p3: 2 };
  const r = groupMetrics(picks, odds, 1);
  assert(r.sameGame === false, "empty fixture_ids: not flagged");
}

// 5) Missing odds on non-same-game slip → payout hidden (incomplete note path).
{
  const picks = [
    { id: "p1", fixture_id: "F-1" },
    { id: "p2", fixture_id: "F-2" },
  ];
  const odds = { p1: 1.9 }; // p2 missing
  const r = groupMetrics(picks, odds, 10);
  assert(r.sameGame === false, "incomplete odds: not same-game");
  assert(r.decimal === null, "incomplete odds: decimal hidden");
  assert(r.payout === null, "incomplete odds: payout hidden");
}

console.log("\nAll 5 iter294 same-game UI tests passed.");
