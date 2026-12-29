"""Session Bridge Over/Under: side AND exact goal line, never position.

Betway listed the Total Goals buttons as just "over" / "under"
(data-outcomename has no goal line), so the old name match failed with
outcome_not_in_market.  Now:

* clickMarketOutcome describes every button (data-outcomename,
  aria-label, visible text, row label), finds the line wherever it is
  certain, and clicks only the one button whose side AND line match —
  full time and 1st half.  No line, a conflicting line or two matches
  means nothing is clicked.  Position is never used.
* betway_bridge logs every button and where the line was found, refuses
  a pick with no exact line, never falls back to a page-wide or
  old-extension click, and — before the stake — checks Betway's slip
  shows the same match, market, line and side.

Fake DOM / fake transport only: no Betway, no bets.
"""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import shutil
import subprocess
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from betway_automation import enrich_selection_with_locators  # noqa: E402
from betway_bridge import (BridgeClient, _add_leg, _market_click_args,  # noqa: E402
                           _slip_leg_matches, _totals_pick)
from tests import test_bridge_market_and_stake as _ms  # noqa: E402
from tests import test_bridge_slip_safety as _ss  # noqa: E402

Ext, Betway = _ms.Ext, _ss.Betway
ext, run = _ms.ext, _ss.run          # shared fixtures

TARGET = "https://betway.com/g/en-ca/"


def _sel(market="Over/Under 2.5", pick="Over 2.5", home="Arsenal", away="Chelsea"):
    return enrich_selection_with_locators({
        "home_team": home, "away_team": away, "country": "England", "league": "Premier League",
        "market_label": market, "pick": pick, "odds": 1.85})


def _add(sel):
    return asyncio.run(_add_leg(BridgeClient("u"), sel, TARGET))


# ─── pick parsing ────────────────────────────────────────────────────
@pytest.mark.parametrize("market,pick,want", [
    ("Over/Under 2.5", "Over 2.5", {"side": "over", "line": "2.5"}),
    ("Over/Under 2.5 Goals", "Under 2.5 Goals", {"side": "under", "line": "2.5"}),
    ("Over/Under 2.5 Goals", "Over", {"side": "over", "line": "2.5"}),
    ("HT O/U 1.5", "Under", {"side": "under", "line": "1.5"}),
    ("1st Half Over/Under 0.5", "Over", {"side": "over", "line": "0.5"}),
    ("Total Goals O/U", "Under 3.50 Goals", {"side": "under", "line": "3.5"}),
    ("Total Goals", "Over", {"side": "over", "line": None}),          # no line anywhere
    ("Over/Under", "Over 1.5 or 2.5", {"side": None, "line": None}),   # two lines named
    ("1X2 Match Result", "Home Win", None),
    ("Both Teams to Score (BTTS)", "Yes", None),
])
def test_totals_pick_reads_side_and_exact_line(market, pick, want):
    assert _totals_pick({"market_label": market, "pick": pick}) == want


def test_click_args_never_allow_name_or_position_for_totals():
    a = _market_click_args(_sel("HT O/U 1.5", "Under"))
    assert a["totals"] == {"side": "under", "line": "1.5"}
    assert a["variants"] == [] and a["pos"] is None and a["half"] is True
    assert _market_click_args(_sel("Over/Under 2.5", "Over 2.5"))["half"] is False
    assert "totals" not in _market_click_args(_sel("1X2 Match Result", "Home Win"))


# ─── leg flow ────────────────────────────────────────────────────────
def test_pick_without_exact_line_clicks_nothing(ext):
    e = ext(Ext({"click_first": [{"ok": True}]}))
    assert _add(_sel("Total Goals", "Over")) == {"ok": False, "reason": "line_unknown"}
    assert e.frames == []          # no navigation, no click of any kind


BUTTONS = [
    {"outcomename": "Over", "aria": "", "text": "O 1.5 1.30", "row": "", "side": "over",
     "line": 1.5, "src": "text"},
    {"outcomename": "Under", "aria": "", "text": "U 1.5 3.40", "row": "", "side": "under",
     "line": 1.5, "src": "text"},
    {"outcomename": "Over", "aria": "", "text": "O 2.5 1.85", "row": "", "side": "over",
     "line": 2.5, "src": "text"},
]


