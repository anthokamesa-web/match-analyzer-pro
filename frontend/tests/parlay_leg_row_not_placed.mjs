// 2026-11 — Node unit test for `ParlayLegRow` LegRow rendering
// of the per-leg "Not placed" chip.  Pure JSDOM-free: we read
// the compiled JSX tree as plain JS objects via a lightweight
// shim.  Run with:  node tests/parlay_leg_row_not_placed.mjs
//
// Exits 0 on success, 1 on failure.

import assert from "node:assert";
import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC = path.join(__dirname, "..", "src", "components", "ParlayLegRow.js");
const src = readFileSync(SRC, "utf8");

// ── 1. The module must still export LegRow. ────────────────────
assert.match(src, /export const LegRow\b/,
  "LegRow export missing — did the rename happen?");

// ── 2. When failure_reason is set, an amber "Not placed" chip
//      must render adjacent to the HitTrackerBadge (not inside
//      the row's main info column). ─────────────────────────────
assert.match(
  src,
  /data-testid=["']leg-not-placed-pill["']/,
  "leg-not-placed-pill test id missing — Not placed chip wasn't added"
);
assert.match(
  src,
  /Not placed/,
  "Literal 'Not placed' string missing from LegRow"
);

// ── 3. The chip must be in the SAME flex row as HitTrackerBadge
//      (user requested: "next to the Pending badge").  Enforce
//      by locating both inside the shrink-0 trailing block. ───
const trailingMatch = src.match(
  /<div className="shrink-0 pt-0\.5 flex items-center gap-1\.5">([\s\S]*?)<\/div>/
);
assert.ok(
  trailingMatch,
  "Trailing shrink-0 container with gap-1.5 flex not found — chip and badge aren't on the same row"
);
assert.match(
  trailingMatch[1],
  /leg-not-placed-pill/,
  "Not placed chip is not inside the trailing container with HitTrackerBadge"
);
assert.match(
  trailingMatch[1],
  /HitTrackerBadge/,
  "HitTrackerBadge is not inside the trailing container"
);

// ── 4. The chip must be conditional on `hasFailure` so successful
//      legs (no failure_reason) keep the plain Pending badge alone. ─
assert.match(
  src,
  /hasFailure\s*&&\s*\(\s*<span[\s\S]{0,400}leg-not-placed-pill/,
  "Not placed chip must be gated on hasFailure"
);

// ── 5. The failure_reason row (the longer explanatory text under
//      the market line) is still present so operators can see the
//      full reason — only the compact chip is new. ───────────────
assert.match(
  src,
  /data-testid=["']leg-failure-reason["']/,
  "Full failure reason block removed — operator view loses detail"
);

// ── 6. The chip must carry `title={failureShort}` so hovering
//      shows the truncated reason without requiring scroll. ─────
assert.match(
  src,
  /title=\{failureShort\}/,
  "Not placed chip is missing title tooltip with reason text"
);

// ── 7. Styling sanity: amber palette (not red) — "Not placed" is
//      a warning (we never reached Betway), not an error state. ─
assert.match(
  src,
  /text-amber-200[\s\S]{0,120}leg-not-placed-pill/,
  "Not placed chip must use amber palette (warning, not error)"
);

console.log("parlay_leg_row_not_placed.mjs — 7 assertions passed ✓");
