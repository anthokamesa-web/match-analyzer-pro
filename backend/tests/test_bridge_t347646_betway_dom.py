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
  globalThis.MouseEvent = w.MouseEvent; globalThis.KeyboardEvent = w.KeyboardEvent; globalThis.Event = w.Event;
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
    assert ext["build"] >= bb.EXT_MIN_BUILD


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
    ({"v": 1, "build": "2026-12-29.t347646"}, True),     # 29 Dec morning copy: 1st Half 1X2
    ({"v": 1, "build": "2026-12-29.t347646.2"}, True),   # before the slip check / balance read
    ({"v": 1, "build": "2027-01-01.slipcheck.1"}, False),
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


# ── 29 Dec afternoon (IST), production with this morning's fix loaded ──
# 15:53: Full Time 1X2 picks placed as "1st Half - Win/Draw/Win" (Betway receipt).
# 15:57: 8-pick slip, only the open "Hull City vs. Leeds United" SGP was read;
#        the rest sat in closed "Singles (8)" / "More Multiples (2)".
MORNING = APP / ".support_backups" / "2026-12-29_t347646c" / "dom_actions.before.js"

HARNESS2 = HARNESS.split("const out = {};")[0] + r"""
const out = {};
const run = (html, args) => {
  const d = mk(html); const clicked = [];
  d.querySelectorAll("[data-testid='outcome']").forEach((b) => b.addEventListener("click", () => clicked.push(b.dataset.p)));
  let st = { tabTries: 0, expandTries: 0, tabWaits: 0 }, r;
  for (let i = 0; i < 12; i++) {
    r = A.clickMarketOutcome({ ...args, ...st });
    if (!r.pending) break;
    if (r.reason === "tab_switched") st.tabTries++; else if (r.reason === "expanding") st.expandTries++; else st.tabWaits++;
  }
  return { ok: !!r.ok, reason: r.reason || null, market: r.market || null, clicked };
};
const sec = (title, p) => `<section data-testid="market-table-section"><header data-testid="table-header" aria-expanded="true"><span data-testid="table-header-title">${title}</span></header>
  <button data-testid="outcome" data-outcomename="Hull City" data-p="${p}:H">2.1</button><button data-testid="outcome" data-outcomename="Draw" data-p="${p}:D">3.2</button><button data-testid="outcome" data-outcomename="Leeds United" data-p="${p}:A">3.4</button></section>`;
const X12 = { labels: ["Win/Draw/Win", "Result", "Match Result", "Full Time Result", "Match Odds", "Match Winner", "1X2"], variants: [], pos: 2, half: false };
out.onlyHalf = run(sec("1st Half - Win/Draw/Win", "HT"), X12);
out.onlyCombo = run(sec("Win/Draw/Win &amp; Both Teams To Score", "COMBO"), X12);
out.both = run(sec("1st Half - Win/Draw/Win", "HT") + sec("Win/Draw/Win", "FT"), X12);
out.htLeg = run(sec("Win/Draw/Win", "FT") + sec("1st Half - Win/Draw/Win", "HT"),
                { labels: ["1st Half - Win/Draw/Win"], variants: [], pos: 2, half: true });

// 15:57 slip: closed Singles (8), open Hull SGP, closed More Multiples (2)
const SLIP57 = `<div data-testid="betslip">
 <div class="sec"><span>Singles (8)</span> <svg></svg></div>
 <div class="sgp"><div><span>SGP</span> <span>Hull City vs. Leeds United</span></div>
  <div class="leg"><span>Draw or Leeds United</span> <span>Double Chance</span> <button data-testid="delete-item">x</button></div>
  <div class="leg"><span>Over0.5</span> <span>1st Half - Total Goals</span> <button data-testid="delete-item">x</button></div>
  <div class="leg"><span>Over1.5</span> <span>Total Goals</span> <button data-testid="delete-item">x</button></div>
  <div class="bet"><span>3 Pick Same Game Parlay</span> <a>Hull City vs. Leeds United</a> <div data-testid="wager-field"><input></div></div>
 </div>
 <div class="sec"><span>More Multiples (2)</span> <svg></svg></div>
</div>`;
{
  const d = mk(SLIP57); let s = 0, m = 0;
  d.querySelectorAll(".sec span")[0].addEventListener("click", () => s++);
  d.querySelectorAll(".sec span")[1].addEventListener("click", () => m++);
  out.legs57 = A.slipLegs({ expand: true }); out.singlesClicks = s;
  out.stake57 = A.focusStake({ selectors: ["[data-testid='wager-field']"], multi: true, picks: [3, 8], events: 3 });
  out.multiplesClicks = m;
  out.sgpMarked = !!d.querySelector("[data-ndk-stake]");
}
{
  const d = mk(SLIP57.replace("</div>\n</div>", "</div>\n <div class=\"bet\"><span>3 Pick Parlay Bet Builder+</span> <div data-testid=\"wager-field\" id=\"whole\"><input></div></div>\n</div>"));
  out.stakeWhole = A.focusStake({ selectors: ["[data-testid='wager-field']"], multi: true, picks: [3, 8], events: 3 });
  out.wholeMarked = d.getElementById("whole").getAttribute("data-ndk-stake");
}
{
  // one match only: its same-game parlay IS the whole slip
  const d = mk(SLIP57);
  out.stakeOneMatch = A.focusStake({ selectors: ["[data-testid='wager-field']"], multi: true, picks: [3], events: 1 });
}
process.stdout.write(JSON.stringify(out));
"""