def test_success_logs_every_button_and_where_the_line_is(ext, caplog):
    ext(Ext({"click_market_outcome": [{"ok": True, "via": "side_and_line", "name": "over 2.5",
                                       "line_checked": True, "buttons": BUTTONS,
                                       "line_found_in": ["text"]}]}))
    caplog.set_level(logging.INFO, logger="betway.bridge")
    assert _add(_sel())["ok"] is True
    msgs = [r.getMessage() for r in caplog.records]
    rows = [m for m in msgs if "Total Goals button[" in m]
    assert len(rows) == 3
    assert ("data-outcomename='Over' aria-label='' text='O 2.5 1.85' row='' -> side=over "
            "line=2.5 (text)") in rows[2]
    assert any("wanted over 2.5; goal line found in: text; result=clicked over 2.5" in m
               for m in msgs)


def test_line_not_found_is_refused_and_logged_as_warning(ext, caplog):
    bare = [{"outcomename": "Over", "aria": "", "text": "1.85", "row": "", "side": "over",
             "line": None, "src": "none"},
            {"outcomename": "Under", "aria": "", "text": "1.95", "row": "", "side": "under",
             "line": None, "src": "none"}]
    e = ext(Ext({"click_market_outcome": [{"ok": False, "reason": "line_not_found",
                                           "line_checked": True, "buttons": bare,
                                           "names": ["over ?", "under ?"], "line_found_in": []}],
                 "click_first": [{"ok": True}]}))
    caplog.set_level(logging.INFO, logger="betway.bridge")
    r = _add(_sel())
    assert r == {"ok": False,
                 "reason": "outcome_not_found:line_not_found (page shows: over ?, under ?)"}
    assert e.actions("click_first") == []
    warn = [x.getMessage() for x in caplog.records if x.levelno == logging.WARNING]
    assert sum("Total Goals button[" in m for m in warn) == 2
    assert any("goal line found in: nowhere; result=line_not_found" in m for m in warn)


def test_extension_without_line_matcher_never_clicks(ext):
    e = ext(Ext({"click_market_outcome": [{"ok": False, "reason": "outcome_not_in_market",
                                           "names": ["over", "under"]}],
                 "click_first": [{"ok": True}]}))
    assert _add(_sel()) == {"ok": False, "reason": "extension_outdated:no_line_check"}
    assert e.actions("click_first") == []
    assert len(e.actions("click_market_outcome")) == 1


# ─── slip check before stake ─────────────────────────────────────────
FT = {"side": "over", "line": "2.5"}


@pytest.mark.parametrize("text,ok", [
    ("Arsenal v Chelsea Total Goals Over 2.5 1.85", True),
    ("Arsenal vs Chelsea | Total Goals | O 2.5 | 1.85", True),
    ("Arsenal - Chelsea Total Goals Over (2.50) 1.85", True),
    ("Arsenal v Chelsea Total Goals Over 3.5 2.40", False),       # other line
    ("Arsenal v Chelsea Total Goals Under 2.5 1.95", False),      # other side
    ("Arsenal v Chelsea Total Goals 1st Half Over 2.5 6.00", False),   # half time
    ("Liverpool v Everton Total Goals Over 2.5 1.70", False),     # other match
    ("Arsenal v Chelsea Win/Draw/Win Arsenal 2.10", False),       # other market
    ("Arsenal v Chelsea Total Goals Over 2.55 1.85", False),
])
def test_slip_leg_must_show_match_market_line_and_side(text, ok):
    assert _slip_leg_matches(text, _sel(), FT) is ok


def test_half_time_leg_must_show_first_half_on_slip():
    s = _sel("HT O/U 0.5", "Over")
    t = {"side": "over", "line": "0.5"}
    assert _slip_leg_matches("Arsenal v Chelsea Total Goals - 1st Half Over 0.5 1.40", s, t)
    assert not _slip_leg_matches("Arsenal v Chelsea Total Goals Over 0.5 1.05", s, t)


class SlipBetway(Betway):
    def __init__(self, legs=None, **kw):
        super().__init__(**kw)
        self.legs = legs

    def do(self, a, args):
        if a == "slip_legs":
            if self.legs is None:
                return {"__error__": True}
            return {"v": 1, "legs": list(self.legs), "source": "delete_items"}
        return super().do(a, args)

    async def rpc(self, user_id, frame, timeout=30.0):
        if frame.get("action") == "slip_legs" and self.legs is None:
            return {"type": "bridge.error", "code": "unknown_action", "detail": "slip_legs"}
        return await super().rpc(user_id, frame, timeout)


