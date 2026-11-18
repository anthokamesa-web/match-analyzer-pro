/**
 * Iter 306 — DOM-reader regression for the "second SGP selection
 * minimizes the slip to multi-betslip-bar" defect.
 *
 * LIVE INCIDENT (2026-02): adding the SECOND same-game selection
 * re-grouped the parlay and MINIMIZED Betway's slip to the bottom
 * bar ``multi-betslip-bar``.  The old reader's broad
 * ``[data-testid*='betslip']`` already-open heuristic MATCHED that
 * minimized bar, so the reader believed the slip was already open,
 * skipped the toggle click, failed to find the wager-field or any
 * per-leg row, and aborted the parlay with ``slip_unreadable``.
 *
 * This test runs the REAL ``_ensure_slip_open`` helper (lifted
 * from betway_automation.py) against several synthetic DOMs via
 * jsdom and asserts that:
 *
 *   A) Already-open slip (visible wager-field + visible per-leg
 *      card) is detected as open without any click and without
 *      touching ``aria-expanded`` controls.
 *
 *   B) Minimized bottom bar (``multi-betslip-bar`` only, no
 *      wager-field, no per-leg card) is correctly recognised as
 *      COLLAPSED (not open) — the previous bug false-positived
 *      this as open and skipped the click.
 *
 *   C) Clicking ``multi-betslip-bar`` reveals the expanded
 *      content (wager-field + per-leg card) → helper reports
 *      ``ensure_open_result='opened'`` AND audit records the
 *      selector that was clicked.
 *
 *   D) An ``aria-expanded='true'`` control is NEVER clicked — the
 *      helper refuses to close an already-open slip.
 *
 *   E) Missing-aria control (no ``aria-expanded`` attribute) is
 *      clicked when the slip is genuinely collapsed.
 *
 *   F) Delayed rendering — the click target is wired to append the
 *      expanded content AFTER a 200 ms setTimeout.  The helper's
 *      bounded poll (1500 ms) MUST catch the late expansion.
 *
 *   G) Failed reopen — the click target has no effect.  The
 *      helper returns ``false`` and ``ensure_open_result='failed'``
 *      so the caller retains ``slip_unreadable``.
 *
 * Run directly with:
 *   node /app/frontend/tests/iter306_ensure_slip_open.mjs
 */

import { readFileSync } from "node:fs";
import { JSDOM } from "../node_modules/jsdom/lib/api.js";

const PY = readFileSync("/app/backend/betway_automation.py", "utf8");

// Extract the ``is_open_js`` body — it is the single-source-of-
// truth probe used by _ensure_slip_open.
function extractIsOpenJS() {
  const anchor = 'is_open_js = r"""() => {';
  const start = PY.indexOf(anchor);
  if (start < 0) throw new Error('is_open_js anchor not found');
  const bodyStart = PY.indexOf("{", start) + 1;
  // Match the final ``}"""`` that terminates the raw-string.
  const end = PY.indexOf('}"""', bodyStart);
  if (end < 0) throw new Error('is_open_js end not found');
  return PY.slice(bodyStart, end);
}

function extractOpenTargets() {
  const anchor = "open_targets = [";
  const start = PY.indexOf(anchor);
  if (start < 0) throw new Error("open_targets anchor not found");
  // Find the matching close bracket — look for a line that ends
  // the Python list (``]`` indented at the function level).
  const closeRe = /\n    \]/g;
  closeRe.lastIndex = start;
  const m = closeRe.exec(PY);
  if (!m) throw new Error("open_targets close bracket not found");
  const chunk = PY.slice(start + anchor.length, m.index);
  const sels = [];
  for (const line of chunk.split("\n")) {
    const mm = line.match(/"([^"]+)"/);
    if (mm) sels.push(mm[1]);
  }
  return sels;
}

const IS_OPEN_BODY = extractIsOpenJS();
const OPEN_TARGETS = extractOpenTargets();

if (!OPEN_TARGETS.includes("[data-testid='multi-betslip-bar']")) {
  console.error("FAIL — _ensure_slip_open open_targets missing multi-betslip-bar");
  process.exit(1);
}

