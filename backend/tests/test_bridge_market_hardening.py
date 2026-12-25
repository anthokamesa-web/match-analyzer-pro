"""Market click hardening (Browserless parity, 25 Dec).

* JS: the section is found by Betway's own title node first, so a
  promo button with the same words elsewhere never wins; a 1st-half tab
  marked active by a CSS-module class or a parent tab is not re-clicked;
  tab switching and expanding stop after a few tries so an unknown
  marker can never loop until timeout.
* Python: _click_market_outcome tells the extension how often it already
  switched tab / expanded.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_bridge_market_and_stake import JS, ROOT  # noqa: E402
import betway_bridge  # noqa: E402

HARNESS = JS.split("const out = {};")[0]
SCEN = r'''
const out = {};
// promo button with the same words sits before the real section; the real
// header's text carries extra words, only its title node is exact.
const promo = node({ tag: "BUTTON", text: "Double Chance Boost" });
let dc = market("Double Chance  i", [["Home or Draw", "1.2"], ["Draw or Away", "2.1"], ["Home or Away", "1.3"]]);
dc.sec.add(node({ text: "Double Chance", attrs: { "data-testid": "table-header-title" } }));
ROOT = node().add(promo, dc.sec);
out.dc = A.click_market_outcome({ labels: ["Double Chance"], variants: ["Home or Draw"], pos: 0 });
out.dcClicks = dc.o.map((b) => b.clicked); out.promo = promo.clicked;
// 1st-half tab active by CSS-module class: no tab click, outcome clicked
let h1 = market("Both Teams To Score", [["Yes", "1.8"], ["No", "1.9"]], { tabs: [["full time", false], ["1st half", false]] });
const t1 = h1.sec.kids.find((k) => k.attrs["data-testid"] === "1st half");
t1.className = "tab_tab__a1 tab_selected__x9";
ROOT = node().add(h1.sec);
out.css = A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1, half: true });
out.cssTab = t1.clicked; out.cssClicks = h1.o.map((b) => b.clicked);
// tab that never shows a marker: after 3 switches the outcome is clicked
let h2 = market("Both Teams To Score", [["Yes", "1.8"], ["No", "1.9"]], { tabs: [["1st half", false]] });
ROOT = node().add(h2.sec);
out.loop2 = A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1, half: true, tabTries: 2 });
out.loop3 = A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1, half: true, tabTries: 3 });
out.loopClicks = h2.o.map((b) => b.clicked);
// half-time takes exact titles only: a longer title is not the HT market
let ht = market("Both Teams To Score - Bonus", [["Yes", "1.8"], ["No", "1.9"]], { tabs: [["1st half", true]] });
ROOT = node().add(ht.sec);
out.htExact = A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1, half: true });
// collapsed section: header clicked at most twice
let cl = market("Draw No Bet", [["A", "1.5"], ["B", "2.4"]], { expanded: false });
ROOT = node().add(cl.sec);
out.ex0 = A.click_market_outcome({ labels: ["Draw No Bet"], variants: ["B"], pos: 1, expandTries: 0 });
out.ex2 = A.click_market_outcome({ labels: ["Draw No Bet"], variants: ["B"], pos: 1, expandTries: 2 });
out.exHdr = cl.hdr.clicked;
console.log(JSON.stringify(out));
'''


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_market_click_hardening_on_fake_betway_dom(tmp_path):
    f = tmp_path / "h.mjs"
    f.write_text((HARNESS + SCEN).replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    out = json.loads(subprocess.run(["node", str(f)], capture_output=True, text=True,
                                    check=True).stdout)
    assert out["dc"]["ok"] and out["dcClicks"] == [1, 0, 0] and out["promo"] == 0
    assert out["css"]["ok"] and out["cssTab"] == 0 and out["cssClicks"] == [0, 1]
    assert out["loop2"] == {"ok": False, "reason": "tab_switched", "pending": True}
    assert out["loop3"]["ok"] and out["loopClicks"] == [0, 1]
    assert out["htExact"] == {"ok": False, "reason": "market_not_found"}
    assert out["ex0"] == {"ok": False, "reason": "expanding", "pending": True}
    assert out["ex2"].get("pending") is not True and out["exHdr"] == 1


class _Cli:
    def __init__(self, results):
        self.results, self.sent = list(results), []

    async def exec(self, action, args):
        self.sent.append((action, dict(args)))
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


def test_retry_counts_are_sent_to_extension(monkeypatch):
    async def no_sleep(*_):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", no_sleep)
    pend = lambda r: {"ok": False, "reason": r, "pending": True}  # noqa: E731
    cli = _Cli([pend("expanding"), pend("tab_switched"), pend("tab_switched"), {"ok": True, "via": "name"}])
    r = asyncio.run(betway_bridge._click_market_outcome(cli, {"labels": ["BTTS"], "variants": ["No"], "pos": 1, "half": True}))
    assert r["ok"]
    sent = [a for _, a in cli.sent]
    assert [s.get("expandTries", 0) for s in sent] == [0, 1, 1, 1]
    assert [s.get("tabTries", 0) for s in sent] == [0, 0, 1, 2]