STAKE = {"focus_stake", "tap_key", "type_stake"}


def test_wrong_line_on_slip_stops_before_stake(run):
    bw = SlipBetway(legs=["Arsenal v Chelsea Total Goals Over 3.5 2.40"])
    out = run(bw, [_sel()])
    assert out["success"] is False and out["stage"] == "slip_leg_mismatch"
    assert "Over 2.5" in out["message"] and "Over 3.5" in out["message"]
    assert not (STAKE & set(bw.actions)) and bw.place_clicks == 0 and bw.placed == []


def test_matching_slip_goes_on_to_stake(run):
    bw = SlipBetway(legs=["Arsenal v Chelsea Total Goals Over 2.5 1.85"])
    out = run(bw, [_sel()])
    assert "slip_legs" in bw.actions
    assert bw.actions.index("slip_legs") < bw.actions.index("focus_stake")
    assert out["stage"] != "slip_leg_mismatch"


def test_unreadable_slip_legs_stop_before_stake(run):
    bw = SlipBetway(legs=None)
    out = run(bw, [_sel()])
    assert out["stage"] == "slip_leg_mismatch" and "Update the extension" in out["message"]
    assert not (STAKE & set(bw.actions))


def test_slips_without_over_under_skip_the_line_check(run):
    # Ticket 347646: the legs are now read for the 1st Half check too, but
    # a slip with no Over/Under leg and nothing wrong goes on to the stake.
    bw = SlipBetway(legs=[])
    out = run(bw, [_sel("1X2 Match Result", "Home Win")])
    assert out["stage"] != "slip_leg_mismatch" and "focus_stake" in bw.actions