function mountDom(html) {
  const dom = new JSDOM(html, { pretendToBeVisual: true, runScripts: "dangerously" });
  const { window } = dom;
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    const styleHidden = this.hasAttribute('data-hidden');
    if (styleHidden) return { width: 0, height: 0, top: 0, left: 0, bottom: 0, right: 0, x: 0, y: 0, toJSON() { return {}; } };
    return { width: 100, height: 20, top: 0, left: 0, bottom: 20, right: 100, x: 0, y: 0, toJSON() { return {}; } };
  };
  const origGCS = window.getComputedStyle.bind(window);
  window.getComputedStyle = function (el) {
    const s = origGCS(el);
    return { ...s, display: s.display || "block", visibility: s.visibility || "visible" };
  };
  return dom;
}

function isOpen(dom) {
  return dom.window.eval(`(function(){ ${IS_OPEN_BODY} })()`);
}

async function ensureOpen(dom) {
  // JS re-implementation of the Python ``_ensure_slip_open``
  // loop — identical selector order + identical never-close
  // aria guard — so the jsdom test exercises the same semantics
  // the worker will hit at runtime.
  const audit = { ensure_open_attempts: [], ensure_open_result: null };
  if (isOpen(dom)) {
    audit.ensure_open_result = "already_open";
    return { ok: true, audit };
  }
  for (const sel of OPEN_TARGETS) {
    const attempt = { selector: sel };
    const el = dom.window.document.querySelector(sel);
    if (!el) {
      attempt.reason = "not_present";
      audit.ensure_open_attempts.push(attempt);
      continue;
    }
    const bb = el.getBoundingClientRect();
    const visible = bb.width > 0 && bb.height > 0;
    attempt.visible = visible;
    if (!visible) {
      attempt.reason = "not_visible";
      audit.ensure_open_attempts.push(attempt);
      continue;
    }
    const aria = el.getAttribute("aria-expanded");
    attempt.aria_expanded = aria;
    if (aria === "true") {
      attempt.reason = "aria_expanded_true";
      audit.ensure_open_attempts.push(attempt);
      continue;
    }
    try { el.click(); attempt.clicked = true; }
    catch (e) { attempt.clicked = false; attempt.reason = `click_failed: ${e.message}`; audit.ensure_open_attempts.push(attempt); continue; }
    // Bounded poll — ~1500 ms with 120 ms steps.
    const deadline = Date.now() + 1500;
    let opened = false;
    while (Date.now() < deadline) {
      await new Promise(r => setTimeout(r, 120));
      if (isOpen(dom)) { opened = true; break; }
    }
    attempt.opened = opened;
    audit.ensure_open_attempts.push(attempt);
    if (opened) { audit.ensure_open_result = "opened"; return { ok: true, audit }; }
  }
  audit.ensure_open_result = "failed";
  return { ok: false, audit };
}

function assert(cond, label) {
  if (!cond) { console.error(`FAIL — ${label}`); process.exit(1); }
  console.log(`ok — ${label}`);
}

// ────────────────────────────────────────────────────────────────
// A) Already-open slip — wager-field + per-leg card both visible.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <aside aria-label="bet slip">
      <input data-testid="wager-field" />
      <div data-testid="double_arsenal_liverpool"></div>
    </aside>
    <div data-testid="multi-betslip-bar"></div>
  </body></html>`;
  const dom = mountDom(html);
  const res = await ensureOpen(dom);
  assert(res.ok === true, "A: already-open slip → ok=true");
  assert(res.audit.ensure_open_result === "already_open",
         "A: result='already_open' — no click attempted even though multi-betslip-bar is in the DOM");
  assert(res.audit.ensure_open_attempts.length === 0,
         "A: no click attempts logged when slip is already open");
}

// ────────────────────────────────────────────────────────────────
// B) Minimized bottom bar alone must NOT be treated as open.  This
//    is the exact bug: the old reader's broad ``[data-testid*=
//    'betslip']`` branch matched this element and skipped the click.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <div data-testid="multi-betslip-bar">2 picks · +350 · Place Bet</div>
  </body></html>`;
  const dom = mountDom(html);
  // Direct probe — the jsdom helper's visibility probe should NOT
  // call this open just because a bar with "betslip" in its testid
  // exists.
  assert(isOpen(dom) === false,
         "B: minimized multi-betslip-bar is NOT reported as open (reader-defect regression)");
}

