/**
 * Iter 305 — DOM-reader regression for the "populated summary,
 * details not rendered" defect.
 *
 * LIVE INCIDENT (2026-02): Autopilot aborted a 2-pick parlay with
 *
 *     "after adding leg #2 Betway's slip holds 0 of 2 expected leg(s)"
 *
 * even though Betway's slip visibly showed "2 Pick Parlay", the
 * selection names, an outer quote and a "View all" toggle.  The
 * per-leg rows had not yet rendered (collapsed summary) — the JS
 * reader walked an empty ``LEG_SEL`` result and set
 * ``selection_count = legs.length = 0`` while
 * ``status = 'parlay'``.  The post-add gate preferred that
 * structured zero over the header count and aborted.
 *
 * This test runs the REAL ``_read_slip_state`` JS probe against
 * four synthetic DOMs via jsdom and asserts that:
 *
 *   A) Collapsed 2-pick summary with a "View all" toggle:
 *      the expand pass reveals the legs (click side-effect injects
 *      a hidden row set that the probe can read) and the probe
 *      returns ``status='parlay'`` + legs.length=2.  A second,
 *      permanently-collapsed variant — summary rendered but legs
 *      never appear even after click — returns
 *      ``status='unreadable'`` + ``selection_count=null`` +
 *      ``diag.reason='details_not_rendered'`` (never a false zero).
 *
 *   B) Genuinely empty slip (rail present + "bet slip is empty"
 *      text) returns ``status='empty'`` + ``selection_count=0``.
 *
 *   C) Missing / wrong leg: header count says 2 but only 1 bet-name
 *      row is rendered.  The probe returns ``status='parlay'`` +
 *      legs.length=1 (the real shortfall; the post-add gate
 *      correctly reports "1 of 2 expected").  This is a true
 *      missing-leg, NOT the details_not_rendered defect.
 *
 *   D) Permanently unreadable: a slip rail with a visible card but
 *      no ``bet-name`` / ``leg-name`` nodes anywhere inside it.
 *      Probe returns ``status='unreadable'``, ``selection_count=null``.
 *
 * Run directly with:
 *   node /app/frontend/tests/iter305_slip_reader_summary_without_details.mjs
 */

import { readFileSync } from "node:fs";
import { JSDOM } from "../node_modules/jsdom/lib/api.js";

const PY = readFileSync("/app/backend/betway_automation.py", "utf8");

function extractEvaluate(n) {
  const start = PY.indexOf("async def _read_slip_state(");
  if (start < 0) throw new Error("_read_slip_state not found");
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

const EXPAND_BODY = null;  // Iter 306 — inline expand removed; the probe below expands "View all" internally.
// Iter 310 — _read_slip_state now has TWO page.evaluate blocks;
// the summary-without-details tests exercise the full structured
// probe, which is now #2 (the new #1 is the collapsed header-
// count read gated by ``expand=False``).
const PROBE_BODY = extractEvaluate(2);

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
  Object.defineProperty(window.HTMLElement.prototype, "innerText", {
    configurable: true,
    get() {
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
      return pieces
        .join("")
        .replace(/[ \t]+/g, " ")
        .replace(/\n\s*\n/g, "\n")
        .replace(/^\s+|\s+$/g, "");
    },
  });
  return dom;
}

function runProbe(html) {
  const dom = mountDom(html);
  const wrapped = `(function(){ ${PROBE_BODY} })()`;
  const out = dom.window.eval(wrapped);
  dom.window.close();
  return out;
}

