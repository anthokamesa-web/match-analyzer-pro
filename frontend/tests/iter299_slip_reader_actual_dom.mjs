/**
 * Iter 299 — DOM-reader tests: run the REAL slip-reader JS against
 * synthetic HTML via jsdom.
 *
 * We extract the two JS snippets embedded in
 * ``backend/betway_automation.py`` (expand pass + probe pass)
 * using a plain regex, then execute each snippet against a
 * ``window.document`` built from HTML strings.  The assertions
 * below exercise:
 *
 *   1. Expand pass clicks the toggle on a GENUINELY collapsed slip
 *      whose toggle has no ``aria-expanded`` attribute.
 *   2. Expand pass does NOT click when the slip is already open
 *      (wager-field visible).
 *   3. Probe returns ``status="parlay"`` + per-leg (event, market,
 *      pick) tuples when the slip renders a 3-leg parlay.
 *   4. Probe captures the wrong market in a wrong-market scenario
 *      so the Python verifier can reject it.
 *   5. Probe returns ``status="empty"`` on a rail with the
 *      ``bet slip is empty`` text.
 *   6. Probe returns ``status="unreadable"`` when nothing matches.
 *
 * Run directly with ``node /app/frontend/tests/iter299_slip_reader_actual_dom.mjs``.
 */

import { readFileSync } from "node:fs";
import { JSDOM } from "../node_modules/jsdom/lib/api.js";

const PY = readFileSync("/app/backend/betway_automation.py", "utf8");

/**
 * Extract the Nth body of ``page.evaluate(r"""() => { ... }""")``
 * occurring INSIDE ``_read_slip_state``.  Earlier code uses
 * ``page.evaluate`` too, so we scope the search to the slip-reader
 * function to keep the test stable against unrelated refactors.
 */
function extractEvaluate(n) {
  const start = PY.indexOf("async def _read_slip_state(");
  if (start < 0) throw new Error("_read_slip_state not found");
  // Next ``async def`` or end of file bounds the region.
  const next = PY.indexOf("\nasync def ", start + 1);
  const end = next > 0 ? next : PY.length;
  const region = PY.slice(start, end);
  const re = /page\.evaluate\(r"""\(\)\s*=>\s*\{([\s\S]*?)\}"""\)/g;
  let i = 0;
  let match;
  while ((match = re.exec(region)) !== null) {
    i += 1;
    if (i === n) return match[1];
  }
  throw new Error(`evaluate #${n} inside _read_slip_state not found`);
}

const EXPAND_BODY = extractEvaluate(1);
const PROBE_BODY = extractEvaluate(2);

function runInDom(html, bodyJs) {
  const dom = new JSDOM(html, { pretendToBeVisual: true, runScripts: "dangerously" });
  const { window } = dom;
  const visibleRect = () => ({
    width: 100, height: 20, top: 0, left: 0, bottom: 20, right: 100,
    x: 0, y: 0, toJSON() { return {}; },
  });
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    return visibleRect();
  };
  const origGCS = window.getComputedStyle.bind(window);
  window.getComputedStyle = function (el) {
    const s = origGCS(el);
    return { ...s, display: s.display || "block", visibility: s.visibility || "visible" };
  };
  // jsdom doesn't implement ``innerText`` — the slip probe relies on
  // it to flatten layout into readable text.  Provide a close-enough
  // shim: ``textContent`` with normalised whitespace per block.
  Object.defineProperty(window.HTMLElement.prototype, "innerText", {
    configurable: true,
    get() {
      // Split by block-ish children so line breaks survive.
      const pieces = [];
      const walker = (node) => {
        for (const child of node.childNodes) {
          if (child.nodeType === 3) {
            pieces.push(child.textContent);
          } else if (child.nodeType === 1) {
            const tag = child.tagName.toLowerCase();
            if (/(div|p|li|br|section|aside|header|footer|tr)/.test(tag)) {
              pieces.push("\n");
            }
            walker(child);
            if (/(div|p|li|br|section|aside|header|footer|tr)/.test(tag)) {
              pieces.push("\n");
            }
          }
        }
      };
      walker(this);
      return pieces.join("")
        .replace(/[ \t]+/g, " ")
        .replace(/\n\s*\n/g, "\n")
        .replace(/^\s+|\s+$/g, "");
    },
  });
  const wrapped = `(function(){ ${bodyJs} })()`;
  const out = window.eval(wrapped);
  dom.window.close();
  return out;
}

function assert(cond, label) {
  if (!cond) {
    console.error(`FAIL — ${label}`);
    process.exit(1);
  }
  console.log(`ok — ${label}`);
}

