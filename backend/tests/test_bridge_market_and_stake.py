"""Bridge picks are clicked inside their own market section and the
stake is entered on Betway's keypad (Browserless parity).

* Python: _add_leg sends click_market_outcome with the market labels,
  pick variants and position; never clicks a bare Yes/No page-wide;
  HT markets need the 1st-half tab; an old extension falls back to
  click_first.  _enter_stake clicks the wager field, taps keypad digits
  one by one, types when there is no keypad, and reports a missing
  field.
* JS: clickMarketOutcome / focusStake / tapKey against a fake Betway DOM.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import betway_bridge  # noqa: E402
from betway_bridge import BridgeClient, _add_leg, _enter_stake, _stake_matches  # noqa: E402
from betway_automation import enrich_selection_with_locators  # noqa: E402

TARGET = "https://betway.com/g/en-ca"


class Ext:
    """Fake new-extension transport: scripted results per action."""

    def __init__(self, script=None):
        self.frames = []
        self.script = {k: list(v) for k, v in (script or {}).items()}

    async def rpc(self, user_id, frame, timeout=30.0):
        self.frames.append(frame)
        t = frame["type"]
        res = {"type": f"{t}.result"}
        if t == "bridge.navigate":
            return {**res, "ok": True}
        if t != "bridge.exec":
            return {**res, "ok": True}
        a = frame["action"]
        q = self.script.get(a)
        if q:
            r = q.pop(0) if len(q) > 1 else q[0]
            if isinstance(r, dict) and r.get("type") == "bridge.error":
                return r
            return {**res, "result": r}
        if a == "text_first":
            return {**res, "result": "1"}
        if a == "page_info":   # tab is on the match page
            return {**res, "result": {"href": "https://betway.com/g/en-ca/sports/event/1",
                                      "markets": 5}}
        return {**res, "result": {"ok": False}}

    def actions(self, name=None):
        return [f for f in self.frames if f["type"] == "bridge.exec"
                and (name is None or f["action"] == name)]


@pytest.fixture
def ext(monkeypatch):
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", no_sleep)
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/sports/event/1")

    def make(e):
        if "routes.companion_routes" in sys.modules and \
           hasattr(sys.modules["routes.companion_routes"], "_bridge_rpc"):
            monkeypatch.setattr(sys.modules["routes.companion_routes"], "_bridge_rpc", e.rpc)
        else:
            class _Shim:
                companion_mode = None
                _bridge_rpc = staticmethod(e.rpc)
            monkeypatch.setitem(sys.modules, "routes.companion_routes", _Shim)
        return e
    return make


def _sel(market, pick, home="Kfar Saba 1928", away="Dimona"):
    return enrich_selection_with_locators({
        "home_team": home, "away_team": away, "country": "Israel", "league": "Liga Leumit",
        "market_label": market, "pick": pick, "odds": 2.0})


def _add(sel):
    return asyncio.run(_add_leg(BridgeClient("u"), sel, TARGET))


# ─── picks ───────────────────────────────────────────────────────────
@pytest.mark.parametrize("market,pick,label,pos", [
    ("Draw No Bet (DNB)", "Away Win (Draw Refunded)", "Draw No Bet", 1),
    ("1X2 Match Result", "Away Win", "Win/Draw/Win", 2),
    ("Double Chance", "Away Win or Draw", "Double Chance", 2),
    ("Both Teams to Score (BTTS)", "Yes - Both Teams Will Score", "Both Teams to Score", 0),
])
def test_failing_markets_are_clicked_inside_their_section(ext, market, pick, label, pos):
    e = ext(Ext({"click_market_outcome": [{"ok": False, "reason": "expanding", "pending": True},
                                          {"ok": True, "via": "position", "pos": pos}]}))
    assert _add(_sel(market, pick)) == {"ok": True, "slip_count": 1}
    calls = e.actions("click_market_outcome")
    assert len(calls) == 2                      # retried after expanding
    args = calls[0]["args"]
    assert args["labels"][0] == label and args["pos"] == pos and args["half"] is False
    assert e.actions("click_first") == []       # never a page-wide text click


def test_half_time_market_requires_first_half_tab(ext):
    e = ext(Ext({"click_market_outcome": [{"ok": False, "reason": "ht_tab_not_found"}]}))
    assert _add(_sel("HT BTTS", "No")) == {"ok": False,
                                          "reason": "outcome_not_found:ht_tab_not_found"}
    assert e.actions("click_market_outcome")[0]["args"]["half"] is True
    assert len(e.actions("click_market_outcome")) == 1   # no retry loop
    assert e.actions("click_first") == []                # bare "No" never clicked


def test_bare_yes_is_never_clicked_page_wide_when_market_missing(ext):
    e = ext(Ext({"click_market_outcome": [{"ok": False, "reason": "market_not_found"}]}))
    r = _add(_sel("Both Teams to Score (BTTS)", "Yes - Both Teams Will Score"))
    assert r == {"ok": False, "reason": "outcome_not_found:market_not_found"}
    assert e.actions("click_first") == []


def test_over_under_is_never_clicked_page_wide_when_market_missing(ext):
    # "Under 2.5" page-wide could be the 1st-half line: refused.
    e = ext(Ext({"click_market_outcome": [{"ok": False, "reason": "market_not_found"}],
                 "click_first": [{"ok": True}]}))
    r = _add(_sel("Over/Under 2.5", "Under 2.5 Goals"))
    assert r == {"ok": False, "reason": "outcome_not_found:market_not_found"}
    assert e.actions("click_first") == []


def test_old_extension_falls_back_to_click_first(ext):
    e = ext(Ext({"click_market_outcome": [{"type": "bridge.error", "code": "unknown_action",
                                           "detail": "click_market_outcome"}],
                 "click_first": [{"ok": True}]}))
    assert _add(_sel("Both Teams to Score (BTTS)", "Yes - Both Teams Will Score"))["ok"] is True
    assert len(e.actions("click_market_outcome")) == 1 and e.actions("click_first")


def test_old_extension_never_clicks_over_under(ext):
    e = ext(Ext({"click_market_outcome": [{"type": "bridge.error", "code": "unknown_action",
                                           "detail": "click_market_outcome"}],
                 "click_first": [{"ok": True}]}))
    r = _add(_sel("Over/Under 2.5", "Under 2.5 Goals"))
    assert r == {"ok": False, "reason": "extension_outdated:no_line_check"}
    assert e.actions("click_first") == []


# ─── stake ───────────────────────────────────────────────────────────
def _stake(stake, legs=2):
    return asyncio.run(_enter_stake(BridgeClient("u"), stake, legs))


def test_stake_is_tapped_on_keypad_one_digit_at_a_time(ext):
    e = ext(Ext({"focus_stake": [{"ok": False}, {"ok": True}],
                 "tap_key": [{"keypad": False}, {"keypad": True},
                             {"ok": True, "keypad": True}]}))
    assert _stake("12.5") == "ok"
    assert e.actions("focus_stake")[0]["args"]["multi"] is True
    keys = [f["args"]["key"] for f in e.actions("tap_key")]
    assert keys == ["", "", "1", "2", ".", "5"]
    assert e.actions("type_stake") == [] and e.actions("fill_first") == []


def test_stake_is_typed_when_no_keypad(ext):
    e = ext(Ext({"focus_stake": [{"ok": True}], "tap_key": [{"keypad": False}],
                 "type_stake": [{"ok": True}]}))
    assert _stake("1", legs=1) == "ok"
    assert e.actions("type_stake")[0]["args"] == {"value": "1"}
    assert e.actions("focus_stake")[0]["args"]["multi"] is False


def test_stake_field_missing_is_reported(ext):
    ext(Ext({"focus_stake": [{"ok": False}]}))
    assert _stake("1") == "not_found"


def test_old_extension_stake_uses_legacy_fill(ext):
    ext(Ext({"focus_stake": [{"type": "bridge.error", "code": "unknown_action",
                              "detail": "focus_stake"}]}))
    assert _stake("1") == "legacy"


@pytest.mark.parametrize("shown,stake,ok", [
    ("C$1.00", "1", True), ("1", "1", True), ("$12.50", "12.5", True),
    ("10", "1", False), ("1", "10", False), ("", "1", False), (None, "1", False),
    # ticket 347646: the "(x1)" in Betway's wager label is not the stake
    ("Wager (x1)$20", "20.0", True), ("Wager (x1)$0.00", "20.0", False),
    ("Wager (x1)\n$1.00", "1", True), ("Wager (x1)$1", "20.0", False),
])
def test_stake_check_is_numeric(shown, stake, ok):
    assert _stake_matches(shown, stake) is ok


# ─── JS actions on a fake Betway DOM ────────────────────────────────────
JS = r"""
import { DOM_ACTIONS } from "EXT/dom_actions.js";
const A = Object.fromEntries(Object.entries(DOM_ACTIONS).map(([k, f]) =>
  [k, new Function("return (" + f.toString() + ")")()]));   // serialised like Chrome