# ─── extension on a fake Betway DOM ──────────────────────────────────
JS = r"""
import { DOM_ACTIONS } from "EXT/dom_actions.js";
const A = Object.fromEntries(Object.entries(DOM_ACTIONS).map(([k, f]) =>
  [k, new Function("return (" + f.toString() + ")")()]));   // serialised like Chrome
function node(o = {}) {
  const n = { tag: o.tag || "DIV", text: o.text || "", attrs: o.attrs || {}, kids: [], parent: null,
    w: o.w ?? 10, clicked: 0, className: "",
    get tagName() { return this.tag; },
    get children() { return this.kids; },
    get innerText() { return this.text || this.kids.map((k) => k.innerText).join(" "); },
    get textContent() { return this.innerText; },
    get parentElement() { return this.parent; },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    getBoundingClientRect() { return { width: this.w, height: 10 }; },
    click() { this.clicked++; }, scrollIntoView() {},
    contains(x) { for (let p = x; p; p = p.parent) if (p === this) return true; return false; },
    matches(sel) { return match(this, sel); },
    closest(sel) { for (let p = this; p; p = p.parent) if (match(p, sel)) return p; return null; },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) { return all(this).filter((x) => x !== this && match(x, sel)); },
    add(...ks) { for (const k of ks) { k.parent = this; this.kids.push(k); } return this; } };
  return n;
}
function all(r) { return [r, ...r.kids.flatMap(all)]; }
function one(n, s) {
  s = s.trim();
  let m;
  if ((m = s.match(/^\[data-testid='([^']+)'\]$/))) return n.attrs["data-testid"] === m[1];
  if (s === "section") return n.tag === "SECTION";
  if (/^(button|h2|h3|h4|header)$/.test(s)) return n.tag === s.toUpperCase();
  return false;
}
function match(n, sel) { return sel.split(",").some((s) => one(n, s)); }
let ROOT;
globalThis.document = { querySelectorAll(sel) { return all(ROOT).filter((x) => match(x, sel)); } };
globalThis.getComputedStyle = () => ({ display: "block", visibility: "visible" });

const btn = (attrs, text) => node({ tag: "BUTTON", text, attrs: { "data-testid": "outcome", ...attrs } });
function totalGoals(title, { tabs = null } = {}) {
  const hdr = node({ tag: "BUTTON", attrs: { "data-testid": "table-header", "aria-expanded": "true" } })
    .add(node({ tag: "SPAN", text: title, attrs: { "data-testid": "table-header-title" } }));
  const sec = node({ tag: "SECTION", attrs: { "data-testid": "market-table-section" } }).add(hdr);
  if (tabs) for (const [id, on] of tabs)
    sec.add(node({ tag: "BUTTON", text: id, attrs: { "data-testid": id, "aria-selected": String(on) } }));
  return sec;
}
const call = (sec, totals, extra = {}) => {
  ROOT = node().add(sec);
  return A.click_market_outcome({ labels: ["Total Goals"], variants: ["Over", "O 2.5"], pos: 0,
                                  totals, ...extra });
};
const clicks = (bs) => bs.map((b) => b.clicked);
const out = {};

// L1 line in the visible text, names carry no line (what Betway showed)
let s = totalGoals("Total Goals");
let b = [["Over", "O 1.5 1.30"], ["Under", "U 1.5 3.40"], ["Over", "O 2.5 1.85"], ["Under", "U 2.5 1.95"]]
  .map(([nm, t]) => btn({ "data-outcomename": nm }, t));
s.add(...b);
out.text = call(s, { side: "over", line: "2.5" }); out.textClicks = clicks(b);

// L2 line in the row label, buttons show only odds
s = totalGoals("Total Goals");
b = [];
for (const [ln, o, u] of [["1.5", "1.30", "3.40"], ["2.5", "1.85", "1.95"], ["3.5", "2.90", "1.40"]]) {
  const bo = btn({ "data-outcomename": "Over" }, o), bu = btn({ "data-outcomename": "Under" }, u);
  b.push(bo, bu);
  s.add(node().add(node({ tag: "SPAN", text: ln }), bo, bu));
}
out.row = call(s, { side: "under", line: "2.5" }); out.rowClicks = clicks(b);

// L3 line in aria-label
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over", "aria-label": "Over 2.5 Goals" }, "1.85"),
     btn({ "data-outcomename": "Under", "aria-label": "Under 2.5 Goals" }, "1.95")];
s.add(...b);
out.aria = call(s, { side: "over", line: "2.5" }); out.ariaClicks = clicks(b);

// L3b aria holds only the price -> not a line
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over", "aria-label": "Over 1.85" }, "1.85"),
     btn({ "data-outcomename": "Under", "aria-label": "Under 1.95" }, "1.95")];
s.add(...b);
out.ariaOdds = call(s, { side: "over", line: "1.85" }); out.ariaOddsClicks = clicks(b);

// L4 line only in a line-specific section title
s = totalGoals("Total Goals 2.5");
b = [btn({ "data-outcomename": "Over" }, "1.85"), btn({ "data-outcomename": "Under" }, "1.95")];
s.add(...b);
out.title = call(s, { side: "under", line: "2.5" }); out.titleClicks = clicks(b);
for (const x of b) x.clicked = 0;
out.titleOther = call(s, { side: "under", line: "3.5" }); out.titleOtherClicks = clicks(b);

// L5 the reported page: "over" / "under", no line anywhere -> nothing, even with pos 0
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over" }, "1.85"), btn({ "data-outcomename": "Under" }, "1.95")];
s.add(...b);
out.none = call(s, { side: "over", line: "2.5" }); out.noneClicks = clicks(b);

// L5b visible text "Over 1.85": the price is never read as a line
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over" }, "Over 1.85"), btn({ "data-outcomename": "Under" }, "Under 1.95")];
s.add(...b);
out.oddsAsLine = call(s, { side: "over", line: "1.85" }); out.oddsAsLineClicks = clicks(b);

// L6 conflicting sources (name says 2.5, row says 3.5) -> uncertain
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over 2.5" }, "1.85"), btn({ "data-outcomename": "Under 2.5" }, "1.95")];
s.add(node().add(node({ tag: "SPAN", text: "3.5" }), ...b));
out.conflict = call(s, { side: "over", line: "2.5" }); out.conflictClicks = clicks(b);

// L7 two buttons claim Over 2.5 -> ambiguous
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over" }, "O 2.5 1.85"), btn({ "data-outcomename": "Over" }, "O 2.5 1.86")];
s.add(...b);
out.dup = call(s, { side: "over", line: "2.5" }); out.dupClicks = clicks(b);

// L8 half time: switch to the 1st Half tab first, then side + line
s = totalGoals("Total Goals", { tabs: [["full time", true], ["1st half", false]] });
b = [btn({ "data-outcomename": "Over" }, "O 0.5 1.40"), btn({ "data-outcomename": "Under" }, "U 0.5 2.75")];
s.add(...b);
out.ht1 = call(s, { side: "under", line: "0.5" }, { half: true }); out.ht1Clicks = clicks(b);
s.kids.find((k) => k.attrs["data-testid"] === "1st half").attrs["aria-selected"] = "true";
out.ht2 = call(s, { side: "under", line: "0.5" }, { half: true, tabTries: 1 }); out.ht2Clicks = clicks(b);
s = totalGoals("Total Goals");
b = [btn({ "data-outcomename": "Over" }, "O 0.5 1.40")];
s.add(...b);
out.htNoTab = call(s, { side: "over", line: "0.5" }, { half: true, tabWaits: 8 }); out.htNoTabClicks = clicks(b);

// L9 no line requested
out.noWant = call(totalGoals("Total Goals").add(btn({ "data-outcomename": "Over" }, "O 2.5 1.85")),
                  { side: "over", line: null });

// slipLegs: one text per leg card
const leg = (t) => node().add(node({ text: t }), node({ tag: "BUTTON", attrs: { "data-testid": "delete-item" } }));
ROOT = node({ attrs: { "data-testid": "betslip" } }).add(
  node().add(leg("Arsenal v Chelsea Total Goals Over 2.5 1.85"), leg("Leeds v Derby 1X2 Leeds 2.10")));
out.legs = A.slip_legs({});
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_extension_matches_side_and_line_on_fake_betway(tmp_path):
    f = tmp_path / "h.mjs"
    f.write_text(JS.replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)

    assert o["text"]["ok"] and o["text"]["via"] == "side_and_line" and o["text"]["name"] == "over 2.5"
    assert o["textClicks"] == [0, 0, 1, 0] and o["text"]["line_found_in"] == ["text"]
    b0 = o["text"]["buttons"][0]
    assert b0 == {"outcomename": "Over", "aria": "", "text": "O 1.5 1.30", "row": "",
                  "side": "over", "line": 1.5, "src": "text"}

    assert o["row"]["ok"] and o["rowClicks"] == [0, 0, 0, 1, 0, 0]
    assert o["row"]["line_found_in"] == ["row"] and o["row"]["buttons"][3]["row"] == "2.5"

    assert o["aria"]["ok"] and o["ariaClicks"] == [1, 0] and o["aria"]["line_src"] == "aria-label"
    assert o["ariaOdds"]["reason"] == "line_not_found" and o["ariaOddsClicks"] == [0, 0]

    assert o["title"]["ok"] and o["titleClicks"] == [0, 1] and o["title"]["line_src"] == "title"
    assert o["titleOther"]["reason"] == "line_not_found" and o["titleOtherClicks"] == [0, 0]

    assert o["none"] == {**o["none"], "ok": False, "reason": "line_not_found"}
    assert o["noneClicks"] == [0, 0] and o["none"]["names"] == ["over ?", "under ?"]
    assert o["none"]["line_found_in"] == []
    assert o["oddsAsLine"]["reason"] == "line_not_found" and o["oddsAsLineClicks"] == [0, 0]

    assert o["conflict"]["reason"] == "line_not_found" and o["conflictClicks"] == [0, 0]
    assert o["conflict"]["buttons"][0]["src"] == "conflict"
    assert o["dup"]["reason"] == "line_ambiguous" and o["dupClicks"] == [0, 0]

    assert o["ht1"] == {"ok": False, "reason": "tab_switched", "pending": True}
    assert o["ht1Clicks"] == [0, 0]
    assert o["ht2"]["ok"] and o["ht2Clicks"] == [0, 1] and o["ht2"]["name"] == "under 0.5"
    assert o["htNoTab"] == {"ok": False, "reason": "ht_tab_not_found"} and o["htNoTabClicks"] == [0]

    assert o["noWant"]["reason"] == "line_unknown"
    assert o["legs"] == {"v": 1, "source": "delete_items",
                         "legs": ["Arsenal v Chelsea Total Goals Over 2.5 1.85",
                                  "Leeds v Derby 1X2 Leeds 2.10"]}
