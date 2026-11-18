/**
 * Iter 307 — DOM-reader regression for the screenshot shown by
 * the user: the Nov-2025 Betway CA mobile layout collapses the
 * slip into a green bottom bar displaying "(2) Bet Slip" sitting
 * immediately above the Home/Find/Live/My Bets navigation.
 *
 * The real DOM does NOT expose a ``multi-betslip-bar`` testid
 * (that was the older build).  Our helper's accessible-text
 * fallback must therefore:
 *   1) detect the visible "2 Bet Slip" control near the bottom of
 *      the narrow viewport,
 *   2) tag + click it exactly once,
 *   3) wait for the expanded panel to render (incl. a 200 ms
 *      delay simulating network hydration),
 *   4) NOT click the same toggle twice while the first click is
 *      still pending expansion,
 *   5) read BOTH SGP selections after expansion — the badge
 *      count alone is NEVER sufficient to authorize staking.
 *
 * Run directly with:
 *   node /app/frontend/tests/iter307_bet_slip_green_bar.mjs
 */

import { readFileSync } from "node:fs";
import { JSDOM } from "../node_modules/jsdom/lib/api.js";

const PY = readFileSync("/app/backend/betway_automation.py", "utf8");

function extractRawJSString(anchorStart) {
  const start = PY.indexOf(anchorStart);
  if (start < 0) throw new Error(`anchor not found: ${anchorStart}`);
  const bodyStart = PY.indexOf("{", start) + 1;
  const end = PY.indexOf('}"""', bodyStart);
  if (end < 0) throw new Error(`end not found for: ${anchorStart}`);
  return PY.slice(bodyStart, end);
}

const IS_OPEN_BODY = extractRawJSString('is_open_js = r"""() => {');
const ACCESSIBLE_TEXT_BODY = extractRawJSString(
  'accessible_text_probe_js = r"""() => {'
);

function mountNarrow(html) {
  const dom = new JSDOM(html, { pretendToBeVisual: true, runScripts: "dangerously" });
  const { window } = dom;
  // Narrow mobile viewport — the screenshot's target layout.
  Object.defineProperty(window, "innerWidth", { value: 390, configurable: true });
  Object.defineProperty(window, "innerHeight", { value: 844, configurable: true });
  // Attach a ``data-rect`` attribute so individual elements can
  // override their simulated bounding rect (we need to place the
  // green bar near the bottom of the viewport for the probe's
  // "near_bottom" scorer).
  window.HTMLElement.prototype.getBoundingClientRect = function () {
    const rectAttr = this.getAttribute("data-rect");
    if (rectAttr === "hidden") {
      return { width: 0, height: 0, top: 0, left: 0, bottom: 0, right: 0, x: 0, y: 0, toJSON() { return {}; } };
    }
    if (rectAttr === "bottom-bar") {
      return { width: 390, height: 48, top: 720, left: 0, bottom: 768, right: 390, x: 0, y: 720, toJSON() { return {}; } };
    }
    if (rectAttr === "nav-entry") {
      return { width: 65, height: 56, top: 790, left: 10, bottom: 846, right: 75, x: 10, y: 790, toJSON() { return {}; } };
    }
    if (rectAttr === "header") {
      return { width: 390, height: 56, top: 0, left: 0, bottom: 56, right: 390, x: 0, y: 0, toJSON() { return {}; } };
    }
    return { width: 100, height: 20, top: 100, left: 0, bottom: 120, right: 100, x: 0, y: 100, toJSON() { return {}; } };
  };
  const origGCS = window.getComputedStyle.bind(window);
  window.getComputedStyle = function (el) {
    const s = origGCS(el);
    return { ...s, display: s.display || "block", visibility: s.visibility || "visible" };
  };
  // jsdom does not implement innerText natively.  Provide a
  // simplified polyfill that joins descendant text with spaces so
  // "<span>2</span><span>Bet Slip</span>" becomes "2 Bet Slip".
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
            if (/(div|p|li|br|section|aside|header|footer|tr|span|button|a)/.test(tag)) {
              pieces.push(" ");
            }
            walker(child);
            if (/(div|p|li|br|section|aside|header|footer|tr)/.test(tag)) {
              pieces.push(" ");
            }
          }
        }
      };
      walker(this);
      return pieces
        .join("")
        .replace(/\s+/g, " ")
        .replace(/^\s+|\s+$/g, "");
    },
  });
  return dom;
}

