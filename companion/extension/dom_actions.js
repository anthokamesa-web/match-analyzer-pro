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

// The ONLY actions bridge.exec will run.  Keys are the names
// backend/betway_bridge.py sends.
export const DOM_ACTIONS = Object.freeze({
  click_first: clickFirst,
  fill_first:  fillFirst,
  text_first:  textFirst,
  find_event_href: findEventHref,
  scroll_page: scrollPage,
});
