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

// The ONLY actions bridge.exec will run.  Keys are the names
// backend/betway_bridge.py sends.
export const DOM_ACTIONS = Object.freeze({
  click_first: clickFirst,
  fill_first:  fillFirst,
  text_first:  textFirst,
});