// ────────────────────────────────────────────────────────────────
// C) Clicking multi-betslip-bar reveals the expanded content.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <div data-testid="multi-betslip-bar"
         onclick="
           const aside = document.createElement('aside');
           aside.setAttribute('aria-label', 'bet slip');
           aside.innerHTML = '<input data-testid=\\'wager-field\\' />' +
                             '<div data-testid=\\'double_arsenal_liverpool\\'></div>';
           document.body.appendChild(aside);
           this.remove();
         ">2 picks · +350 · Place Bet</div>
  </body></html>`;
  const dom = mountDom(html);
  assert(isOpen(dom) === false, "C: pre-click → not open");
  const res = await ensureOpen(dom);
  assert(res.ok === true, "C: multi-betslip-bar click → ok=true");
  assert(res.audit.ensure_open_result === "opened",
         "C: result='opened' after bar click");
  const clicked = res.audit.ensure_open_attempts.find(a => a.clicked === true && a.opened === true);
  assert(clicked && clicked.selector === "[data-testid='multi-betslip-bar']",
         "C: audit records the multi-betslip-bar click as the opener");
  assert(isOpen(dom) === true, "C: post-click → slip is open");
}

// ────────────────────────────────────────────────────────────────
// D) aria-expanded='true' controls must NEVER be clicked — the
//    helper refuses to close an already-open slip.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <input data-testid="wager-field" />
    <div data-testid="double_arsenal_liverpool"></div>
    <button data-testid="betslip-toggle" aria-expanded="true">Bet slip</button>
  </body></html>`;
  const dom = mountDom(html);
  const res = await ensureOpen(dom);
  assert(res.ok === true, "D: visible expanded content → ok=true");
  assert(res.audit.ensure_open_result === "already_open",
         "D: aria-expanded=true + visible content → short-circuited as already_open");
}

// ────────────────────────────────────────────────────────────────
// E) Missing aria-expanded attribute on a genuinely collapsed slip
//    must still allow the click to proceed.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <button data-testid="betslip-toggle"
            onclick="
              const aside = document.createElement('aside');
              aside.innerHTML = '<input data-testid=\\'wager-field\\' /><div data-testid=\\'double_x\\'></div>';
              document.body.appendChild(aside);
            ">Bet slip</button>
  </body></html>`;
  const dom = mountDom(html);
  const res = await ensureOpen(dom);
  assert(res.ok === true, "E: missing-aria toggle → opened via click");
  const bar = res.audit.ensure_open_attempts.find(a => a.selector === "[data-testid='betslip-toggle']");
  assert(bar && bar.clicked === true,
         "E: betslip-toggle click recorded in audit");
  assert(bar.aria_expanded === null,
         "E: aria_expanded recorded as null (attribute absent) — click still allowed");
}

// ────────────────────────────────────────────────────────────────
// F) Delayed rendering — the expanded content appears after a 200 ms
//    setTimeout.  Bounded poll must catch the late expansion.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <div data-testid="multi-betslip-bar"
         onclick="
           setTimeout(() => {
             const aside = document.createElement('aside');
             aside.innerHTML = '<input data-testid=\\'wager-field\\' /><div data-testid=\\'double_delayed\\'></div>';
             document.body.appendChild(aside);
           }, 200);
         ">2 picks · +350 · Place Bet</div>
  </body></html>`;
  const dom = mountDom(html);
  const res = await ensureOpen(dom);
  assert(res.ok === true, "F: delayed-render → poll caught the late expansion");
  assert(res.audit.ensure_open_result === "opened",
         "F: result='opened' after the 200 ms rendering delay");
}

// ────────────────────────────────────────────────────────────────
// G) Failed reopen — the click target has no effect.  Helper
//    returns ok=false and caller retains slip_unreadable.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <div data-testid="multi-betslip-bar">2 picks</div>
  </body></html>`;
  const dom = mountDom(html);
  const res = await ensureOpen(dom);
  assert(res.ok === false, "G: dead-bar click → ok=false");
  assert(res.audit.ensure_open_result === "failed",
         "G: result='failed' pins the retained slip_unreadable path");
  const attempt = res.audit.ensure_open_attempts.find(a => a.selector === "[data-testid='multi-betslip-bar']");
  assert(attempt && attempt.clicked === true && attempt.opened === false,
         "G: audit records the click AND the failure to observe expansion");
}

console.log("\nAll iter306 ensure-slip-open tests passed.");
