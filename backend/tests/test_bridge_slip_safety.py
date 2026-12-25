"""Betway slip hygiene + placement confirmation (25 Dec, ticket follow-up).

Betway's slip is server-side: picks from an aborted slip stayed on it and
were placed with the next slip (a 1-pick slip went in as a 3-pick parlay),
and a placed bet was reported as failed because the confirmation was read
once, with selectors the extension cannot run.

* Python: every run starts from an empty Betway slip; a slip that holds
  anything but this run's picks is never staked; a failed run clears what
  it added; Betway's confirmation is awaited; no confirmation = uncertain.
* JS: slipState / clearSlipStep / placementStatus on a fake Betway DOM.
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
from betway_automation import enrich_selection_with_locators  # noqa: E402

TARGET = "https://betway.com/g/en-ca/"


class Betway:
    """Fake extension + Betway slip.  ``slip`` persists across runs."""

    def __init__(self, slip=(), stuck=0, readable=True, confirm_after=0,
                 refuse=None, fail_markets=(), late=()):
        self.slip = list(slip)          # picks on Betway's own slip
        self.stuck = stuck              # picks the delete control can't remove
        self.readable = readable
        self.confirm_after = confirm_after   # polls before "Bet successfully placed"
        self.refuse = refuse
        self.fail_markets = set(fail_markets)
        self.late = list(late)          # picks Betway shows only after hydration
        self.placed = []                # receipts
        self.place_clicks = 0
        self.polls = 0
        self.staked = False
        self.actions = []

    async def rpc(self, user_id, frame, timeout=30.0):
        t = frame["type"]
        res = {"type": f"{t}.result"}
        if t == "bridge.navigate":
            return {**res, "ok": True}
        if t == "bridge.screenshot":
            return {**res, "data_url": "data:image/png;base64,SHOT"}
        if t != "bridge.exec":
            return {**res, "ok": True}
        a, args = frame["action"], frame.get("args") or {}
        self.actions.append(a)
        return {**res, "result": self.do(a, args)}

    def do(self, a, args):
        if a == "page_info":
            return {"href": "https://betway.com/g/en-ca/sports/event/1", "markets": 5}
        if a == "slip_state":
            if self.late and len(self.actions) > 6:
                self.slip += self.late
                self.late = []
            n = len(self.slip)
            return {"v": 1, "count": n if self.readable else None, "deletes": n}
        if a == "clear_slip_step":
            if len(self.slip) > self.stuck:
                self.slip.pop(0)
                return {"v": 1, "removed": 1, "left": len(self.slip)}
            return {"v": 1, "removed": 0, "left": 0}
        if a == "click_market_outcome":
            if args["labels"][0] in self.fail_markets:
                return {"ok": False, "reason": "market_not_found"}
            self.slip.append(args["labels"][0])
            return {"ok": True, "via": "name", "name": "x"}
        if a == "focus_stake":
            return {"ok": True, "testid": "wager-field"}
        if a == "tap_key":
            return {"keypad": False}
        if a == "type_stake":
            self.staked = True
            return {"ok": True}
        if a == "text_first":
            return "1"
        if a == "click_first":
            if self.staked:
                self.place_clicks += 1
                if not self.refuse:
                    self.placed.append(list(self.slip))
                return {"ok": True}
            return {"ok": False}
        if a == "placement_status":
            self.polls += 1
            if self.refuse:
                return {"v": 1, "placed": False, "error": self.refuse}
            if self.place_clicks and self.polls > self.confirm_after:
                return {"v": 1, "placed": True, "betId": "BW-12345",
                        "legs": len(self.placed[-1]) if len(self.placed[-1]) > 1 else None}
            return {"v": 1, "placed": False}
        return {"ok": False}


@pytest.fixture
def run(monkeypatch):
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", no_sleep)
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/sports/event/1")

    def go(bw, sels, **kw):
        mod = sys.modules.get("routes.companion_routes")
        if mod is not None and hasattr(mod, "_bridge_rpc"):
            monkeypatch.setattr(mod, "_bridge_rpc", bw.rpc)
        else:
            class _Shim:
                companion_mode = None
                _bridge_rpc = staticmethod(bw.rpc)
            monkeypatch.setitem(sys.modules, "routes.companion_routes", _Shim)
        req = {"selections": sels, "stake": "1", "betway_url": TARGET, "action": "place", **kw}
        return asyncio.run(betway_bridge.run_bridge_parlay(None, "u", req))
    return go


def _sel(market="1X2 Match Result", pick="Home Win", home="Al Ittifaq Maqaba", away="A'Ali"):
    return enrich_selection_with_locators({
        "home_team": home, "away_team": away, "country": "Bahrain", "league": "Premier League",
        "market_label": market, "pick": pick, "odds": 1.75})


def test_leftover_picks_are_removed_and_only_this_slip_is_placed(run):
    # the 25 Dec 09:21 case: two picks left by the aborted 09:17 slip
    bw = Betway(slip=["MO Bejaia DNB", "Kolea DNB"])
    out = run(bw, [_sel()])
    assert out["success"] is True and out["stage"] == "placed"
    assert bw.placed == [["Win/Draw/Win"]]          # one pick, not a 3-pick parlay
    assert out["bet_id"] == "BW-12345" and out["uncertain"] is False


def test_slip_that_cannot_be_emptied_adds_nothing(run):
    bw = Betway(slip=["old A", "old B"], stuck=2)
    out = run(bw, [_sel()])
    assert out["stage"] == "slip_not_empty" and out["success"] is False
    assert "click_market_outcome" not in bw.actions and bw.place_clicks == 0


def test_extra_pick_on_slip_blocks_placement_and_is_cleared(run):
    # leftover picks render only after the start-of-run check (late hydration)
    bw = Betway(late=["old A", "old B"])
    out = run(bw, [_sel()])
    assert out["success"] is False and out["stage"] in ("slip_mismatch", "incomplete_slip")
    assert bw.place_clicks == 0
    assert bw.slip == []                              # cleared after the failed run


def test_unreadable_slip_is_never_staked(run):
    bw = Betway(readable=False)
    out = run(bw, [_sel()])
    assert out["stage"] == "slip_mismatch" and "Could not read" in out["message"]
    assert bw.place_clicks == 0 and "type_stake" not in bw.actions


def test_aborted_parlay_leaves_betway_slip_empty(run):
    # customer's issue: an aborted slip kept its picks on Betway
    bw = Betway(fail_markets={"Draw No Bet"})
    out = run(bw, [_sel(), _sel("Draw No Bet (DNB)", "Away Win (Draw Refunded)", "Tiaret", "Kolea")],
              require_all_legs=True)
    assert out["success"] is False and out["stage"] == "incomplete_slip"
    assert bw.slip == [] and out.get("slip_cleared") == 1
    assert bw.place_clicks == 0


def test_confirmation_is_awaited(run):
    bw = Betway(confirm_after=6)                      # Betway shows it ~3s later
    out = run(bw, [_sel()])
    assert out["success"] is True and out["stage"] == "placed" and bw.polls == 7


def test_no_confirmation_is_uncertain_not_failed(run):
    bw = Betway(confirm_after=10_000)
    out = run(bw, [_sel()])
    assert out["success"] is False and out["stage"] == "no_confirmation"
    assert out["uncertain"] is True and bw.place_clicks == 1
    assert "check My Bets" in out["message"]
    assert bw.polls == int(betway_bridge.PLACE_CONFIRM_TIMEOUT_S / betway_bridge.PLACE_POLL_S) + 1


def test_betway_refusal_is_reported(run):
    bw = Betway(refuse="odds have changed")
    out = run(bw, [_sel()])
    assert out["stage"] == "placement_rejected" and out["uncertain"] is False
    assert "odds have changed" in out["message"] and bw.placed == []


# ── JS on a fake Betway DOM ──
JS = r'''
import { DOM_ACTIONS } from "EXT/dom_actions.js";
const A = Object.fromEntries(Object.entries(DOM_ACTIONS).map(([k, f]) =>
  [k, new Function("return (" + f.toString() + ")")()]));
function one(n, s) {
  s = s.trim(); let m;
  if ((m = s.match(/^\[(data-testid|data-test|role)='([^']+)'\]$/))) return n.attrs[m[1]] === m[2];
  if ((m = s.match(/^\[data-testid\*='([^']+)' i\]$/))) return (n.attrs["data-testid"] || "").toLowerCase().includes(m[1]);
  if ((m = s.match(/^\[data-testid\^='([^']+)'\]$/))) return (n.attrs["data-testid"] || "").startsWith(m[1]);
  if (/^[a-z0-9]+$/.test(s)) return n.tag === s.toUpperCase();
  return false;
}
const match = (n, sel) => sel.split(",").some((s) => one(n, s));
function node(tag, attrs = {}, text = "", w = 10) {
  const n = { tag: tag.toUpperCase(), attrs, text, kids: [], parent: null, clicked: 0, w,
    get innerText() { return [this.text, ...this.kids.map((k) => k.innerText)].filter(Boolean).join("\n"); },
    get textContent() { return this.innerText; },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    getBoundingClientRect() { return { width: this.w, height: 10 }; },
    click() { this.clicked++; if (this.onclick) this.onclick(); },
    querySelectorAll(sel) { return all(this).filter((x) => x !== this && match(x, sel)); },
    add(...ks) { for (const k of ks) { k.parent = this; this.kids.push(k); } return this; } };
  return n;
}
const all = (r) => [r, ...r.kids.flatMap(all)];
let ROOT;
globalThis.document = { querySelectorAll: (s) => all(ROOT).filter((x) => match(x, s)),
  querySelector: (s) => all(ROOT).find((x) => match(x, s)) || null };
globalThis.getComputedStyle = () => ({ display: "block", visibility: "visible" });
const out = {};
// slip with a parlay header and three delete buttons
const dels = [1, 2, 3].map(() => node("button", { "data-testid": "delete-item" }));
const qb = node("div", { "data-testid": "quickbet" }).add(node("span", {}, "3 Pick Parlay"), ...dels);
ROOT = node("body").add(node("nav", {}, "My Bets 3"), qb);
out.hdr = A.slip_state();
out.step = A.clear_slip_step({ expand: true });
out.delClicks = dels.map((d) => d.clicked);
// no header: delete rows count
ROOT = node("body").add(node("div", { "data-testid": "betslip" }).add(
  node("button", { "data-testid": "delete-item" }), node("button", { "data-testid": "delete-item" })));
out.dels = A.slip_state();
// nothing readable
ROOT = node("body").add(node("div", {}, "Home"));
out.none = A.slip_state();
// quickbet with odds rows only (Browserless quickbet_odds fallback)
ROOT = node("body").add(node("div", { "data-testid": "quickbet" }).add(
  node("span", { "data-testid": "quickbet-odds" }, "1.75"), node("span", {}, "Wager")));
out.qbo = A.slip_state();
ROOT = node("body").add(node("div", {}, "Home"));
out.noneStep = A.clear_slip_step({ expand: true });
// collapsed quickbet: View All clicked once, never when expand=false
const va = node("button", {}, "View All");
ROOT = node("body").add(node("div", { "data-testid": "quickbet" }).add(node("span", {}, "Wager"), va));
out.expand = A.clear_slip_step({ expand: true });
out.noExpand = A.clear_slip_step({ expand: false });
out.vaClicks = va.clicked;
// receipt as in the 09:21 screenshot
ROOT = node("body").add(node("div", { "data-testid": "quickbet" }).add(
  node("span", {}, "Bet successfully placed"), node("span", {}, "3 Pick Parlay"),
  node("span", {}, "MO Bejaia, ESM Kolea, Al Ittifaq Maqaba"), node("span", {}, "Active Bets (3)")));
out.placed = A.placement_status();
// slip still open, nothing yet
ROOT = node("body").add(node("div", { "data-testid": "quickbet" }).add(node("span", {}, "1 Bet Slip"),
  node("button", {}, "Place Bet")));
out.pending = A.placement_status();
// refusal
ROOT = node("body").add(node("div", { "data-testid": "betslip" }).add(node("p", {}, "The odds have changed")));
out.refused = A.placement_status();
// headline outside a slip root
ROOT = node("body").add(node("div", {}).add(node("h3", {}, "Bet successfully placed")));
out.headline = A.placement_status();
console.log(JSON.stringify(out));
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_slip_actions_on_fake_betway_dom(tmp_path):
    f = tmp_path / "s.mjs"
    f.write_text(JS.replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    out = json.loads(subprocess.run(["node", str(f)], capture_output=True, text=True,
                                    check=True).stdout)
    assert out["hdr"]["count"] == 3 and out["hdr"]["source"] == "header" and out["hdr"]["deletes"] == 3
    assert out["step"] == {"v": 1, "removed": 1, "left": 2} and out["delClicks"] == [1, 0, 0]
    assert out["dels"]["count"] == 2 and out["dels"]["source"] == "delete_items"
    assert out["none"]["count"] is None and out["none"]["v"] == 1
    assert out["qbo"]["count"] == 1 and out["qbo"]["source"] == "quickbet_odds"
    assert out["noneStep"] == {"v": 1, "removed": 0, "left": 0}
    assert out["expand"]["expanded"] == "view_all" and out["noExpand"]["removed"] == 0
    assert "expanded" not in out["noExpand"] and out["vaClicks"] == 1
    assert out["placed"]["placed"] is True and out["placed"]["legs"] == 3 and out["placed"]["error"] is None
    assert out["pending"]["placed"] is False and out["pending"]["error"] is None
    assert out["refused"]["placed"] is False and out["refused"]["error"].lower() == "odds have changed"
    assert out["headline"]["placed"] is True
