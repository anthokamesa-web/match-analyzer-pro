/**
 * Iter 308 — DOM-level regression for:
 *
 *   (a) The slip reader JS pass no longer clicks "View All" (that
 *       work now lives in Python via Playwright's accessible-text
 *       locator).  The JS pass still records a candidate count so
 *       an operator can see whether Betway's layout drifted
 *       again.  Tested here with jsdom: a collapsed summary with
 *       a plain-text "View All" span must NOT auto-expand when
 *       the probe runs (legs remain missing, probe reports
 *       status='unreadable' with reason='details_not_rendered').
 *
 *   (b) The icon-only close heuristic inside
 *       ``_dismiss_promo_dialogs`` clicks ``aria-label*='close'``
 *       buttons, buttons whose only content is an SVG icon, and
 *       buttons whose text is a single '×' / 'x' / '✕' /'✖' glyph
 *       — but NEVER an inline button on the event page that has
 *       plain text content (e.g. a "Close" bet button on a
 *       pre-match market).
 *
 * Run with:
 *   node /app/frontend/tests/iter308_quickbet_view_all_and_icon_close.mjs
 */

import { readFileSync } from "node:fs";
import { JSDOM } from "../node_modules/jsdom/lib/api.js";

const PY = readFileSync("/app/backend/betway_automation.py", "utf8");

function extractEvaluateFrom(fnName, n) {
  const start = PY.indexOf(`async def ${fnName}(`);
  if (start < 0) throw new Error(`${fnName} not found`);
  const next = PY.indexOf("\nasync def ", start + 1);
  const end = next > 0 ? next : PY.length;
  const region = PY.slice(start, end);
  const re = /page\.evaluate\(\s*r?"""([\s\S]*?)"""\s*\)/g;
  let i = 0;
  let match;
  while ((match = re.exec(region)) !== null) {
    i += 1;
    if (i === n) return match[1];
  }
  throw new Error(`evaluate #${n} inside ${fnName} not found`);
}

function mountDom(html) {
  const dom = new JSDOM(html, { pretendToBeVisual: true, runScripts: "dangerously" });
  const { window } = dom;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    return { width: 100, height: 20, top: 0, left: 0, bottom: 20, right: 100,
             x: 0, y: 0, toJSON() { return {}; } };
  };
  const origGCS = window.getComputedStyle.bind(window);
  window.getComputedStyle = function (el) {
    const s = origGCS(el);
    return { ...s, display: s.display || "block", visibility: s.visibility || "visible" };
  };
  window.innerWidth = 1024;
  window.innerHeight = 768;
  Object.defineProperty(window.HTMLElement.prototype, "innerText", {
    configurable: true,
    get() {
      return (this.textContent || "")
        .replace(/[ \t]+/g, " ")
        .replace(/\n\s*\n/g, "\n")
        .trim();
    },
  });
  return dom;
}

function assert(cond, label) {
  if (!cond) {
    console.error(`FAIL — ${label}`);
    process.exit(1);
  }
  console.log(`ok — ${label}`);
}