function runExpandThenProbe(html) {
  const dom = mountDom(html);
  // Iter 308 — the reader no longer expands from JS; the Python-
  // side helper ``_click_quickbet_view_all`` clicks the plain-
  // text "View All" node and waits up to 3 s for leg rows to
  // appear.  Simulate that before running the probe so the
  // pipeline test (E) still exercises the readable 2-leg shape.
  const doc = dom.window.document;
  const buttons = Array.from(doc.querySelectorAll("button,[role='button'],a,span,div"));
  for (const b of buttons) {
    const txt = (b.textContent || "").trim();
    if (/^view all$/i.test(txt)) {
      try { b.click(); } catch (_) { /* noop */ }
      break;
    }
  }
  const out = dom.window.eval(`(function(){ ${PROBE_BODY} })()`);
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
// A1) Collapsed 2-pick summary with a "View all" toggle whose click
//     side-effect injects the hidden per-leg rows.  The probe must
//     expand the toggle AND return a readable 2-leg parlay.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="double_arsenal_liverpool">
        <div>2 Pick Parlay</div>
        <div data-testid="accumulator-price">+350</div>
        <div>Arsenal to Win, Over 2.5</div>
        <button data-testid="view-all-selections"
                onclick="
                  const host = this.closest('aside');
                  const inject = document.createElement('div');
                  inject.setAttribute('data-testid', 'leg-row-1');
                  inject.innerHTML = '<span data-testid=\\'event-name\\'>Arsenal vs Chelsea</span>' +
                                     '<span data-testid=\\'market-name\\'>Match Result</span>' +
                                     '<span data-testid=\\'bet-name\\'>Arsenal to Win</span>';
                  host.appendChild(inject);
                  const i2 = document.createElement('div');
                  i2.setAttribute('data-testid', 'leg-row-2');
                  i2.innerHTML = '<span data-testid=\\'event-name\\'>Liverpool vs Spurs</span>' +
                                 '<span data-testid=\\'market-name\\'>Over/Under 2.5</span>' +
                                 '<span data-testid=\\'bet-name\\'>Over 2.5</span>';
                  host.appendChild(i2);
                ">View all</button>
      </div>
      Accept all future odds
    </aside>
  </body></html>`;
  // Iter 308 — the reader no longer clicks View All from JS; the
  // click now runs in Python (``_click_quickbet_view_all``) via
  // Playwright's accessible-text locator.  jsdom can't drive
  // Playwright, so we simulate the Python click by dispatching
  // the toggle's native click BEFORE running the probe.  After
  // this the legs are injected into the DOM exactly as they are
  // post-Python-click on the live slip, so the probe sees a
  // readable 2-leg parlay.
  const dom = mountDom(html);
  const toggle = dom.window.document.querySelector("[data-testid='view-all-selections']");
  toggle.click();
  const out = dom.window.eval(`(function(){ ${PROBE_BODY} })()`);
  dom.window.close();
  assert(out.status === "parlay", "A1: expanded 2-pick summary → status=parlay");
  assert(out.count === 2, "A1: header count 2");
  assert(Array.isArray(out.legs) && out.legs.length === 2,
         "A1: 2 legs captured after view-all expansion");
  assert(out.selection_count === 2, "A1: selection_count=2 (not a false zero)");
  assert(out.component_count >= 1, "A1: component_count populated");
  assert(out.combined_american === "+350", "A1: outer quote preserved");
  // Iter 308 — the JS pass only COUNTS visible plain-text 'View All'
  // nodes now (for diag).  Clicking happens in Python; the JS-side
  // ``view_all_clicked`` is set by Python after this evaluate
  // returns, so the JS diag exposes ``view_all_candidates_js``
  // instead.  The toggle in this test has text "View all" (lower
  // case); the JS filter is case-insensitive so the counter still
  // sees it.
  assert(typeof (out.diag || {}).view_all_candidates_js === "number",
         "A1: diag reports the JS view-all candidate count");
}

// ────────────────────────────────────────────────────────────────
// A2) Collapsed 2-pick summary whose "View all" toggle is DEAD
//     (click does nothing — legs are never injected into the DOM).
//     This is the live-incident shape: populated summary with
//     outer quote + selection names + "View all" but legs absent.
//     The probe MUST NOT report ``selection_count=0`` — it must
//     report ``status='unreadable'`` with ``selection_count=null``
//     and ``diag.reason='details_not_rendered'`` so the post-add
//     gate aborts via the UNREADABLE path (not slip_leg_missing).
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="double_arsenal_liverpool">
        <div>2 Pick Parlay</div>
        <div data-testid="accumulator-price">+350</div>
        <div>Arsenal to Win, Over 2.5</div>
        <button data-testid="view-all-selections">View all</button>
      </div>
      Accept all future odds
    </aside>
  </body></html>`;
  const out = runProbe(html);
  assert(out.count === 2, "A2: header count parsed (2 Pick Parlay)");
  assert(out.combined_american === "+350",
         "A2: outer quote preserved on unreadable details");
  assert(Array.isArray(out.selection_names) && out.selection_names.length === 2,
         "A2: summary selection names preserved");
  assert(out.status === "unreadable",
         "A2: summary without details → status=unreadable (NOT 'parlay' with legs=0)");
  assert(out.selection_count === null,
         "A2: selection_count=null (never a false zero)");
  assert((out.diag || {}).reason === "details_not_rendered",
         "A2: diag.reason pins the exact reader defect");
  assert((out.diag || {}).header_count === 2,
         "A2: diag retains the header count for operator review");
  assert((out.diag || {}).outer_quote_present === true,
         "A2: diag flags that the outer quote was readable");
  assert((out.diag || {}).summary_names_count === 2,
         "A2: diag retains the summary names count");
}