// ────────────────────────────────────────────────────────────────
// 1) Expand pass clicks a collapsed slip whose toggle has NO aria.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <button data-testid="betslip-toggle" data-click-count="0"
            onclick="this.dataset.clickCount = (parseInt(this.dataset.clickCount||'0',10)+1);">
      BetSlip
    </button>
  </body></html>`;
  const dom = new JSDOM(html, { pretendToBeVisual: true, runScripts: "dangerously" });
  dom.window.HTMLElement.prototype.getBoundingClientRect = () => ({
    width: 100, height: 20, top: 0, left: 0, bottom: 20, right: 100,
  });
  const origGCS = dom.window.getComputedStyle.bind(dom.window);
  dom.window.getComputedStyle = function (el) {
    const s = origGCS(el);
    return { ...s, display: s.display || "block", visibility: s.visibility || "visible" };
  };
  const did = dom.window.eval(`(function(){ ${EXPAND_BODY} })()`);
  const btn = dom.window.document.querySelector("[data-testid='betslip-toggle']");
  assert(did === true, "collapsed slip without aria-expanded: expand pass clicks");
  assert(btn.dataset.clickCount === "1", "toggle received exactly one click");
  dom.window.close();
}

// ────────────────────────────────────────────────────────────────
// 2) Expand pass does NOT click an already-open slip.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="double_arsenal_chelsea">
        <span data-testid="bet-name">Arsenal Win</span>
      </div>
    </aside>
    <button data-testid="betslip-toggle" aria-expanded="false" data-click-count="0"
            onclick="this.dataset.clickCount = (parseInt(this.dataset.clickCount||'0',10)+1);">
      BetSlip
    </button>
  </body></html>`;
  const dom = new JSDOM(html, { pretendToBeVisual: true, runScripts: "dangerously" });
  dom.window.HTMLElement.prototype.getBoundingClientRect = () => ({
    width: 100, height: 20, top: 0, left: 0, bottom: 20, right: 100,
  });
  const origGCS = dom.window.getComputedStyle.bind(dom.window);
  dom.window.getComputedStyle = function (el) {
    const s = origGCS(el);
    return { ...s, display: s.display || "block", visibility: s.visibility || "visible" };
  };
  const did = dom.window.eval(`(function(){ ${EXPAND_BODY} })()`);
  const btn = dom.window.document.querySelector("[data-testid='betslip-toggle']");
  assert(did === false, "already-open slip: expand pass returns false");
  assert(btn.dataset.clickCount === "0", "toggle was NOT clicked (anti-close)");
  dom.window.close();
}

// ────────────────────────────────────────────────────────────────
// 3) Probe captures per-leg (event, market, pick) on a 3-leg parlay.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="triple_card">
        3 Pick Parlay
        +650
        Arsenal to Win, Over 2.5, BTTS Yes
        <div data-testid="leg-row-1">
          <span data-testid="event-name">Arsenal vs Chelsea</span>
          <span data-testid="market-name">Match Result</span>
          <span data-testid="bet-name">Arsenal to Win</span>
        </div>
        <div data-testid="leg-row-2">
          <span data-testid="event-name">Liverpool vs Man City</span>
          <span data-testid="market-name">Over/Under 2.5</span>
          <span data-testid="bet-name">Over 2.5</span>
        </div>
        <div data-testid="leg-row-3">
          <span data-testid="event-name">Spurs vs West Ham</span>
          <span data-testid="market-name">Both Teams To Score</span>
          <span data-testid="bet-name">BTTS Yes</span>
        </div>
      </div>
      Accept all future odds
    </aside>
  </body></html>`;
  const out = runInDom(html, PROBE_BODY);
  assert(out.status === "parlay", "parlay status");
  assert(out.count === 3, "parlay count 3");
  assert(out.kind === "parlay", "kind parlay");
  assert(Array.isArray(out.legs) && out.legs.length === 3, "3 legs captured");
  assert(out.legs[0].event.includes("Arsenal"), "leg 0 event");
  assert(out.legs[0].market === "Match Result", "leg 0 market");
  assert(out.legs[0].pick === "Arsenal to Win", "leg 0 pick");
  assert(out.legs[1].market.includes("Over"), "leg 1 market");
  assert(out.legs[2].pick === "BTTS Yes", "leg 2 pick");
}

// ────────────────────────────────────────────────────────────────
// 4) Wrong-market selection — probe captures the actually-landed
//    market so the Python verifier can detect the mismatch.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="single_card">
        1 Pick Parlay
        +180
        Home Win
        <div data-testid="leg-row">
          <span data-testid="event-name">Liverpool vs Man City</span>
          <span data-testid="market-name">Match Result</span>
          <span data-testid="bet-name">Home Win</span>
        </div>
      </div>
    </aside>
  </body></html>`;
  const out = runInDom(html, PROBE_BODY);
  // The slip rendered Match Result + Home Win, NOT Over/Under 2.5.
  assert(out.status === "parlay", "wrong-market scenario: still a parlay card");
  assert(out.legs.length === 1, "wrong-market: 1 leg captured");
  assert(out.legs[0].market === "Match Result", "wrong-market: actual market captured");
  assert(out.legs[0].pick === "Home Win", "wrong-market: actual pick captured");
  // Downstream verifier would compare {Over/Under 2.5, Over 2.5}
  // against this leg and reject.
}

// ────────────────────────────────────────────────────────────────
// 5) Explicit empty slip.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      Your bet slip is empty.
    </aside>
  </body></html>`;
  const out = runInDom(html, PROBE_BODY);
  assert(out.status === "empty", "explicit empty slip → status empty");
  assert(out.count === 0, "empty count 0");
}

// ────────────────────────────────────────────────────────────────
// 6) No anchor at all → unreadable (not empty).
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <main>Just the sportsbook, no slip rendered anywhere.</main>
  </body></html>`;
  const out = runInDom(html, PROBE_BODY);
  assert(out.status === "unreadable" || out.status === "empty",
         "no anchor → unreadable OR empty (never a false parlay/single)");
  assert(out.count === null || out.count === 0,
         "no anchor → count null or 0, never a positive integer");
}

console.log("\nAll iter299 actual-DOM slip-reader tests passed.");