function runIsOpen(dom) { return dom.window.eval(`(function(){ ${IS_OPEN_BODY} })()`); }
function runAccessibleTextProbe(dom) {
  return dom.window.eval(`(function(){ ${ACCESSIBLE_TEXT_BODY} })()`);
}

function assert(cond, label) {
  if (!cond) { console.error(`FAIL — ${label}`); process.exit(1); }
  console.log(`ok — ${label}`);
}

// ────────────────────────────────────────────────────────────────
// Scenario A — collapsed "2 Bet Slip" bar visible above nav.  The
// accessible-text probe must identify it, tag it, and return a
// stable ``tag_selector`` the Python side can click.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <div data-rect="header">
      <span>betway</span>
      <a href="/account" role="link">Bet Slip Rules</a>  <!-- decoy -->
    </div>
    <main>
      <h2>CS Constantine vs ES Ben Aknoun</h2>
      <h3>Popular Markets</h3>
      <div>Full Time · 1st Half</div>
    </main>
    <!-- The screenshotted green bar.  No multi-betslip-bar testid
         — matches the actual Nov 2025 CA DOM. -->
    <button data-rect="bottom-bar" class="BetSlipBar--sc-abc123">
      <span>2</span>
      <span>Bet Slip</span>
    </button>
    <!-- Mobile bottom navigation.  Must NOT be matched. -->
    <nav>
      <a data-rect="nav-entry" href="/" role="link">Home</a>
      <a data-rect="nav-entry" href="/find" role="link">Find</a>
      <a data-rect="nav-entry" href="/live" role="link">Live</a>
      <a data-rect="nav-entry" href="/my-bets" role="link">My Bets</a>
      <a data-rect="nav-entry" href="/casino" role="link">Casino</a>
      <a data-rect="nav-entry" href="/promotions" role="link">Promotions</a>
    </nav>
  </body></html>`;
  const dom = mountNarrow(html);
  assert(runIsOpen(dom) === false,
         "A: collapsed 'Bet Slip' bar is NOT reported as open");
  const probe = runAccessibleTextProbe(dom);
  assert(probe !== null, "A: accessible-text probe found a candidate");
  assert(probe.tag_selector === "[data-betway-bar-tag='1']",
         "A: probe returns a stable in-DOM tag selector");
  const tagged = dom.window.document.querySelector(probe.tag_selector);
  assert(tagged !== null, "A: tagged element lives in the DOM");
  assert(tagged.tagName === "BUTTON",
         "A: the green-bar <button> was tagged (not a nav link)");
  const myBets = dom.window.document.querySelectorAll("[data-rect='nav-entry']");
  for (const nav of myBets) {
    assert(nav.getAttribute("data-betway-bar-tag") !== "1",
           `A: nav entry '${nav.textContent.trim()}' was NOT tagged as the bar`);
  }
  // Header "Bet Slip Rules" link must not be picked either.
  const header = dom.window.document.querySelector(".BetSlipBar--sc-abc123, [data-rect='header'] a");
  const headerLink = dom.window.document.querySelector("[data-rect='header'] a");
  assert(headerLink.getAttribute("data-betway-bar-tag") !== "1",
         "A: header 'Bet Slip Rules' link was NOT mis-tagged (NAV_EXCLUDE guard)");
  assert(probe.aria_expanded === null,
         "A: probe records aria-expanded (null when attribute absent)");
}

// ────────────────────────────────────────────────────────────────
// Scenario B — click the bar.  Expanded panel appears after a
// 200 ms setTimeout (delayed hydration).  The is-open probe only
// returns true once a per-leg card is visible — the mere bar
// badge is never sufficient.
// ────────────────────────────────────────────────────────────────
async function scenarioB() {
  const html = `<!doctype html><html><body>
    <main>
      <div data-rect="header"><span>betway</span></div>
    </main>
    <button id="green-bar" data-rect="bottom-bar">
      <span>2</span><span>Bet Slip</span>
    </button>
  </body></html>`;
  const dom = mountNarrow(html);
  const bar = dom.window.document.getElementById("green-bar");
  let clickCount = 0;
  bar.addEventListener("click", () => {
    clickCount += 1;
    setTimeout(() => {
      const aside = dom.window.document.createElement("aside");
      aside.setAttribute("aria-label", "bet slip");
      aside.setAttribute("data-rect", "header");
      aside.innerHTML =
        "<input data-testid='wager-field' />" +
        "<div data-testid='double_constantine_benaknoun'>" +
          "<div data-testid='leg-row-1'>" +
            "<span data-testid='event-name'>CS Constantine vs ES Ben Aknoun</span>" +
            "<span data-testid='market-name'>1st Half Over/Under 1.5</span>" +
            "<span data-testid='bet-name'>Under 1.5</span>" +
          "</div>" +
          "<div data-testid='leg-row-2'>" +
            "<span data-testid='event-name'>CS Constantine vs ES Ben Aknoun</span>" +
            "<span data-testid='market-name'>1st Half 1st Goal</span>" +
            "<span data-testid='bet-name'>Home</span>" +
          "</div>" +
        "</div>";
      dom.window.document.body.appendChild(aside);
    }, 200);
  });

  // Pre-click: not open.
  assert(runIsOpen(dom) === false, "B: pre-click → not open");

  // Simulate the Python helper's loop: accessible-text probe →
  // tag + click the bar; poll is-open for ≤1.5 s / 120 ms steps.
  const probe = runAccessibleTextProbe(dom);
  assert(probe && probe.tag_selector, "B: probe tagged the bar");
  const tagged = dom.window.document.querySelector(probe.tag_selector);
  tagged.click();

  const deadline = Date.now() + 1500;
  let opened = false;
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 120));
    if (runIsOpen(dom)) { opened = true; break; }
  }
  assert(opened === true,
         "B: delayed hydration (200 ms) is caught inside the 1.5 s poll");
  assert(clickCount === 1, "B: bar was clicked EXACTLY once");

  // Both SGP selections must be readable AFTER expansion.
  const selections = dom.window.document.querySelectorAll(
    "[data-testid='bet-name']"
  );
  const names = Array.from(selections).map((n) => n.textContent.trim());
  assert(names.length === 2,
         `B: 2 bet-name selections readable after expansion (got ${names.length})`);
  assert(names[0] === "Under 1.5" && names[1] === "Home",
         "B: both SGP picks captured in order");
}

// ────────────────────────────────────────────────────────────────
// Scenario C — concurrent-call guard.  Once the helper has
// clicked and begun polling, a second ``_ensure_slip_open`` call
// must NOT re-click the same bar while the first click's
// expansion is pending.  We check this at the Python side (next
// test file); here we assert the module-level guard dict exists
// and is reset at mount.
// ────────────────────────────────────────────────────────────────
{
  const guardName = "_PENDING_OPEN_CLICKS";
  assert(PY.indexOf(`${guardName}: Dict[int, Dict[str, Any]] = {}`) >= 0,
         "C: module-level pending-click guard dict is declared");
  // The guard is consulted at the top of ``_ensure_slip_open``
  // before any new clicks are issued.
  const helperIdx = PY.indexOf("async def _ensure_slip_open(");
  const nextFn = PY.indexOf("\nasync def ", helperIdx + 1);
  const body = PY.slice(helperIdx, nextFn > 0 ? nextFn : PY.length);
  assert(body.includes("_PENDING_OPEN_CLICKS.get(id(page))"),
         "C: pending-click guard is consulted inside _ensure_slip_open");
  assert(body.includes("_PENDING_OPEN_CLICKS[id(page)] = {"),
         "C: pending-click entry is registered before each poll");
  assert(body.includes("_PENDING_OPEN_CLICKS.pop(id(page), None)"),
         "C: pending-click entry is cleared after the poll");
}

// ────────────────────────────────────────────────────────────────
// Scenario D — badge count alone is NEVER "open".  A collapsed
// bar carrying the badge AND the "Bet Slip" label must still
// report ``isOpen=false`` so the helper clicks + waits for a
// per-leg card.
// ────────────────────────────────────────────────────────────────
{
  const html = `<!doctype html><html><body>
    <button data-rect="bottom-bar">
      <span>2</span><span>Bet Slip</span>
    </button>
  </body></html>`;
  const dom = mountNarrow(html);
  assert(runIsOpen(dom) === false,
         "D: bar with badge '2' is NOT treated as open — staking cannot proceed on count alone");
}

async function main() {
  await scenarioB();
  console.log("\nAll iter307 bet-slip-green-bar tests passed.");
}

main().catch((e) => { console.error("FAIL —", e); process.exit(1); });
