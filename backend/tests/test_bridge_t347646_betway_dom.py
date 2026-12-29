"""Ticket 347646: the extension on a jsdom page shaped like live Betway.

* Full Time tab is li[data-testid='marketGroup.fullTime'] (probe_1h_tab.log),
  so a 1X2 pick must switch to it instead of reading the 1st Half table.
* A Bet Builder+ slip prints the match once per event group, above its
  legs: each leg read must carry its own match so the Over/Under check
  can match it (prod 29 Dec: "UnderU 1.5 1st Half - Total Goals").
* A closed multi slip bar is opened before the legs are read.
* Runs refuse an extension copy without the ext_info build stamp.
"""
import asyncio
import json
import pathlib
import shutil
import subprocess

import pytest

import betway_bridge as bb

APP = pathlib.Path(__file__).resolve().parents[2]
EXT = APP / "companion" / "extension" / "dom_actions.js"
PRE_28_DEC = APP / ".support_backups" / "2026-12-29_t347646" / "dom_actions.before_period_guard.js"
JSDOM = APP / "frontend" / "node_modules" / "jsdom"

pytestmark = pytest.mark.skipif(not (shutil.which("node") and JSDOM.exists()),
                                reason="node + jsdom needed")

HARNESS = r"""
import { createRequire } from "module";
const require = createRequire(process.argv[2] + "/");
const { JSDOM } = require("jsdom");
const A = await import(process.argv[3]);
const ser = (fn) => (0, eval)("(" + fn.toString() + ")");   // serialised like Chrome
const mk = (html) => {
  const dom = new JSDOM(`<!DOCTYPE html><body>${html}</body>`);
  const w = dom.window;
  const hidden = (el) => { for (let e = el; e; e = e.parentElement) if (e.style && e.style.display === "none") return true; return false; };
  w.Element.prototype.getBoundingClientRect = function () {
    const z = hidden(this) ? 0 : 10; return { width: z, height: z, top: 0, left: 0, bottom: z, right: z };
  };
  w.Element.prototype.scrollIntoView = function () {};
  globalThis.window = w; globalThis.document = w.document; globalThis.Node = w.Node;
  globalThis.getComputedStyle = (el) => w.getComputedStyle(el);
  return w.document;
};
const out = {};

// ── 1X2 on a match whose market opened on the 1st Half tab ──
const TAB = `
<div data-testid="market-table-section">
  <div data-testid="table-header" aria-expanded="true"><span data-testid="table-header-title">Win/Draw/Win</span></div>
  <ul data-testid="list" role="tablist">
    <li data-testid="marketGroup.fullTime" data-navitemid="marketGroup.fullTime" role="tab" aria-selected="false" class="NavBarItem__Item-sc-77bc5716-1 htDkOe"><span data-testid="marketGroup.fullTime-link">Full Time </span></li>
    <li data-testid="1st half" role="tab" aria-selected="true" class="NavBarItem__Item-sc-77bc5716-1"><span data-testid="1st half-link">1st Half </span></li>
  </ul>
  <div id="ft" style="display:none">
    <button data-testid="outcome" data-outcomename="Hull City" data-p="FT">2.10</button>
    <button data-testid="outcome" data-outcomename="Draw" data-p="FT">3.20</button>
    <button data-testid="outcome" data-outcomename="Leeds United" data-p="FT">3.40</button>
  </div>
  <div id="ht">
    <button data-testid="outcome" data-outcomename="Hull City" data-p="HT">2.90</button>
    <button data-testid="outcome" data-outcomename="Draw" data-p="HT">2.00</button>
    <button data-testid="outcome" data-outcomename="Leeds United" data-p="HT">3.90</button>
  </div>
</div>`;
for (const mode of ["direct", "serialised"]) {
  const d = mk(TAB);
  const clicked = [];
  d.querySelectorAll("[data-testid='outcome']").forEach((b) => b.addEventListener("click", () => clicked.push(b.dataset.p + ":" + b.dataset.outcomename)));
  // Betway's NavBar: a click on the tab (or its label) makes it the active one.
  d.querySelectorAll("li[role='tab']").forEach((li) => li.addEventListener("click", () => {
    d.querySelectorAll("li[role='tab']").forEach((x) => x.setAttribute("aria-selected", String(x === li)));
    const ft = li.dataset.testid === "marketGroup.fullTime";
    d.getElementById("ft").style.display = ft ? "" : "none";
    d.getElementById("ht").style.display = ft ? "none" : "";
  }));
  const fn = mode === "direct" ? A.clickMarketOutcome : ser(A.clickMarketOutcome);
  let st = { tabTries: 0, expandTries: 0, tabWaits: 0 }, r, steps = [];
  for (let i = 0; i < 12; i++) {
    r = fn({ labels: ["Win/Draw/Win", "Result", "Match Result"], variants: ["Leeds United"], pos: 2, half: false, ...st });
    steps.push(r.reason || "ok");
    if (!r.pending) break;
    if (r.reason === "tab_switched") st.tabTries++;
    else if (r.reason === "expanding") st.expandTries++;
    else st.tabWaits++;
  }
  out["tab_" + mode] = { ok: !!r.ok, reason: r.reason || null, clicked, steps };
}

// ── Bet Builder+ slip: one match header per event group (spaces between
// parts, as Chrome innerText reads them: prod "UnderU 1.5 1st Half - Total Goals") ──
const SLIP = `
<div data-testid="betslip">
  <div class="tabs"><span>All</span> <span>Singles</span> <span>Multiples</span> </div>
  <div class="bb"><div class="bb-title">Bet Builder+</div>
    <div class="group">
      <div class="ev"><span>Hull City - Leeds United</span> <span>Tomorrow 2:30 PM</span> </div>
      <div class="leg"><div><span>No</span> <span>1st Half - Both Teams To Score</span> </div> <button data-testid="delete-item">x</button></div>
      <div class="leg"><div><span>UnderU 1.5</span> <span>1st Half - Total Goals</span> </div> <button data-testid="delete-item">x</button></div>
      <div class="leg"><div><span>Leeds United</span> <span>Win/Draw/Win</span> </div> <button data-testid="delete-item">x</button></div>
    </div>
    <div class="group">
      <div class="ev"><span>Everton - Manchester City</span> <span>Tomorrow 5:00 PM</span> </div>
      <div class="leg"><div><span>Everton</span> <span>Win/Draw/Win</span> </div> <button data-testid="delete-item">x</button></div>
      <div class="leg"><div><span>Over 1.5</span> <span>Total Goals</span> </div> <button data-testid="delete-item">x</button></div>
    </div>
    <div class="group">
      <div class="ev"><span>Tottenham - Brighton</span> <span>Tomorrow 7:30 PM</span> </div>
      <div class="leg"><div><span>Brighton</span> <span>Win/Draw/Win</span> </div> <button data-testid="delete-item">x</button></div>
    </div>
  </div>
  <div class="foot">6 Pick Parlay Bet Builder+ <div data-testid="wager-field"><input></div></div>
</div>`;
for (const mode of ["direct", "serialised"]) {
  mk(SLIP);
  const fn = mode === "direct" ? A.slipLegs : ser(A.slipLegs);
  out["slip_" + mode] = fn({ expand: false });
}

// ── closed multi slip: only the bar is on screen ──
{
  const d = mk(`<header data-testid="multi-betslip-bar">5 Bet Slip Parlay Odds -142</header>`);
  let opened = 0; d.querySelector("header").addEventListener("click", () => opened++);
  const r = A.slipLegs({ expand: true });
  out.bar = { expanded: r.expanded || null, opened };
}
out.ext = A.extInfo ? A.extInfo() : null;
process.stdout.write(JSON.stringify(out));
"""


