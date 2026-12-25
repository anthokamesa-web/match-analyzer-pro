// Named DOM actions for ``bridge.exec``.  MV3 forbids eval/new Function,
// so the Companion sends an action NAME + JSON args and the service
// worker passes one of these functions to chrome.scripting.executeScript.
//
// Each function is serialised by Chrome and run in the attached tab's
// ISOLATED world, so it must be fully self-contained: no references to
// anything outside its own body.

// Click the first visible element matched by a locator.  A locator is a
// CSS string, or {css, text} where text is a case-insensitive
// textContent substring filter.
export function clickFirst({ locators = [] } = {}) {
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  for (const loc of locators) {
    const css  = (typeof loc === "string") ? loc : (loc && loc.css);
    const text = (typeof loc === "object" && loc) ? (loc.text || "") : "";
    if (!css) continue;
    let nodes = [];
    try { nodes = Array.from(document.querySelectorAll(css)); }
    catch (e) { continue; }
    for (const el of nodes) {
      if (!visible(el)) continue;
      if (text) {
        const t = (el.textContent || "").trim().toLowerCase();
        if (!t.includes(text.toLowerCase())) continue;
      }
      el.click();
      return { ok: true, css, text };
    }
  }
  return { ok: false };
}

// Fill the first element matched by a selector with value.
export function fillFirst({ selectors = [], value = "" } = {}) {
  for (const sel of selectors) {
    let el = null;
    try { el = document.querySelector(sel); }
    catch (e) { continue; }
    if (!el) continue;
    el.focus();
    if ("value" in el) {
      el.value = value;
    } else {
      el.textContent = value;
    }
    el.dispatchEvent(new Event("input",  { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    return { ok: true, selector: sel };
  }
  return { ok: false };
}

// Trimmed text (or input value) of the first non-empty selector match.
export function textFirst({ selectors = [] } = {}) {
  for (const sel of selectors) {
    let el = null;
    try { el = document.querySelector(sel); }
    catch (e) { continue; }
    if (!el) continue;
    const v = ("value" in el && el.value != null)
      ? String(el.value)
      : (el.textContent || "");
    const t = v.trim();
    if (t) return t;
  }
  return null;
}

// Betway event-card finder — same scoring as run_betway_parlay's
// _js_find_event: every side (home / away) must match the text around
// an /event/ link; best total wins.  Falls back to clicking the card's
// "More Bets" link (cards without <a href>) and returns "__JS_CLICKED__".
export function findEventHref({ sides = [] } = {}) {
  if (!sides.length) return null;
  const norm = (s) => (s || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ");
  const sideScore = (side, txt) => {
    const alts = side.alts || [side.full];
    for (const a of alts) {
      if (a && txt.includes(a)) return 3;
    }
    for (const t of side.tokens || []) {
      if (t && txt.includes(t)) return 1;
    }
    return 0;
  };
  let best = { score: 0, href: null };
  for (const a of Array.from(document.querySelectorAll("a[href*='/event/']"))) {
    let p = a;
    for (let i = 0; i < 6; i++) {
      p = p.parentElement;
      if (!p) break;
      const raw = (p.innerText || "").slice(0, 400);
      if (raw.length < 10) continue;
      const txt = " " + norm(raw) + " ";
      const scores = sides.map((s) => sideScore(s, txt));
      if (scores.every((s) => s > 0)) {
        const total = scores.reduce((x, y) => x + y, 0);
        if (total > best.score) best = { score: total, href: a.getAttribute("href") };
        break;
      }
    }
  }
  if (best.href) return best.href;
  let card = { score: 0, el: null };
  for (const c of Array.from(document.querySelectorAll('[class*="eventBaseCard"]'))) {
    const raw = (c.innerText || "").slice(0, 400);
    if (raw.length < 10) continue;
    const txt = " " + norm(raw) + " ";
    const scores = sides.map((s) => sideScore(s, txt));
    if (scores.every((s) => s > 0)) {
      const total = scores.reduce((x, y) => x + y, 0);
      if (total > card.score) card = { score: total, el: c };
    }
  }
  if (!card.el) return null;
  const more = card.el.querySelector('[data-testid="event-table-market-link"]');
  try { (more || card.el).click(); } catch (e) { return null; }
  return "__JS_CLICKED__";
}

// Scroll the page (and Betway's inner scroll containers) down by one
// step and return the document height, so the bridge can stop once the
// hub page stops growing.
export function scrollPage() {
  window.scrollBy(0, 1500);
  const els = document.querySelectorAll('#app-main-content, [class*="scrollContainer"]');
  let h = (document.scrollingElement || document.documentElement).scrollHeight;
  for (const e of els) {
    try { e.scrollBy(0, 1500); h += e.scrollHeight; } catch (_) {}
  }
  return h;
}

// Click an outcome INSIDE a named market section (Browserless parity):
// find the market header by label, pick the Full Time / 1st Half
// sub-tab, expand the section if it is collapsed, then click the
// outcome by name (whole-word) or by position.  Betway shows only the
// odds on 1X2 / Draw No Bet / Double Chance buttons, so position is
// the reliable match there.  Returns {pending:true} after a tab or
// expand click so the caller retries once the section re-renders.
export function clickMarketOutcome({ labels = [], variants = [], pos = null, half = false } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const norm = (s) => (s || "").replace(/\s+/g, " ").trim().toLowerCase();
  const HDR = "[data-testid='table-header'], button, [role='button'], h2, h3, h4, header";
  const headers = Array.from(document.querySelectorAll(HDR)).filter(visible);
  let header = null;
  for (const strict of [true, false]) {
    for (const lab of labels) {
      const l = norm(lab);
      if (!l) continue;
      header = headers.find((h) => {
        const t = norm(h.innerText || h.textContent);
        return strict ? t === l : t.startsWith(l);
      });
      if (header) break;
    }
    if (header) break;
  }
  if (!header) return { ok: false, reason: "market_not_found" };
  const section = header.closest("[data-testid='market-table-section'], section");
  if (!section) return { ok: false, reason: "market_not_found" };

  const tabIds = half ? ["1st half", "1st half-link"] : ["full time", "full time-link"];
  let tab = null;
  for (const id of tabIds) {
    tab = Array.from(section.querySelectorAll(`[data-testid='${id}']`)).find(visible) || null;
    if (tab) break;
  }
  if (half && !tab) return { ok: false, reason: "ht_tab_not_found" };
  if (tab) {
    const active = tab.getAttribute("aria-selected") === "true"
      || /\b(active|selected|current)\b/i.test(String(tab.className || ""));
    if (!active) { tab.click(); return { ok: false, reason: "tab_switched", pending: true }; }
  }

  let outs = Array.from(section.querySelectorAll("[data-testid='outcome']")).filter(visible);
  if (!outs.length && header.getAttribute("aria-expanded") !== "true") {
    header.click();
    return { ok: false, reason: "expanding", pending: true };
  }
  if (!outs.length) {
    outs = Array.from(section.querySelectorAll("button, [role='button']")).filter((el) =>
      visible(el) && el !== header && !header.contains(el)
      && !/half|full time/i.test(el.getAttribute("data-testid") || "")
      && /\d+\.\d+/.test(el.textContent || ""));
  }
  if (!outs.length) return { ok: false, reason: "no_outcomes" };

  const name = (el) => norm(el.getAttribute("data-outcomename") || el.getAttribute("aria-label")
                           || el.innerText || el.textContent);
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  for (const v of variants) {
    const w = norm(v);
    if (!w) continue;
    const re = new RegExp("(^|[^a-z0-9])" + esc(w) + "([^a-z0-9]|$)");
    const hit = outs.find((el) => re.test(name(el)));
    if (hit) {
      hit.scrollIntoView({ block: "center" });
      hit.click();
      return { ok: true, via: "name", name: name(hit) };
    }
  }
  if (Number.isInteger(pos) && pos >= 0 && pos < outs.length) {
    const el = outs[pos];
    el.scrollIntoView({ block: "center" });
    el.click();
    return { ok: true, via: "position", pos, name: name(el) };
  }
  return { ok: false, reason: "outcome_not_in_market", count: outs.length };
}

// Click the slip's wager field the way a person does (Browserless
// parity).  With 2+ legs, prefer the field inside the smallest
// "Pick Parlay" / "Bet Builder" container so a Singles field is not
// used by mistake.
export function focusStake({ selectors = [], multi = false } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  let el = null;
  if (multi) {
    const fields = Array.from(document.querySelectorAll("[data-testid='wager-field']")).filter(visible);
    const cands = new Set();
    for (const f of fields) {
      for (let p = f.parentElement; p && p !== document.body; p = p.parentElement) cands.add(p);
    }
    const re = /\b(\d+\s*)?pick parlay\b|\bbet builder\b/i;
    const area = (n) => { const r = n.getBoundingClientRect(); return r.width * r.height; };
    const cs = Array.from(cands).filter((c) => visible(c) && re.test(c.innerText || ""))
      .sort((a, b) => area(a) - area(b));
    for (const c of cs) {
      el = fields.find((f) => c.contains(f)) || null;
      if (el) break;
    }
  }
  if (!el) {
    for (const s of selectors) {
      let ns = [];
      try { ns = Array.from(document.querySelectorAll(s)); } catch (e) { continue; }
      el = ns.find(visible) || null;
      if (el) break;
    }
  }
  if (!el) return { ok: false };
  el.scrollIntoView({ block: "center" });
  for (const t of ["pointerdown", "mousedown", "pointerup", "mouseup"]) {
    el.dispatchEvent(new MouseEvent(t, { bubbles: true, cancelable: true }));
  }
  el.click();
  if (typeof el.focus === "function") el.focus();
  return { ok: true, testid: el.getAttribute("data-testid") || el.tagName.toLowerCase() };
}

// Tap one key on Betway's on-screen stake keypad.  key "" only reports
// whether the keypad is open.  One key per call so the page handles
// each tap before the next one.
export function tapKey({ key = "" } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const ROOTS = ["[data-testid='bet-keypad']", "[data-testid='keypad']", "[data-testid*='keypad' i]",
                 "[data-testid*='numpad' i]", "[data-testid*='numeric-pad' i]",
                 "[data-testid*='number-pad' i]", "[role='dialog'][aria-label*='keypad' i]"];
  let root = null;
  for (const s of ROOTS) {
    try { root = Array.from(document.querySelectorAll(s)).find(visible) || null; } catch (e) { root = null; }
    if (root) break;
  }
  if (!key) return { keypad: !!root };
  if (!root) return { ok: false, keypad: false };
  const k = String(key);
  const sels = k === "."
    ? ["[data-testid='keypad-decimal']", "[data-testid='keypad-dot']", "button[aria-label='.']",
       "button[aria-label='decimal' i]", "button[data-value='.']"]
    : [`[data-testid='keypad-digit-${k}']`, `[data-testid='keypad-${k}']`, `[data-testid='numpad-${k}']`,
       `button[aria-label='${k}']`, `[role='button'][aria-label='${k}']`, `button[data-value='${k}']`];
  let btn = null;
  for (const s of sels) {
    try { btn = Array.from(document.querySelectorAll(s)).find(visible) || null; } catch (e) { btn = null; }
    if (btn) break;
  }
  if (!btn) {
    btn = Array.from(root.querySelectorAll("button, [role='button']"))
      .find((b) => visible(b) && (b.textContent || "").trim() === k) || null;
  }
  if (!btn) return { ok: false, keypad: true };
  btn.click();
  return { ok: true, keypad: true };
}

// No keypad: type into the focused wager field as keyboard input
// (insertText), so the page registers it like real typing.
export function typeStake({ value = "" } = {}) {
  const el = document.activeElement;
  if (!el || el === document.body) return { ok: false, reason: "no_focus" };
  try {
    if (el.tagName === "INPUT" || el.tagName === "TEXTAREA") {
      if (typeof el.select === "function") el.select();
      if (!document.execCommand("insertText", false, value)) {
        const proto = el.tagName === "INPUT" ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
        Object.getOwnPropertyDescriptor(proto, "value").set.call(el, value);
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
      }
    } else {
      document.execCommand("selectAll", false, null);
      if (!document.execCommand("insertText", false, value)) return { ok: false, reason: "insert_failed" };
    }
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
  return { ok: true };
}

// The ONLY actions bridge.exec will run.  Keys are the names
// backend/betway_bridge.py sends.
export const DOM_ACTIONS = Object.freeze({
  click_first: clickFirst,
  fill_first:  fillFirst,
  text_first:  textFirst,
  find_event_href: findEventHref,
  scroll_page: scrollPage,
  click_market_outcome: clickMarketOutcome,
  focus_stake: focusStake,
  tap_key: tapKey,
  type_stake: typeStake,
});