function node(o = {}) {
  const n = { tag: o.tag || "DIV", text: o.text || "", attrs: o.attrs || {}, kids: [], parent: null,
    w: o.w ?? 10, clicked: 0, events: [], className: o.cls || "",
    get tagName() { return this.tag; },
    get innerText() { return this.text || this.kids.map((k) => k.innerText).join(" "); },
    get textContent() { return this.innerText; },
    get parentElement() { return this.parent; },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    getBoundingClientRect() { return { width: this.w, height: 10 }; },
    click() { this.clicked++; if (o.onclick) o.onclick(this); },
    focus() {}, scrollIntoView() {}, dispatchEvent(e) { this.events.push(e.type); },
    contains(x) { for (let p = x; p; p = p.parent) if (p === this) return true; return false; },
    matches(sel) { return match(this, sel); },
    closest(sel) { for (let p = this; p; p = p.parent) if (match(p, sel)) return p; return null; },
    querySelectorAll(sel) { return all(this).filter((x) => x !== this && match(x, sel)); },
    add(...ks) { for (const k of ks) { k.parent = this; this.kids.push(k); } return this; } };
  return n;
}
function all(r) { return [r, ...r.kids.flatMap(all)]; }
function one(n, s) {
  s = s.trim();
  let m;
  if ((m = s.match(/^\[data-testid='([^']+)'\]$/))) return n.attrs["data-testid"] === m[1];
  if ((m = s.match(/^\[data-testid\*='([^']+)' i\]$/))) return (n.attrs["data-testid"] || "").toLowerCase().includes(m[1]);
  if (s === "[role='button']") return n.attrs.role === "button";
  if (s === "[data-ndk-stake]") return "data-ndk-stake" in n.attrs;
  if (s === "section") return n.tag === "SECTION";
  if (/^(button|h2|h3|h4|header)$/.test(s)) return n.tag === s.toUpperCase();
  if ((m = s.match(/^button\[aria-label='([^']+)'\]$/))) return n.tag === "BUTTON" && n.attrs["aria-label"] === m[1];
  return false;
}
function match(n, sel) { return sel.split(",").some((s) => one(n, s)); }
let ROOT;
globalThis.document = { get body() { return null; }, activeElement: null,
  querySelectorAll(sel) { return all(ROOT).filter((x) => match(x, sel)); } };
globalThis.getComputedStyle = () => ({ display: "block", visibility: "visible" });
globalThis.MouseEvent = class { constructor(t) { this.type = t; } };

function market(label, outs, { expanded = true, tabs = null } = {}) {
  const hdr = node({ tag: "BUTTON", text: label, attrs: { "data-testid": "table-header",
    "aria-expanded": String(expanded) } });
  const sec = node({ tag: "SECTION", attrs: { "data-testid": "market-table-section" } }).add(hdr);
  if (tabs) for (const [id, active] of tabs)
    sec.add(node({ tag: "BUTTON", text: id, attrs: { "data-testid": id, "aria-selected": String(active) } }));
  const o = outs.map(([nm, odds]) => node({ tag: "BUTTON", text: odds,
    attrs: { "data-testid": "outcome", ...(nm ? { "data-outcomename": nm } : {}) }, w: expanded ? 10 : 0 }));
  sec.add(...o);
  hdr.attrs["aria-expanded"] = String(expanded);
  return { sec, hdr, o };
}
const out = {};
// 1X2: odds-only buttons -> position 2 (away) inside Win/Draw/Win, not the BTTS section
let wdw = market("Win/Draw/Win", [[null, "2.10"], [null, "3.30"], [null, "3.60"]]);
let btts = market("Both Teams to Score", [["Yes", "1.80"], ["No", "1.95"]]);
ROOT = node().add(wdw.sec, btts.sec);
out.x12 = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"], variants: ["Away Win", "Away", "Dimona"], pos: 2 });
out.x12clicks = wdw.o.map((b) => b.clicked);
// BTTS Yes by name inside its own section
out.btts = A.click_market_outcome({ labels: ["Both Teams to Score"], variants: ["Yes - Both Teams Will Score", "Yes"], pos: 0 });
out.bttsclicks = btts.o.map((b) => b.clicked);
// collapsed DNB section: first call expands, nothing else clicked
let dnb = market("Draw No Bet", [["Kfar Saba 1928", "1.50"], ["Dimona", "2.40"]], { expanded: false });
ROOT = node().add(dnb.sec);
out.dnb1 = A.click_market_outcome({ labels: ["Draw No Bet"], variants: ["Dimona"], pos: 1 });
out.dnbHdr = dnb.hdr.clicked;
for (const b of dnb.o) b.w = 10; dnb.hdr.attrs["aria-expanded"] = "true";
out.dnb2 = A.click_market_outcome({ labels: ["Draw No Bet"], variants: ["Dimona"], pos: 1 });
out.dnbclicks = dnb.o.map((b) => b.clicked);
// HT market without a 1st-half tab is refused; with an inactive tab it switches first
let ft = market("Both Teams To Score", [["Yes", "1.8"], ["No", "1.9"]]);
ROOT = node().add(ft.sec);
out.htNoTab = A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1, half: true, tabWaits: 8 });
out.htNoTabClicks = ft.o.map((b) => b.clicked);
let ht = market("Both Teams To Score", [["Yes", "1.8"], ["No", "1.9"]], { tabs: [["full time", true], ["1st half", false]] });
ROOT = node().add(ht.sec);
out.ht1 = A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1, half: true });
out.missing = A.click_market_outcome({ labels: ["Double Chance"], variants: [], pos: 0 });

// ticket 347646: a same-game parlay mixing full-time and half-time picks.
// The half-time legs leave Betway's "1st Half" tab active; the full-time
// 1X2 leg is matched by POSITION and the 1st Half table holds the same
// three buttons, so the period must be confirmed before any click.
const wdwTabs = (active) => market("Win/Draw/Win",
  [[null, "1.20"], [null, "6.50"], [null, "11.0"]],
  { tabs: [["full time", active === "full"], ["1st half", active === "half"]] });
let pIn = wdwTabs("half");                 // FC Porto vs Nacional, 2026-12-28
ROOT = node().add(pIn.sec);
out.periodInherited = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"],
  variants: ["Home Win", "Home", "FC Porto"], pos: 0, half: false, tabTries: 3 });
