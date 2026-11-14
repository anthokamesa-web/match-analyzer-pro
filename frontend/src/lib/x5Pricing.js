// Iter 280 — x5 price semantics (model vs bookmaker vs accepted).
//
// Three distinct price concepts live side-by-side on an x5 leg.  This
// file is the single source of truth for how they're computed and
// labelled; ScheduleSubViews.js imports from here so it can never
// accidentally substitute one for another.
//
//   1. MODEL-IMPLIED PRICE — derived from the model confidence via
//      `100 / confidence`.  Informational only; NEVER executable.
//      Field: `model_implied_price`; legacy alias `implied_odds`.
//      The model-implied combined product is capped by the "model
//      target" (5.00x by default) — again, informational.
//
//   2. BOOKMAKER PRICE — a timestamped quote from the sportsbook for
//      the specific leg (DC "1X", HT BTTS "No", …).  Must be:
//        • a finite number strictly greater than 1.0, AND
//        • fetched inside the staleness window (default 300 s).
//      Field: `bookmaker_price` (number or null).
//      Field: `bookmaker_price_fetched_at` (ISO-8601 or null).
//      When ANY leg's quote fails these checks the bookmaker combined
//      odds are "unavailable" — we NEVER substitute the model price.
//
//   3. ACCEPTED BET PRICE — the price actually accepted by the book at
//      bet placement.  Not relevant to presentation here (placement is
//      out-of-scope for this task) — reserved as `accepted_price`.
//
// Pure CommonJS so a Node unit test can `require()` it directly.

const DEFAULT_MODEL_TARGET = 5.0;          // model-implied product target
const DEFAULT_STALENESS_MS = 300 * 1000;   // 5 min — bookmaker quote

const MODEL_PRICE_CLAMP = Object.freeze({
  confidence_lo: 2.0,
  confidence_hi: 99.0,
  price_lo: 1.05,
  price_hi: 50.0,
  round_dp: 3,
});

function _clamp(x, lo, hi) { return Math.max(lo, Math.min(hi, x)); }
function _round(x, dp) { const p = Math.pow(10, dp); return Math.round(x * p) / p; }

// Canonical MODEL-IMPLIED price formula — same in backend and frontend.
function modelImpliedPrice(confidencePct) {
  const n = Number(confidencePct);
  if (!Number.isFinite(n)) return MODEL_PRICE_CLAMP.price_hi;
  const c = _clamp(n, MODEL_PRICE_CLAMP.confidence_lo, MODEL_PRICE_CLAMP.confidence_hi);
  const p = _clamp(100.0 / c, MODEL_PRICE_CLAMP.price_lo, MODEL_PRICE_CLAMP.price_hi);
  return _round(p, MODEL_PRICE_CLAMP.round_dp);
}

// Model-implied combined product + target evaluation.  Informational.
function modelCombined(legs, target = DEFAULT_MODEL_TARGET) {
  let product = 1.0;
  for (const l of legs || []) product *= modelImpliedPrice(l.confidence);
  product = _round(product, MODEL_PRICE_CLAMP.round_dp);
  return { product, target, target_hit: product >= target };
}

// BOOKMAKER combined odds.  Returns `{ available, product, reason, details }`.
// `available: true` only when EVERY leg has a valid, fresh quote.
function bookmakerCombined(legs, {
  nowMs = Date.now(),
  maxStalenessMs = DEFAULT_STALENESS_MS,
} = {}) {
  const details = { total: 0, missing: 0, invalid: 0, stale: 0 };
  let product = 1.0;
  let firstReason = null;
  const legsList = legs || [];

  if (legsList.length === 0) {
    // No legs → no combined quote; UI must render "unavailable".
    return { available: false, product: null, reason: "no_legs", details };
  }

  for (const l of legsList) {
    details.total += 1;
    const q = l && l.bookmaker_price;
    const ts = l && l.bookmaker_price_fetched_at;
    const n = Number(q);
    if (q === null || q === undefined || !Number.isFinite(n)) {
      details.missing += 1;
      firstReason = firstReason || "missing_price";
      continue;
    }
    if (!(n > 1.0)) {
      details.invalid += 1;
      firstReason = firstReason || "invalid_price";
      continue;
    }
    const tms = Date.parse(ts);
    if (!Number.isFinite(tms)) {
      details.missing += 1;
      firstReason = firstReason || "missing_timestamp";
      continue;
    }
    if (nowMs - tms > maxStalenessMs) {
      details.stale += 1;
      firstReason = firstReason || "stale_price";
      continue;
    }
    product *= n;
  }

  if (firstReason) {
    return {
      available: false,
      product: null,
      reason: firstReason,
      details,
      // Never substitute — the caller must render "unavailable".
    };
  }
  return {
    available: true,
    product: _round(product, MODEL_PRICE_CLAMP.round_dp),
    reason: null,
    details,
  };
}

module.exports = {
  // Canonical names
  modelImpliedPrice,
  modelCombined,
  bookmakerCombined,
  // Shared constants
  DEFAULT_MODEL_TARGET,
  DEFAULT_STALENESS_MS,
  MODEL_PRICE_CLAMP,
};