def _run(tmp_path, src: pathlib.Path):
    mod = tmp_path / "dom_actions.mjs"
    shutil.copy(src, mod)
    h = tmp_path / "h.mjs"
    h.write_text(HARNESS)
    res = subprocess.run(["node", str(h), str(JSDOM.parent), mod.as_uri()],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


HT_UNDER = {"home_team": "Hull City", "away_team": "Leeds",   # as named in prod ("Hull City vs Leeds")
            "market_label": "HT O/U 1.5", "market": "HT O/U 1.5", "pick": "Under 1.5"}
FT_OVER = {"home_team": "Everton", "away_team": "Manchester City",
           "market_label": "Over/Under 1.5", "market": "Over/Under 1.5", "pick": "Over 1.5"}


def _found(legs, sel):
    t = bb._totals_pick(sel)
    assert t and t.get("line"), t
    return any(bb._slip_leg_matches(x, sel, t) for x in legs)


@pytest.mark.parametrize("mode", ["direct", "serialised"])
def test_1x2_switches_to_betways_full_time_tab(tmp_path, mode):
    r = _run(tmp_path, EXT)["tab_" + mode]
    assert r["ok"] and r["clicked"] == ["FT:Leeds United"], r
    assert "tab_switched" in r["steps"]


@pytest.mark.skipif(not PRE_28_DEC.exists(), reason="pre-28-Dec copy not kept")
def test_pre_28_dec_copy_picks_the_1st_half_table(tmp_path):
    """What the customer's Chrome did on 29 Dec (prod: '... 1st Half - Win/Draw/Win')."""
    r = _run(tmp_path, PRE_28_DEC)["tab_direct"]
    assert r["clicked"] == ["HT:Leeds United"], r


@pytest.mark.parametrize("mode", ["direct", "serialised"])
def test_bet_builder_legs_carry_their_own_match(tmp_path, mode):
    legs = _run(tmp_path, EXT)["slip_" + mode]["legs"]
    assert len(legs) == 6, legs
    assert all(x.startswith("Hull City - Leeds United") for x in legs[:3]), legs
    assert all(x.startswith("Everton - Manchester City") for x in legs[3:5]), legs
    assert "Tottenham - Brighton" in legs[5] and "Leeds" not in legs[5] and "Everton" not in legs[5]
    assert _found(legs, HT_UNDER) and _found(legs, FT_OVER)
    wrong_line = {**HT_UNDER, "market_label": "HT O/U 2.5", "market": "HT O/U 2.5", "pick": "Under 2.5"}
    assert not _found(legs, wrong_line)
    wrong_period = {**HT_UNDER, "market_label": "Over/Under 1.5", "market": "Over/Under 1.5"}
    assert not _found(legs, wrong_period)


def test_previous_copy_reads_legs_without_the_match(tmp_path):
    """Reproduces prod 29 Dec 06:17/06:19 IST: the correct leg was rejected."""
    old = APP / ".support_backups" / "2026-12-29_t347646b" / "dom_actions.before.js"
    if not old.exists():
        pytest.skip("backup not kept")
    legs = _run(tmp_path, old)["slip_direct"]["legs"]
    assert any("UnderU 1.5" in x for x in legs) and not _found(legs, HT_UNDER)


def test_closed_multi_slip_bar_is_opened_before_reading(tmp_path):
    assert _run(tmp_path, EXT)["bar"] == {"expanded": "[data-testid='multi-betslip-bar']", "opened": 1}


def test_extension_reports_a_build_new_enough_to_bet(tmp_path):
    ext = _run(tmp_path, EXT)["ext"]
    assert ext["build"][:10] >= bb.EXT_MIN_BUILD


class _Cli:
    def __init__(self, reply):
        self.reply = reply

    async def exec(self, action, args):
        assert action == "ext_info"
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


@pytest.mark.parametrize("reply,outdated", [
    (bb.BridgeError("exec_failed", "unknown_action: ext_info"), True),   # copy before this fix
    ({"v": 1, "build": "2026-12-20.x"}, True),
    ({"v": 1}, True),
    ({"v": 1, "build": "2026-12-29.t347646"}, False),
])
def test_old_extension_copy_is_refused(reply, outdated):
    assert asyncio.run(bb._extension_outdated(_Cli(reply))) is outdated


def test_outdated_run_stops_before_touching_the_slip(monkeypatch):
    calls = []

    class Cli:
        def __init__(self, uid):
            pass

        async def navigate(self, url):
            calls.append("navigate")
            return {"ok": True}

        async def exec(self, action, args):
            calls.append(action)
            if action == "ext_info":
                raise bb.BridgeError("exec_failed", "unknown_action: ext_info")
            return {"v": 1}

        async def screenshot(self):
            return ""

    monkeypatch.setattr(bb, "BridgeClient", Cli)
    out = asyncio.run(bb.run_bridge_parlay(None, "u", {
        "selections": [{"home_team": "A", "away_team": "B", "market_label": "1X2 Match Result",
                        "selection": "Home Win"}], "stake": 1, "action": "place"}))
    assert out["success"] is False and out["stage"] == "extension_outdated"
    assert "chrome://extensions" in out["message"]
    assert calls == ["navigate", "ext_info"]


@pytest.mark.parametrize("text,ok", [
    ("Hull City - Leeds United | UnderU 1.5 1st Half - Total Goals", True),   # prod 29 Dec wording
    ("Hull City - Leeds United | Under1.5 1st Half - Total Goals", True),
    ("Hull City - Leeds United | U 1.5 1st Half - Total Goals", True),
    ("Hull City - Leeds United | OverO 1.5 1st Half - Total Goals", False),   # other side
    ("Hull City - Leeds United | UnderU 1.5 Total Goals", False),             # full time
    ("Hull City - Leeds United | UnderU 2.5 1st Half - Total Goals", False),  # other line
    ("UnderU 1.5 1st Half - Total Goals", False),                             # no match shown
])
def test_slip_leg_wording_from_live_betway(text, ok):
    t = bb._totals_pick(HT_UNDER)
    assert bb._slip_leg_matches(text, HT_UNDER, t) is ok
