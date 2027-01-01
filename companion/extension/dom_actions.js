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
export function clickMarketOutcome({ labels = [], variants = [], pos = null, half = false,
                                     tabTries = 0, expandTries = 0, totals = null,
                                     tabWaits = 0 } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const norm = (s) => (s || "").replace(/\s+/g, " ").trim().toLowerCase();
  const first = (root, sel) => root.querySelectorAll(sel)[0] || null;
  const HDR = "[data-testid='table-header'], button, [role='button'], h2, h3, h4, header";
  const headers = Array.from(document.querySelectorAll(HDR)).filter(visible);
  // Betway's own section titles first (what the Browserless probe reads),
  // then any header-like element.  Exact match before "contains";
  // half-time markets take exact matches only (Browserless parity).
  const sections = Array.from(document.querySelectorAll("[data-testid='market-table-section']"));
  const hit = (txt, l, strict) => (strict ? txt === l : txt.includes(l));
  // Ticket 347646 (29 Dec, live): Full Time 1X2 picks were placed as
  // "1st Half - Win/Draw/Win".  Betway lists that as its own section, and
  // the "contains" pass below matched it; it has no period tabs, so no
  // later guard could notice.  A loose match must name the wanted period
  // and must not be a combo market.
  const titlePeriod = (t) => (/\b(1st half|first half|half time|halftime|2nd half|second half)\b/.test(t) ? "half" : "full");
  const combo = (t) => /&|\band\b/.test(t);
  const titleOk = (txt, l, strict) => {
    if (!hit(txt, l, strict)) return false;
    if (strict) return true;
    if (titlePeriod(txt) !== (half ? "half" : "full")) return false;
    if (/\b(2nd half|second half)\b/.test(txt) && !/\b(2nd half|second half)\b/.test(l)) return false;
    return !(combo(txt) && !combo(l));
  };
  let header = null;
  let section = null;
  for (const strict of (half ? [true] : [true, false])) {
    for (const lab of labels) {
      const l = norm(lab);
      if (!l) continue;
      for (const s of sections) {
        const title = first(s, "[data-testid='table-header-title']");
        if (title && titleOk(norm(title.innerText || title.textContent), l, strict)) {
          section = s;
          header = first(s, "[data-testid='table-header']") || title;
          break;
        }
      }
      if (!section) {
        header = headers.find((h) => titleOk(norm(h.innerText || h.textContent), l, strict)) || null;
        if (header) section = header.closest("[data-testid='market-table-section'], section");
      }
      if (section) break;
      header = null;
    }
    if (section) break;
  }
  if (!header || !section) return { ok: false, reason: "market_not_found" };
  const secTitle = String((first(section, "[data-testid='table-header-title']") || header).innerText
    || (first(section, "[data-testid='table-header-title']") || header).textContent || "").replace(/\s+/g, " ").trim().slice(0, 60);

  // Period tabs (Full Time / 1st Half).  The active tab decides which
  // table the outcome buttons belong to.  1X2, Draw No Bet and Double
  // Chance are matched by position and the 1st Half table carries the
  // same three buttons, so a tab left active by an earlier half-time leg
  // on the same match would otherwise be clicked without being noticed.
  const periodOf = (s) => {
    const t = norm(s);
    if (/\b(1st half|first half|half time|halftime)\b/.test(t)) return "half";
    if (/\b(full time|fulltime)\b/.test(t)) return "full";
    return null;
  };
  const tagOf = (n) => String(n.getAttribute("data-testid") || n.innerText || n.textContent || "");
  const periodTabs = Array.from(section.querySelectorAll(
      "[role='tab'], [data-testid$='-link'], [data-testid='full time'], [data-testid='1st half']"))
    .filter((n) => visible(n) && periodOf(tagOf(n)) !== null);
  const wantPeriod = half ? "half" : "full";

  // Betway's live tab bar (test_reports/probe_1h_tab.log): Full Time is
  // li[data-testid='marketGroup.fullTime'] with a 'marketGroup.fullTime-link'
  // span; 1st Half is li[data-testid='1st half'] / '1st half-link'.
  const tabIds = half
    ? ["1st half", "1st half-link", "marketGroup.firstHalf", "marketGroup.firstHalf-link"]
    : ["marketGroup.fullTime", "marketGroup.fullTime-link", "full time", "full time-link"];
  let tab = null;
  for (const id of tabIds) {
    tab = Array.from(section.querySelectorAll(`[data-testid='${id}']`)).find(visible) || null;
    if (tab) break;
  }
  // Betway does not always carry the testid: fall back to the tab whose
  // wording names the period we want, so Full Time is switched back to
  // rather than silently inherited.
  if (!tab) tab = periodTabs.find((n) => periodOf(tagOf(n)) === wantPeriod) || null;
  if (half && !tab) {
    // The tab bar is drawn a moment after a section opens: open a closed
    // section first, then wait a few rounds before giving up.
    const open = Array.from(section.querySelectorAll("[data-testid='outcome'], [data-outcomename]")).some(visible);
    const head = first(section, "[data-testid='table-header']") || header;
    if (!open && head.getAttribute("aria-expanded") !== "true"
        && (expandTries === 0 || (expandTries === 1 && tabWaits >= 4))) {
      head.click();
      return { ok: false, reason: "expanding", pending: true };
    }
    if (tabWaits < 8) return { ok: false, reason: "tab_waiting", pending: true };
    // report the tabs this market does have, so the miss can be matched
    const names = Array.from(section.querySelectorAll("[role='tab'], [data-testid$='-link']"))
      .filter(visible).map((e) => String(e.getAttribute("data-testid") || e.innerText || "").trim().slice(0, 30));
    return { ok: false, reason: "ht_tab_not_found", ...(names.length ? { names } : {}) };
  }
  // A tab counts as active on any marker Browserless accepted (aria,
  // data-state, class word incl. CSS-module names like tab_selected__x,
  // or an active parent tab).  At most 3 clicks, then the outcome is
  // picked anyway, so an unrecognised marker can never loop.
  const on = (n) => !!n && (n.getAttribute("aria-selected") === "true"
    || n.getAttribute("aria-current") === "true" || n.getAttribute("aria-pressed") === "true"
    || String(n.getAttribute("data-state") || "").toLowerCase() === "active"
    || /(^|[\s_-])(active|selected|current)($|[\s_-])/i.test(String(n.className || "")));
  const isActive = (el) => {
    if (on(el)) return true;
    const p = el.closest ? el.closest("[role='tab'], li") : null;
    return !!(p && p !== el && on(p));
  };
  if (tab && !isActive(tab) && tabTries < 3) {
    const inner = /-link$/.test(String(tab.getAttribute("data-testid") || "")) ? null
      : Array.from(tab.querySelectorAll("[data-testid$='-link']")).find(visible);
    (inner || tab).click();
    return { ok: false, reason: "tab_switched", pending: true };
  }

  // The tab clicks above are capped, so by here the wanted tab may still
  // not be the active one.  Never read outcomes from the other period.
  const activeSet = new Set();
  for (const n of periodTabs) {
    if (!isActive(n)) continue;
    const p = periodOf(tagOf(n));
    if (p) activeSet.add(p);
  }
  // Exactly one active tab is a reading we can trust.  If the markers
  // disagree (a stale aria-selected left on the old tab), the period is
  // simply unknown, and the button check below is what guards the click.
  const activePeriod = activeSet.size === 1 ? [...activeSet][0] : null;
  if (periodTabs.length && activePeriod && activePeriod !== wantPeriod) {
    return { ok: false, reason: "period_tab_unconfirmed", want: wantPeriod, active: activePeriod,
             tabs: periodTabs.map((n) => tagOf(n).replace(/\s+/g, " ").trim().slice(0, 30)) };
  }
  // No readable active marker: fall back to the button's own wording, so
  // a button that names the other period can still never be clicked.
  const periodConflict = (el) => {
    const p = periodOf([el.getAttribute("data-outcomename"), el.getAttribute("aria-label"),
                        el.innerText || el.textContent].filter(Boolean).join(" "));
    return p !== null && p !== wantPeriod;
  };
  const wrongPeriod = (el) => ({ ok: false, reason: "period_tab_unconfirmed", want: wantPeriod,
                                 active: activePeriod, button: String(
      el.getAttribute("data-outcomename") || el.getAttribute("aria-label")
      || el.innerText || el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 40) });

  let outs = Array.from(section.querySelectorAll("[data-testid='outcome']")).filter(visible);
  // Expand a collapsed section by its header bar, at most twice, so a
  // header without aria-expanded is never toggled open and shut forever.
  const bar = first(section, "[data-testid='table-header']") || header;
  if (!outs.length && bar.getAttribute("aria-expanded") !== "true" && expandTries < 2) {
    bar.click();
    return { ok: false, reason: "expanding", pending: true };
  }
  if (!outs.length) {
    outs = Array.from(section.querySelectorAll("button, [role='button']")).filter((el) =>
      visible(el) && el !== header && !header.contains(el)
      && !/half|full time/i.test(el.getAttribute("data-testid") || "")
      && /\d+\.\d+/.test(el.textContent || ""));
  }
  if (!outs.length) return { ok: false, reason: "no_outcomes" };

  // Over/Under: match BOTH the side and the exact goal line; never by
  // position or by a bare "over" / "under" name.  Every button is
  // described (data-outcomename, aria-label, visible text, row label)
  // so the caller can log where Betway puts the line.
  if (totals && typeof totals === "object") {
    const num = (s) => { const f = parseFloat(s); return Number.isFinite(f) ? f : null; };
    const want = { side: String(totals.side || "").toLowerCase(), line: num(totals.line) };
    const nums = (s) => (norm(s).replace(/\b\d+(st|nd|rd|th)\b/g, " ").match(/\d+(?:\.\d+)?/g) || []).map(Number);
    const sideOf = (s) => {
      const t = norm(s);
      const found = new Set();
      if (/(^|[^a-z])over([^a-z]|$)/.test(t)) found.add("over");
      if (/(^|[^a-z])under([^a-z]|$)/.test(t)) found.add("under");
      if (!found.size) {
        const m = t.match(/^(o|u)(?=[\s(\d]|$)/);
        if (m) found.add(m[1] === "o" ? "over" : "under");
      }
      return found.size === 1 ? [...found][0] : (found.size ? "both" : null);
    };
    const ADJ = /(?:^|[^a-z])(?:over|under|o|u)\s*\(?\s*(\d+(?:\.\d+)?)/;
    const adjacent = (s) => { const m = norm(s).match(ADJ); return m ? num(m[1]) : null; };
    // Visible text holds the price: a side-adjacent number counts as the
    // line only when another number (the odds) follows it.
    const textLine = (s) => {
      const m = norm(s).match(/(?:^|[^a-z])(?:over|under|o|u)\s*\(?\s*(\d+(?:\.\d+)?)\)?\s+[+-]?\d/);
      return m ? num(m[1]) : null;
    };
    // A row label counts only when it is nothing but one line number
    // (optionally with words like "Total" / "Goals" / "Over").
    const pureLine = (s) => {
      const n = [...new Set(nums(s))];
      const rest = norm(s).replace(/\d+(?:\.\d+)?/g, " ")
        .replace(/\b(total|goals?|over|under|o|u|line|match)\b|[/()+:,-]/g, " ").trim();
      return n.length === 1 && !rest ? n[0] : null;
    };
    const rowLabel = (el) => {
      for (let p = el.parentElement, d = 0; p && p !== section && d < 4; p = p.parentElement, d++) {
        const lab = Array.from(p.children || [])
          .filter((c) => !outs.some((o) => c === o || (c.contains && c.contains(o)))
                         && c !== header && !(c.contains && c.contains(header)))
          .map((c) => (c.innerText || c.textContent || "").trim()).filter(Boolean).join(" ");
        if (lab) return lab;
      }
      return "";
    };
    const titleEl = first(section, "[data-testid='table-header-title']") || header;
    const tNums = [...new Set(nums(titleEl.innerText || titleEl.textContent))];
    const titleLine = tNums.length === 1 ? tNums[0] : null;
    const descs = outs.map((el) => {
      const d = {
        outcomename: el.getAttribute("data-outcomename") || "",
        aria: el.getAttribute("aria-label") || "",
        text: String(el.innerText || el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 60),
        row: rowLabel(el).replace(/\s+/g, " ").slice(0, 60),
      };
      const sides = [d.outcomename, d.aria, d.text].map(sideOf).filter(Boolean);
      d.side = sides.length && sides.every((s) => s === sides[0]) && sides[0] !== "both" ? sides[0] : null;
      const textNums = nums(d.text);
      const odds = textNums.length ? textNums[textNums.length - 1] : null;
      const ariaNums = nums(d.aria);
      const ariaLine = adjacent(d.aria);
      const cands = [];
      const push = (src, v) => { if (v !== null) cands.push({ src, v }); };
      push("data-outcomename", adjacent(d.outcomename));
      if (ariaLine !== null && (ariaNums.length >= 2 || (odds !== null && ariaLine !== odds))) push("aria-label", ariaLine);
      push("text", textLine(d.text));
      push("row", pureLine(d.row));
      const distinct = [...new Set(cands.map((c) => c.v))];
      if (distinct.length === 1) {
        d.line = distinct[0];
        d.src = cands.map((c) => c.src).join("+");
      } else if (!cands.length && titleLine !== null) {
        d.line = titleLine;
        d.src = "title";
      } else {
        d.line = null;
        d.src = distinct.length > 1 ? "conflict" : "none";
      }
      return d;
    });
    const names = descs.map((d) => `${d.side || "?"} ${d.line ?? "?"}`);
    const found_in = [...new Set(descs.filter((d) => d.line !== null).map((d) => d.src))];
    const diag = { line_checked: true, buttons: descs.slice(0, 12), names: names.slice(0, 12),
                   line_found_in: found_in };
    if (!want.side || want.line === null) return { ok: false, reason: "line_unknown", ...diag };
    const hits = outs.filter((_, i) => descs[i].side === want.side && descs[i].line === want.line);
    if (hits.length !== 1) {
      return { ok: false, reason: hits.length ? "line_ambiguous" : "line_not_found",
               count: outs.length, ...diag };
    }
    if (periodConflict(hits[0])) return { ...wrongPeriod(hits[0]), ...diag };
    hits[0].scrollIntoView({ block: "center" });
    hits[0].click();
    const d = descs[outs.indexOf(hits[0])];
    return { ok: true, market: secTitle, via: "side_and_line", name: `${d.side} ${d.line}`, line_src: d.src, ...diag };
  }

  const name = (el) => norm(el.getAttribute("data-outcomename") || el.getAttribute("aria-label")
                           || el.innerText || el.textContent);
  const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  for (const v of variants) {
    const w = norm(v);
    if (!w) continue;
    const re = new RegExp("(^|[^a-z0-9])" + esc(w) + "([^a-z0-9]|$)");
    const hit = outs.find((el) => re.test(name(el)));
    if (hit) {
      if (periodConflict(hit)) return wrongPeriod(hit);
      hit.scrollIntoView({ block: "center" });
      hit.click();
      return { ok: true, market: secTitle, via: "name", name: name(hit) };
    }
  }
  if (Number.isInteger(pos) && pos >= 0 && pos < outs.length) {
    const el = outs[pos];
    // The position path is the one that cannot tell the two tables apart
    // on its own: 1X2 shows only odds, and the 1st Half table has the
    // same three buttons in the same order.
    if (periodConflict(el)) return wrongPeriod(el);
    el.scrollIntoView({ block: "center" });
    el.click();
    return { ok: true, market: secTitle, via: "position", pos, name: name(el) };
  }
  return { ok: false, reason: "outcome_not_in_market", count: outs.length,
           names: outs.slice(0, 8).map(name) };
}

// Click the slip's wager field the way a person does (Browserless
// parity).  With 2+ legs, prefer the field inside the smallest
// "Pick Parlay" / "Bet Builder" container so a Singles field is not
// used by mistake.
export function focusStake({ selectors = [], multi = false, picks = null, events = null } = {}) {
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
    const re = /\b(\d+\s*)?pick (same game )?parlay\b|\bsame game parlay\b|\bbet builder\b/i;
    const area = (n) => { const r = n.getBoundingClientRect(); return r.width * r.height; };
    // Ticket 347646: a Bet Builder+ slip also shows each match's own
    // "3 Pick Same Game Parlay" box.  When the caller says how many picks
    // the whole slip has, use only a box whose own heading names that
    // count, and never a one-match same-game box for a multi-match slip.
    const wantN = Array.isArray(picks) ? picks.map(Number).filter((n) => n > 0) : [];
    const own = (c) => { const m = String(c.innerText || c.textContent || "").match(/\b(\d+)\s*pick\s+(same game\s+)?parlay\b/i); return m; };
    const fits = (c) => {
      if (!wantN.length) return re.test(c.innerText || "");
      const m = own(c);
      if (!m || !wantN.includes(parseInt(m[1], 10))) return false;
      return !(m[2] && Number(events) > 1);
    };
    const cs = Array.from(cands).filter((c) => visible(c) && fits(c)
        && Array.from(c.querySelectorAll("[data-testid='wager-field']")).filter(visible).length === 1)
      .sort((a, b) => area(a) - area(b));
    for (const c of cs) {
      el = fields.find((f) => c.contains(f)) || null;
      if (el) break;
    }
  }
  if (multi && !el && Array.isArray(picks) && picks.length) {
    // The whole-slip parlay may sit in a closed "More Multiples (2)" list.
    const heads = Array.from(document.querySelectorAll("*")).filter((e) => visible(e)
      && /^\s*(more\s+)?multiples\s*\(\d+\)\s*$/i.test(e.innerText || e.textContent || ""));
    const deep = heads.filter((e) => !heads.some((o) => o !== e && e.contains(o)));
    if (deep.length) { deep[0].click(); return { ok: false, expanded: "multiples" }; }
    return { ok: false, reason: "whole_slip_parlay_not_found" };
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
  // Mark the field we type into so the stake check reads this same
  // field, not the first wager box on a long slip (ticket 347646).
  document.querySelectorAll("[data-ndk-stake]").forEach((n) => n.removeAttribute("data-ndk-stake"));
  el.setAttribute("data-ndk-stake", "1");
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
// Where the attached tab is: the bridge checks for an /event/ page
// before looking for markets, so a search click that left the tab on
// the home page is caught instead of reported as "market not found".
export function pageInfo() {
  return {
    href: String(location.href || ""),
    markets: document.querySelectorAll("section[data-testid='market-table-section']").length,
  };
}

// ── Betway bet slip (Browserless parity: _read_slip_state / _clear_betslip) ──
// Legs on Betway's own slip: header text ("3 Pick Parlay", "Singles (2)",
// "Bet Slip (1)"), else visible delete-item rows, else quickbet singles.
// count is null when the slip can't be read; with expand, a collapsed
// slip is opened (one click) so the bridge can read it again.  text is
// the slip's own text, saved with the slip record when the check fails.
export function slipState({ expand = false } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const roots = Array.from(document.querySelectorAll(
    "[data-testid='quickbet'], [data-testid*='betslip' i], [data-testid*='bet-slip' i]"
  )).filter(visible);
  const txt = roots.map((r) => r.innerText || r.textContent || "").join("\n").slice(0, 2000);
  let count = null;
  let source = null;
  const RE = [/\b(\d{1,2})\s*(?:bet\s*slip|pick\s*(?:same\s+game\s*)?parlay|legs?)\b/i,
              /\bsingles\s*\(\s*(\d{1,2})\s*\)/i,
              /\bbet\s*slip\s*\(\s*(\d{1,2})\s*\)/i];
  for (const re of RE) {
    const m = txt.match(re);
    if (m) { count = parseInt(m[1], 10); source = "header"; break; }
  }
  const deletes = Array.from(document.querySelectorAll("[data-testid='delete-item']")).filter(visible).length;
  if (count == null && deletes > 0) { count = deletes; source = "delete_items"; }
  if (count == null) {
    const qb = document.querySelector("[data-testid='quickbet']");
    if (qb) {
      const n = Array.from(qb.querySelectorAll("[data-testid^='single_']")).filter(visible).length;
      if (n) { count = n; source = "singles"; }
      if (count == null) {
        const o = Array.from(qb.querySelectorAll("[data-testid='quickbet-odds']")).filter(visible).length;
        if (o) { count = o; source = "quickbet_odds"; }
      }
    }
  }
  if (count == null) {
    const m = txt.match(/wager\s*\(x\s*(\d+)\s*\)/i);
    if (m) { count = parseInt(m[1], 10); source = "wager_x"; }
  }
  const out = { v: 1, count, deletes, source, roots: roots.length, text: txt };
  if (count == null && expand) {
    const qb = document.querySelector("[data-testid='quickbet']");
    const va = qb && visible(qb) && (
      Array.from(qb.querySelectorAll("*")).find(
        (e) => visible(e) && !e.childElementCount && /^\s*view\s+all\s*$/i.test(e.textContent || ""))
      || Array.from(qb.querySelectorAll("button, a, [role='button']")).find(
        (e) => visible(e) && /^\s*view\s+all\b/i.test(e.innerText || e.textContent || "")));
    if (va) { va.click(); return { ...out, expanded: "view_all" }; }
    for (const sel of ["[data-testid='multi-betslip-bar']", "[data-testid='betslip-bar']",
                       "[data-testid='bet-slip-bar']", "[data-testid='open-betslip']",
                       "[data-testid='betslip-toggle']", "[data-testid='bet-slip-button']",
                       "[data-testid='bet-slip-trigger']"]) {
      const el = document.querySelector(sel);
      if (el && visible(el)) { el.click(); return { ...out, expanded: sel }; }
    }
  }
  return out;
}

// Balance shown in Betway's header ("$50.00"), read in the user's own
// tab.  raw is null when no balance is shown (logged out, hidden "****").
export function readBalance() {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const MONEY = /(?:[A-Z]{1,3}\s?)?(?:C\$|\$|R|£|€)\s?\d[\d,]*(?:\.\d{2})?/;
  const SELS = ["[data-testid='account-balance']", "[data-testid='header-balance']",
                "[data-testid*='balance' i]", "[aria-label*='balance' i]", "[class*='Balance' i]"];
  const scopes = Array.from(document.querySelectorAll("header, [data-testid*='header' i], [role='banner']"))
    .filter(visible);
  for (const scope of [...scopes, document]) {
    for (const s of SELS) {
      for (const el of scope.querySelectorAll(s)) {
        if (!visible(el)) continue;
        const t = String(el.innerText || el.textContent || "").replace(/\s+/g, " ").trim();
        const m = t.match(MONEY);
        if (m) return { v: 1, raw: m[0], source: s };
      }
    }
  }
  return { v: 1, raw: null, source: null };
}

// Text of each leg on Betway's slip (match, market, selection), so the
// bridge can confirm what landed before the stake is entered.  A leg is
// the largest ancestor of its delete-item that holds no other leg.
export function slipLegs({ expand = false } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const clean = (el) => String(el.innerText || el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 300);
  // A collapsed Quickbet shows only a summary (no teams or lines): open it
  // first; the bridge then reads again.
  if (expand) {
    const qb = document.querySelector("[data-testid='quickbet']");
    // Betway renders "View All" as plain text on the live slip, so look for
    // the text itself first, then a button or link.
    const va = qb && visible(qb) && (
      Array.from(qb.querySelectorAll("*")).find(
        (e) => visible(e) && !e.childElementCount && /^\s*view\s+all\s*$/i.test(e.textContent || ""))
      || Array.from(qb.querySelectorAll("button, a, [role='button']")).find(
        (e) => visible(e) && /^\s*view\s+all\b/i.test(e.innerText || e.textContent || "")));
    if (va) { va.click(); return { v: 1, legs: [], expanded: "view_all" }; }
    // A closed multi slip shows only its bar ("5 Bet Slip Parlay"), and a
    // closed "Bet Builder+" group hides its legs: open them, then re-read.
    if (!Array.from(document.querySelectorAll("[data-testid='delete-item']")).some(visible)) {
      for (const sel of ["[data-testid='multi-betslip-bar']", "[data-testid='betslip-bar']",
                         "[data-testid='bet-slip-bar']", "[data-testid='open-betslip']",
                         "[data-testid='betslip-toggle']"]) {
        const el = document.querySelector(sel);
        if (el && visible(el)) { el.click(); return { v: 1, legs: [], expanded: sel }; }
      }
    }
    const sh = Array.from(document.querySelectorAll("*")).filter((e) => visible(e)
      && /^\s*singles\s*\(\d+\)\s*$/i.test(e.innerText || e.textContent || ""));
    const shDeep = sh.filter((e) => !sh.some((o) => o !== e && e.contains(o)));
    if (shDeep.length) { shDeep[0].click(); return { v: 1, legs: [], expanded: "singles" }; }
    const bb = Array.from(document.querySelectorAll("[aria-expanded='false']")).find(
      (e) => visible(e) && /^\s*bet\s*builder\s*\+?/i.test(e.innerText || e.textContent || ""));
    if (bb) { bb.click(); return { v: 1, legs: [], expanded: "bet_builder" }; }
  }
  const DEL = "[data-testid='delete-item']";
  // "Hull City - Leeds United" (an event), never a market such as
  // "1st Half - Win/Draw/Win" or a slip control.
  const MARKETY = /\b(half|win\/draw\/win|total goals|both teams|draw no bet|double chance|handicap|result|parlay|bet builder|wager|odds|singles|multiples|bet slip|legs?|events?)\b|\b(over|under)\s*\d/i;
  const isEvent = (t) => !!t && t.length <= 90 && !MARKETY.test(t)
    && /\S\s+(?:-|\u2013|vs\.?|v)\s+\S/i.test(t);
  const ownEvent = (card) => Array.from(card.querySelectorAll("*")).some((e) => isEvent(clean(e)));
  // The nearest event title that comes before the leg inside an ancestor
  // (the leg's own group header), climbing until one is found.
  const eventFor = (card) => {
    let a = card;
    for (let i = 0; i < 10 && a.parentElement && a.parentElement !== document.body; i++) {
      a = a.parentElement;
      const all = a.querySelectorAll("*");
      if (all.length > 4000) break;
      let best = null;
      for (const e of all) {
        if (card.contains(e) || e.contains(card) || !visible(e)) continue;
        if (!(e.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
        if (!isEvent(clean(e))) continue;
        best = e;  // document order: the last hit is the nearest one
      }
      if (best) return clean(best);
    }
    return "";
  };
  const legs = [];
  for (const d of Array.from(document.querySelectorAll(DEL)).filter(visible)) {
    let card = d;
    for (let i = 0; i < 8 && card.parentElement; i++) {
      if (card.parentElement.querySelectorAll(DEL).length > 1) break;
      card = card.parentElement;
    }
    const txt = clean(card);
    const ev = ownEvent(card) ? "" : eventFor(card);
    legs.push(ev ? `${ev} | ${txt}`.slice(0, 300) : txt);
  }
  let source = "delete_items";
  if (!legs.length) {
    source = "singles";
    for (const s of Array.from(document.querySelectorAll("[data-testid='quickbet'] [data-testid^='single_']")).filter(visible)) {
      legs.push(clean(s));
    }
  }
  return { v: 1, legs, source };
}

// One removal step: click the first visible delete-item.  With none
// visible, expand a collapsed slip once (quickbet "View All", then the
// slip bar/toggle); the caller limits how often it may expand.
export function clearSlipStep({ expand = true } = {}) {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const dels = Array.from(document.querySelectorAll("[data-testid='delete-item']")).filter(visible);
  if (dels.length) {
    dels[0].click();
    return { v: 1, removed: 1, left: dels.length - 1 };
  }
  if (expand) {
    const qb = document.querySelector("[data-testid='quickbet']");
    if (qb && visible(qb)) {
      const va = Array.from(qb.querySelectorAll("*")).find(
        (e) => visible(e) && !e.childElementCount && /^\s*view\s+all\s*$/i.test(e.textContent || ""))
        || Array.from(qb.querySelectorAll("button, a, [role='button']")).find(
          (e) => visible(e) && /^\s*view\s+all\b/i.test(e.innerText || e.textContent || ""));
      if (va) { va.click(); return { v: 1, removed: 0, expanded: "view_all" }; }
    }
    for (const sel of ["[data-testid='open-betslip']", "[data-testid='betslip-toggle']",
                       "[data-testid='bet-slip-button']", "[data-testid='bet-slip-trigger']",
                       "[data-testid='multi-betslip-bar']", "[data-testid='betslip-bar']",
                       "[data-testid='bet-slip-bar']"]) {
      const el = document.querySelector(sel);
      if (el && visible(el)) { el.click(); return { v: 1, removed: 0, expanded: sel }; }
    }
  }
  return { v: 1, removed: 0, left: 0 };
}

// After Place Bet: Betway's own confirmation ("Bet successfully placed",
// receipt), an explicit refusal, the receipt's pick count and bet id.
export function placementStatus() {
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  };
  const scopes = Array.from(document.querySelectorAll(
    "[data-testid='quickbet'], [data-testid*='betslip' i], [data-testid*='bet-slip' i], " +
    "[data-testid*='receipt' i], [role='dialog'], [role='alert'], [role='status']"
  )).filter(visible);
  const txt = scopes.map((s) => s.innerText || s.textContent || "").join("\n").slice(0, 4000);
  const PLACED = /\bbets?\s+(?:successfully\s+)?placed\b|\bbet\s*slip\s+receipt\b|\bbets?\s+confirmed\b/i;
  const okNode = document.querySelector("[data-testid='bet-confirmation-success']");
  let placed = !!(okNode && visible(okNode)) || PLACED.test(txt);
  if (!placed) {
    for (const el of document.querySelectorAll("h1, h2, h3, h4, h5, p, span, strong, div")) {
      const t = (el.innerText || el.textContent || "").trim();
      if (!t || t.length > 60) continue;
      if (/^bets?\s+successfully\s+placed\b/i.test(t) && visible(el)) { placed = true; break; }
    }
  }
  const idNode = document.querySelector("[data-testid='bet-receipt-id'], [data-test='bet-id']");
  let betId = idNode ? (idNode.textContent || "").trim() : "";
  if (!betId) {
    const m = txt.match(/\bbet\s*(?:id|ref(?:erence)?|number)\s*[:#]?\s*([A-Z0-9][A-Z0-9-]{4,})/i);
    if (m) betId = m[1];
  }
  const lm = txt.match(/\b(\d{1,2})\s*pick\s*(?:same\s+game\s*)?parlay\b/i);
  let error = null;
  if (!placed) {
    const m = txt.match(/insufficient\s+(?:funds|balance)|odds\s+(?:have\s+)?changed|prices?\s+(?:has\s+|have\s+)?changed|(?:selection|market)s?\s+(?:is\s+|are\s+)?suspended|not\s+(?:been\s+)?accepted|bet\s+(?:was\s+)?rejected/i);
    if (m) error = m[0];
  }
  return { v: 1, placed, betId: betId || null, legs: lm ? parseInt(lm[1], 10) : null, error };
}

// Which copy of the extension is loaded (the manifest version never
// changes, so the app cannot tell an old folder apart otherwise).
export function extInfo() {
  return { v: 1, build: "2027-01-01.slipcheck.1",
           features: ["period_tab_ids", "slip_event_header", "slip_expand_bar",
                      "section_period_guard", "singles_expand", "whole_slip_stake",
                      "slip_state_expand", "read_balance", "small_screenshot"] };
}

export const DOM_ACTIONS = Object.freeze({
  ext_info: extInfo,
  click_first: clickFirst,
  fill_first:  fillFirst,
  text_first:  textFirst,
  find_event_href: findEventHref,
  scroll_page: scrollPage,
  click_market_outcome: clickMarketOutcome,
  focus_stake: focusStake,
  tap_key: tapKey,
  type_stake: typeStake,
  page_info: pageInfo,
  slip_state: slipState,
  slip_legs: slipLegs,
  clear_slip_step: clearSlipStep,
  placement_status: placementStatus,
  read_balance: readBalance,
});