def _run2(tmp_path, src):
    mod = tmp_path / "dom_actions.mjs"
    shutil.copy(src, mod)
    h = tmp_path / "h2.mjs"
    h.write_text(HARNESS2)
    res = subprocess.run(["node", str(h), str(JSDOM.parent), mod.as_uri()],
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


def test_full_time_1x2_never_taken_from_a_1st_half_or_combo_section(tmp_path):
    out = _run2(tmp_path, EXT)
    assert out["onlyHalf"] == {"ok": False, "reason": "market_not_found", "market": None, "clicked": []}
    assert out["onlyCombo"]["clicked"] == [] and not out["onlyCombo"]["ok"]
    assert out["both"]["clicked"] == ["FT:A"] and out["both"]["market"] == "Win/Draw/Win"
    if MORNING.exists():                               # 1st Half picks: same as before
        assert out["htLeg"] == _run2(tmp_path, MORNING)["htLeg"]


@pytest.mark.skipif(not MORNING.exists(), reason="morning copy not kept")
def test_morning_copy_took_the_1st_half_section(tmp_path):
    """Reproduces the 15:53 IST receipt: 'Leeds United 1st Half - Win/Draw/Win'."""
    assert _run2(tmp_path, MORNING)["onlyHalf"]["clicked"] == ["HT:A"]


def test_closed_singles_list_is_opened_and_same_game_box_never_staked(tmp_path):
    out = _run2(tmp_path, EXT)
    assert out["legs57"]["expanded"] == "singles" and out["singlesClicks"] == 1
    assert out["stake57"] == {"ok": False, "expanded": "multiples"} and out["multiplesClicks"] == 1
    assert out["sgpMarked"] is False
    assert out["stakeWhole"]["ok"] and out["wholeMarked"] == "1"
    assert out["stakeOneMatch"]["ok"]


SEL_1553 = [
    {"home_team": "Hull City", "away_team": "Leeds", "market_label": "1X2 Match Result", "pick": "Away Win"},
    {"home_team": "Tottenham", "away_team": "Brighton", "market_label": "1X2 Match Result", "pick": "Away Win"},
    {"home_team": "Everton", "away_team": "Manchester City", "market_label": "HT O/U 0.5", "pick": "Over 0.5"},
]


def test_15_53_slip_would_now_stop_before_the_stake():
    legs = [  # Betway's singles on the 15:53 IST receipt, as the reader joins them
        "Leeds United 1st Half - Win/Draw/Win Hull City vs. Leeds United Today 2:30 PM Wager (x1) $0.00 2.30",
        "Brighton 1st Half - Win/Draw/Win Tottenham vs. Brighton Today 2:30 PM Wager (x1) $0.00 2.75",
        "Over0.5 1st Half - Total Goals Everton vs. Manchester City Today 3:15 PM Wager (x1) $0.00 1.25",
    ]
    msg = bb._slip_period_problem(legs, SEL_1553)
    assert msg and "Hull City" in msg and "1st Half - Win/Draw/Win" in msg
    good = ["Leeds United Win/Draw/Win Hull City vs. Leeds United",
            "Brighton Win/Draw/Win Tottenham vs. Brighton",
            "Over0.5 1st Half - Total Goals Everton vs. Manchester City"]
    assert bb._slip_period_problem(good, SEL_1553) is None
    # a 1st Half BTTS asked for does not excuse a 1st Half result on the same match
    mixed = SEL_1553 + [{"home_team": "Hull City", "away_team": "Leeds", "market_label": "HT BTTS", "pick": "No"}]
    assert bb._slip_period_problem(legs[:1], mixed)


def test_legs_from_every_scroll_read_are_kept(monkeypatch):
    reads = iter([{"v": 1, "legs": ["Hull City vs. Leeds United | Over1.5 Total Goals"]},
                  {"v": 1, "legs": ["Tottenham vs. Brighton | Over 1.5 Total Goals"]}])

    class Cli:
        async def exec(self, action, args):
            if action == "slip_legs":
                return next(reads, {"v": 1, "legs": []})
            return 100

    monkeypatch.setattr(bb, "_sleep", lambda *_: asyncio.sleep(0))
    sels = [{"home_team": "Hull City", "away_team": "Leeds", "market_label": "Over/Under 1.5", "pick": "Over 1.5 Goals"},
            {"home_team": "Tottenham", "away_team": "Brighton", "market_label": "Over/Under 1.5", "pick": "Over 1.5 Goals"}]
    assert asyncio.run(bb._check_slip_totals(Cli(), sels)) is None
