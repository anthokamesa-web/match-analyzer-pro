"""Ticket 347646 - full-time pick taken from Betway's 1st Half table.

clickMarketOutcome only enforced the period tab when half=True.  For a
full-time pick, if the 'full time' testid was absent the tab stayed null
and the `if (tab && !isActive(tab))` guard was skipped entirely, so the
outcome was read from whichever tab a previous half-time leg had left
active.  1X2 / DNB / Double Chance are matched by POSITION and the 1st
Half table has the same three buttons, so position 0 silently returned
'Porto 1st Half - Win/Draw/Win'.

Fix, all at the selection step (the pre-stake slip verifier is untouched):
  1. find the period tab by its wording when the testid is missing, so the
     Full Time tab is actually clicked instead of being ignored;
  2. refuse to click when the active period tab is not the one asked for;
  3. refuse to click any button whose own wording names the other period.
"""
import pathlib
import sys

JS = pathlib.Path("/app/companion/extension/dom_actions.js")
PY = pathlib.Path("/app/backend/betway_bridge.py")

src = JS.read_text()
edits = 0


def sub(text, old, new, label):
    global edits
    if text.count(old) != 1:
        sys.exit("FAILED %s: found %d occurrences, expected 1" % (label, text.count(old)))
    edits += 1
    return text.replace(old, new)


# --- 1. period helpers + tab lookup by wording -------------------------
OLD_TABS = """  const tabIds = half ? ["1st half", "1st half-link"] : ["full time", "full time-link"];
  let tab = null;
  for (const id of tabIds) {
    tab = Array.from(section.querySelectorAll(`[data-testid='${id}']`)).find(visible) || null;
    if (tab) break;
  }
"""

NEW_TABS = """  // Period tabs (Full Time / 1st Half).  The active tab decides which
  // table the outcome buttons belong to.  1X2, Draw No Bet and Double
  // Chance are matched by position and the 1st Half table carries the
  // same three buttons, so a tab left active by an earlier half-time leg
  // on the same match would otherwise be clicked without being noticed.
  const periodOf = (s) => {
    const t = norm(s);
    if (/\\b(1st half|first half|half time|halftime)\\b/.test(t)) return "half";
    if (/\\b(full time|fulltime)\\b/.test(t)) return "full";
    return null;
  };
  const tagOf = (n) => String(n.getAttribute("data-testid") || n.innerText || n.textContent || "");
  const periodTabs = Array.from(section.querySelectorAll(
      "[role='tab'], [data-testid$='-link'], [data-testid='full time'], [data-testid='1st half']"))
    .filter((n) => visible(n) && periodOf(tagOf(n)) !== null);
  const wantPeriod = half ? "half" : "full";

  const tabIds = half ? ["1st half", "1st half-link"] : ["full time", "full time-link"];
  let tab = null;
  for (const id of tabIds) {
    tab = Array.from(section.querySelectorAll(`[data-testid='${id}']`)).find(visible) || null;
    if (tab) break;
  }
  // Betway does not always carry the testid: fall back to the tab whose
  // wording names the period we want, so Full Time is switched back to
  // rather than silently inherited.
  if (!tab) tab = periodTabs.find((n) => periodOf(tagOf(n)) === wantPeriod) || null;
"""
src = sub(src, OLD_TABS, NEW_TABS, "1-tab-lookup")

# --- 2. refuse on a mismatched active period ---------------------------
OLD_GUARD = """  if (tab && !isActive(tab) && tabTries < 3) {
    tab.click();
    return { ok: false, reason: "tab_switched", pending: true };
  }

  let outs = Array.from(section.querySelectorAll("[data-testid='outcome']")).filter(visible);
"""

NEW_GUARD = """  if (tab && !isActive(tab) && tabTries < 3) {
    tab.click();
    return { ok: false, reason: "tab_switched", pending: true };
  }

  // The tab clicks above are capped, so by here the wanted tab may still
  // not be the active one.  Never read outcomes from the other period.
  let activePeriod = null;
  for (const n of periodTabs) {
    if (!isActive(n)) continue;
    const p = periodOf(tagOf(n));
    if (!p) continue;
    activePeriod = activePeriod && activePeriod !== p ? "mixed" : p;
  }
  if (periodTabs.length && activePeriod && activePeriod !== wantPeriod) {
    return { ok: false, reason: "period_tab_unconfirmed", want: wantPeriod, active: activePeriod,
             tabs: periodTabs.map((n) => tagOf(n).replace(/\\s+/g, " ").trim().slice(0, 30)) };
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
      || el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim().slice(0, 40) });

  let outs = Array.from(section.querySelectorAll("[data-testid='outcome']")).filter(visible);
"""
src = sub(src, OLD_GUARD, NEW_GUARD, "2-active-period-guard")

# --- 3. the three click sites -----------------------------------------
OLD_TOTALS = """    hits[0].scrollIntoView({ block: "center" });
    hits[0].click();
"""
NEW_TOTALS = """    if (periodConflict(hits[0])) return { ...wrongPeriod(hits[0]), ...diag };
    hits[0].scrollIntoView({ block: "center" });
    hits[0].click();
"""
src = sub(src, OLD_TOTALS, NEW_TOTALS, "3a-totals-click")

OLD_NAME = """    if (hit) {
      hit.scrollIntoView({ block: "center" });
      hit.click();
      return { ok: true, via: "name", name: name(hit) };
    }
"""
NEW_NAME = """    if (hit) {
      if (periodConflict(hit)) return wrongPeriod(hit);
      hit.scrollIntoView({ block: "center" });
      hit.click();
      return { ok: true, via: "name", name: name(hit) };
    }
"""
src = sub(src, OLD_NAME, NEW_NAME, "3b-name-click")

OLD_POS = """  if (Number.isInteger(pos) && pos >= 0 && pos < outs.length) {
    const el = outs[pos];
    el.scrollIntoView({ block: "center" });
    el.click();
"""
NEW_POS = """  if (Number.isInteger(pos) && pos >= 0 && pos < outs.length) {
    const el = outs[pos];
    // The position path is the one that cannot tell the two tables apart
    // on its own: 1X2 shows only odds, and the 1st Half table has the
    // same three buttons in the same order.
    if (periodConflict(el)) return wrongPeriod(el);
    el.scrollIntoView({ block: "center" });
    el.click();
"""
src = sub(src, OLD_POS, NEW_POS, "3c-position-click")

JS.write_text(src)

# --- 4. backend: treat the refusal as terminal -------------------------
py = PY.read_text()
OLD_PY = """            if r.get("reason") == "ht_tab_not_found":
                return r
"""
NEW_PY = """            if r.get("reason") == "ht_tab_not_found":
                return r
            if r.get("reason") == "period_tab_unconfirmed":
                # The extension already spent its tab clicks: the active
                # period is not the one this leg asked for, so retrying
                # would only re-read the same wrong table.
                logger.warning("bridge leg: wanted %s period, active=%s tabs=%s button=%r",
                               r.get("want"), r.get("active"), r.get("tabs"), r.get("button"))
                return r
"""
if py.count(OLD_PY) != 1:
    sys.exit("FAILED 4-backend: found %d occurrences" % py.count(OLD_PY))
PY.write_text(py.replace(OLD_PY, NEW_PY))
edits += 1

print("applied %d edits" % edits)