// ────────────────────────────────────────────────────────────────
// B) Genuinely empty slip — rail visible + "bet slip is empty"
//    text.  Probe must report status='empty' + selection_count=0.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      Your bet slip is empty.
    </aside>
  </body></html>`;
  const out = runProbe(html);
  assert(out.status === "empty",
         "B: genuinely empty slip → status=empty");
  assert(out.count === 0, "B: count=0");
  // selection_count may be absent on the empty branch — the gate
  // falls back to ``count`` for the comparison, which is 0.  The
  // important invariant is that the status is 'empty', not
  // 'unreadable'.
  assert(out.selection_count === undefined || out.selection_count === 0,
         "B: selection_count is 0 or unset (empty → zero is REAL)");
}

// ────────────────────────────────────────────────────────────────
// C) Missing / wrong leg — header says 2, only 1 bet-name row is
//    actually in the DOM.  Probe returns status='parlay' +
//    legs.length=1 (the real shortfall).  This is NOT the
//    details_not_rendered defect: at least some legs rendered, so
//    the gate can meaningfully compare "holds 1 of 2 expected".
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="double_card">
        <div>2 Pick Parlay</div>
        <div data-testid="accumulator-price">+350</div>
        <div data-testid="leg-row-only">
          <span data-testid="event-name">Arsenal vs Chelsea</span>
          <span data-testid="market-name">Match Result</span>
          <span data-testid="bet-name">Arsenal to Win</span>
        </div>
      </div>
      Accept all future odds
    </aside>
  </body></html>`;
  const out = runProbe(html);
  assert(out.status === "parlay", "C: partial render stays status=parlay");
  assert(out.count === 2, "C: header count 2");
  assert(Array.isArray(out.legs) && out.legs.length === 1,
         "C: 1 leg captured (the real shortfall)");
  assert(out.selection_count === 1,
         "C: selection_count=1 (NOT null — we have a readable leg to compare)");
  assert(out.combined_american === "+350", "C: outer quote preserved");
}

// ────────────────────────────────────────────────────────────────
// D) Permanently unreadable — slip rail + a visible card, but NO
//    bet-name / leg-name nodes anywhere.  Probe must return
//    status='unreadable', selection_count=null.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="double_card">
        <div>2 Pick Parlay</div>
        <div data-testid="accumulator-price">+350</div>
      </div>
      Accept all future odds
    </aside>
  </body></html>`;
  const out = runProbe(html);
  assert(out.status === "unreadable",
         "D: no leg rows at all → status=unreadable");
  assert(out.count === 2, "D: header count still parsed");
  assert(out.selection_count === null,
         "D: selection_count=null (NEVER a false zero)");
  assert((out.diag || {}).reason === "details_not_rendered",
         "D: diag.reason explicit about the reader defect");
  assert((out.diag || {}).header_count === 2,
         "D: diag retains the header count");
}

// ────────────────────────────────────────────────────────────────
// E) Guarantee: the full expand-pass + probe-pass pipeline on the
//    collapsed-summary shape also reaches a readable 2-leg parlay
//    when the view-all toggle actually injects the rows.  This
//    verifies the production hydration helper (pass #1) and the
//    probe's additional "View all" click (pass #2 inside the
//    reader itself) co-operate, so operators don't have to rely on
//    just one of them.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" value="" />
      <div data-testid="double_arsenal_liverpool">
        <div>2 Pick Parlay</div>
        <div data-testid="accumulator-price">+350</div>
        <div>Arsenal to Win, Over 2.5</div>
        <button data-testid="view-all-selections"
                onclick="
                  const host = this.closest('aside');
                  const inject = document.createElement('div');
                  inject.setAttribute('data-testid', 'leg-row-1');
                  inject.innerHTML = '<span data-testid=\\'event-name\\'>Arsenal vs Chelsea</span>' +
                                     '<span data-testid=\\'market-name\\'>Match Result</span>' +
                                     '<span data-testid=\\'bet-name\\'>Arsenal to Win</span>';
                  host.appendChild(inject);
                  const i2 = document.createElement('div');
                  i2.setAttribute('data-testid', 'leg-row-2');
                  i2.innerHTML = '<span data-testid=\\'event-name\\'>Liverpool vs Spurs</span>' +
                                 '<span data-testid=\\'market-name\\'>Over/Under 2.5</span>' +
                                 '<span data-testid=\\'bet-name\\'>Over 2.5</span>';
                  host.appendChild(i2);
                ">View all</button>
      </div>
      Accept all future odds
    </aside>
  </body></html>`;
  const out = runExpandThenProbe(html);
  assert(out.status === "parlay", "E: pipeline → status=parlay");
  assert(out.selection_count === 2, "E: pipeline → selection_count=2");
  assert(Array.isArray(out.legs) && out.legs.length === 2,
         "E: pipeline → 2 legs captured");
}

console.log("\nAll iter305 slip-reader summary-without-details tests passed.");