// ─── A) Reader JS pass: plain-text View All → NO auto-click ──────
//
// This mirrors the LIVE incident shape: a quickbet summary with
// a plain-text "View All" span (no button / role=button wrapper).
// Before iter 308 the JS loop scanned button-like nodes only and
// recorded view_all_clicked=0 while legs stayed collapsed.  The
// new JS pass must COUNT candidate text nodes (so an operator
// can see Betway's drift) but MUST NOT click them from JS — the
// click is Python-only.
{
  const PROBE_BODY = extractEvaluateFrom("_read_slip_state", 2);
  const html = `<!doctype html><html><body>
    <main data-testid="quickbet">
      <input data-testid="wager-field" value="" />
      <div>2 Pick Parlay</div>
      <div data-testid="accumulator-price">-147</div>
      <div>Under, Sabadell</div>
      <span class="view-all-link">View All</span>
      <div>Wager (x1)</div>
      <div>$ 0.00</div>
      <button>Place Bet</button>
      <div>Total Returns</div>
      <div>$0.00</div>
      <div>Accept all future odds &amp; line changes?</div>
    </main>
  </body></html>`;
  const dom = mountDom(html);
  const before = dom.window.document.querySelectorAll("[data-testid='bet-name']").length;
  // The PROBE_BODY is an arrow function: ``() => { ... }``.
  // Invoke it directly rather than wrapping in another function.
  const out = dom.window.eval(`(${PROBE_BODY})()`);
  const after = dom.window.document.querySelectorAll("[data-testid='bet-name']").length;
  dom.window.close();

  // The View All span is NOT a button, but the JS counter must
  // still see it (plain text, child-less, "view all" case-ins).
  assert(typeof (out.diag || {}).view_all_candidates_js === "number",
         "A: diag records a candidate count field");
  assert((out.diag || {}).view_all_candidates_js >= 1,
         "A: the plain-text 'View All' span was counted (not clicked)");
  // Legs stay missing — status=unreadable + details_not_rendered.
  assert(out.status === "unreadable",
         "A: probe returns unreadable (JS never auto-expanded)");
  assert((out.diag || {}).reason === "details_not_rendered",
         "A: diag.reason=details_not_rendered (summary without legs)");
  assert(out.selection_count === null,
         "A: selection_count=null (never a false zero)");
  // And critically: the JS pass must NOT have mutated the DOM.
  assert(before === after,
         "A: JS probe did not inject/remove leg rows");
}

// ─── B) `_dismiss_promo_dialogs` — icon-only close heuristic ─────
//
// The helper's ``page.evaluate`` block (icon-only pass) must
// click:
//   * ``<button aria-label="Close">`` in a role=dialog
//   * ``<button><svg/></button>`` in a promo banner
//   * ``<button>×</button>`` in a toast
// and must NOT click a plain inline button on the event page.
{
  const PROMO_BODY = extractEvaluateFrom("_dismiss_promo_dialogs", 1);
  const html = `<!doctype html><html><body>
    <!-- Icon-only close buttons (SHOULD be clicked) -->
    <div role="dialog" data-testid="session-banner">
      <button aria-label="Close dialog" id="aria-close">unused</button>
    </div>
    <div class="PromoBanner" data-testid="promo-signup">
      <button id="svg-close"><svg width="12" height="12"></svg></button>
    </div>
    <div class="SpinfinityModal" aria-label="Spinfinity promo">
      <button id="x-close">×</button>
    </div>
    <!-- Must NOT be clicked: inline buttons OUTSIDE any dialog /
         banner / modal / toast container. -->
    <section data-testid="event-markets">
      <button id="market-btn">Close</button>
      <button id="odds-btn"><svg></svg></button>
    </section>
  </body></html>`;
  const dom = mountDom(html);
  // Track which buttons get clicked.
  const clicked = new Set();
  for (const id of ["aria-close", "svg-close", "x-close",
                    "market-btn", "odds-btn"]) {
    const el = dom.window.document.getElementById(id);
    el.addEventListener("click", () => clicked.add(id));
  }
  // The PROMO_BODY is an arrow function; invoke it directly.
  const n = dom.window.eval(`(${PROMO_BODY})()`);
  dom.window.close();

  assert(typeof n === "number",
         "B: icon-only pass returns a numeric click count");
  assert(clicked.has("aria-close"),
         "B: aria-label close button inside role=dialog was clicked");
  assert(clicked.has("svg-close"),
         "B: SVG-only close button inside .PromoBanner was clicked");
  assert(clicked.has("x-close"),
         "B: '×'-text close button inside .SpinfinityModal was clicked");
  assert(!clicked.has("market-btn"),
         "B: inline 'Close' button OUTSIDE any dialog was NOT clicked");
  assert(!clicked.has("odds-btn"),
         "B: inline SVG button OUTSIDE any dialog was NOT clicked");
  assert(n >= 3,
         `B: at least 3 icon-only closes were performed (got ${n})`);
}

console.log("\nAll iter308 quickbet View-All + icon-close tests passed.");