out.periodInheritedClicks = pIn.o.map((b) => b.clicked);
let pFt = wdwTabs("full");                 // Full Time tab active -> allowed
ROOT = node().add(pFt.sec);
out.periodFt = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"],
  variants: ["Home Win"], pos: 0, half: false, tabTries: 3 });
out.periodFtClicks = pFt.o.map((b) => b.clicked);
let pHt = wdwTabs("half");                 // 1st Half tab active, HT pick -> allowed
ROOT = node().add(pHt.sec);
out.periodHt = A.click_market_outcome({ labels: ["Win/Draw/Win"],
  variants: ["Home Win"], pos: 0, half: true, tabTries: 3 });
out.periodHtClicks = pHt.o.map((b) => b.clicked);
// the Full Time tab is switched back to while clicks remain
let pSw = wdwTabs("half");
ROOT = node().add(pSw.sec);
out.periodSwitch = A.click_market_outcome({ labels: ["Win/Draw/Win", "1X2"],
  variants: ["Home Win"], pos: 0, half: false, tabTries: 0 });
out.periodSwitchTab = pSw.sec.kids.filter((k) => k.attrs["data-testid"] === "full time")[0].clicked;
out.periodSwitchClicks = pSw.o.map((b) => b.clicked);
// no readable tab state, but the button itself names the other period
let pBtn = market("Win/Draw/Win", [["Porto 1st Half", "1.20"], ["Draw 1st Half", "6.50"]]);
ROOT = node().add(pBtn.sec);
out.periodByButton = A.click_market_outcome({ labels: ["Win/Draw/Win"],
  variants: ["Porto 1st Half"], pos: 0, half: false });
out.periodByButtonClicks = pBtn.o.map((b) => b.clicked);
// stake: wager field click, keypad probe, digit tap
const wf = node({ attrs: { "data-testid": "wager-field" } });
const kp = node({ attrs: { "data-testid": "bet-keypad" } }).add(
  node({ tag: "BUTTON", text: "1", attrs: { "data-testid": "keypad-digit-1" } }),
  node({ tag: "BUTTON", text: "0" }));
ROOT = node().add(wf);
out.probeNone = A.tap_key({ key: "" });
out.focus = A.focus_stake({ selectors: ["[data-testid='wager-field']"], multi: false });
out.wfEvents = wf.events; out.wfClicked = wf.clicked;
ROOT = node().add(wf, kp);
out.probe = A.tap_key({ key: "" });
out.tap1 = A.tap_key({ key: "1" }); out.tap0 = A.tap_key({ key: "0" });
out.keyClicks = kp.kids.map((b) => b.clicked);
out.wfMarked = wf.getAttribute("data-ndk-stake");
// ticket 347646: long slip, Singles field first in the page, Parlay field
// typed into; only the field actually focused carries the mark
const single = node({ attrs: { "data-testid": "wager-field" } });
const parlayWf = node({ attrs: { "data-testid": "wager-field" } });
const parlay = node({ text: "10 Pick Parlay" }).add(parlayWf);
ROOT = node({ w: 100 }).add(node({ text: "Singles (9)", w: 100 }).add(single), parlay);
out.focusMulti = A.focus_stake({ selectors: ["[data-testid='wager-field']"], multi: true });
out.markSingle = single.getAttribute("data-ndk-stake");
out.markParlay = parlayWf.getAttribute("data-ndk-stake");
out.markOld = wf.getAttribute("data-ndk-stake");
out.focusNone = (ROOT = node(), A.focus_stake({ selectors: ["[data-testid='wager-field']"] }));
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_js_actions_on_fake_betway_dom(tmp_path):
    f = tmp_path / "h.mjs"
    f.write_text(JS.replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    out = json.loads(subprocess.run(["node", str(f)], capture_output=True, text=True,
                                    check=True).stdout)
    assert out["x12"]["ok"] and out["x12"]["via"] == "position" and out["x12clicks"] == [0, 0, 1]
    assert {k: v for k, v in out["btts"].items() if k != "market"} == {"ok": True, "via": "name", "name": "yes"} and out["bttsclicks"] == [1, 0]
    assert out["dnb1"] == {"ok": False, "reason": "expanding", "pending": True} and out["dnbHdr"] == 1
    assert out["dnb2"]["ok"] and out["dnbclicks"] == [0, 1]
    assert out["htNoTab"] == {"ok": False, "reason": "ht_tab_not_found"}
    assert out["htNoTabClicks"] == [0, 0]
    assert out["ht1"] == {"ok": False, "reason": "tab_switched", "pending": True}
    assert out["missing"] == {"ok": False, "reason": "market_not_found"}
    assert out["probeNone"] == {"keypad": False}
    assert out["focus"] == {"ok": True, "testid": "wager-field"} and out["wfClicked"] == 1
    assert out["wfEvents"] == ["pointerdown", "mousedown", "pointerup", "mouseup"]
    assert out["probe"] == {"keypad": True}
    assert out["tap1"] == {"ok": True, "keypad": True} and out["tap0"] == {"ok": True, "keypad": True}
    assert out["keyClicks"] == [1, 1]
    assert out["focusNone"] == {"ok": False}
    assert out["wfMarked"] == "1"
    assert out["focusMulti"]["ok"] and out["markParlay"] == "1" and out["markSingle"] is None


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_full_time_pick_is_never_taken_from_the_1st_half_table(tmp_path):
    """Ticket 347646 (FC Porto vs Nacional, 2026-12-28).

    Three half-time legs left Betway's "1st Half" tab active.  The next
    leg was the full-time "1X2 Match Result - Home Win", matched by
    position because Betway shows only odds on those buttons, so it was
    added from the 1st Half table and reached the slip as "Porto 1st Half
    - Win/Draw/Win".  Nothing may be clicked unless the active period is
    the one the pick asked for.
    """
    f = tmp_path / "h.mjs"
    f.write_text(JS.replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    out = json.loads(subprocess.run(["node", str(f)], capture_output=True, text=True,
                                    check=True).stdout)

    # the reported failure: refused, and no button touched
    assert out["periodInherited"]["ok"] is False
    assert out["periodInherited"]["reason"] == "period_tab_unconfirmed"
    assert out["periodInherited"]["want"] == "full" and out["periodInherited"]["active"] == "half"
    assert out["periodInheritedClicks"] == [0, 0, 0]

    # the matching period still clicks, both ways round
    assert out["periodFt"]["ok"] and out["periodFtClicks"] == [1, 0, 0]
    assert out["periodHt"]["ok"] and out["periodHtClicks"] == [1, 0, 0]

    # while tab clicks remain, the Full Time tab is switched back to
    assert out["periodSwitch"] == {"ok": False, "reason": "tab_switched", "pending": True}
    assert out["periodSwitchTab"] == 1 and out["periodSwitchClicks"] == [0, 0, 0]

    # no readable tab state: the button's own wording still blocks it
    assert out["periodByButton"]["ok"] is False
    assert out["periodByButton"]["reason"] == "period_tab_unconfirmed"
    assert out["periodByButtonClicks"] == [0, 0]
