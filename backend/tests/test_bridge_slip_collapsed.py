"""Collapsed Betway slip: the leg check opens it first, and an old pick that
only shows after the first add is cleared and the pick added again."""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import test_bridge_over_under_line as _ou  # noqa: E402

STAKE, SlipBetway, _sel = _ou.STAKE, _ou.SlipBetway, _ou._sel
run = _ou.run          # shared fixture

LEG = "Arsenal v Chelsea Total Goals Over 2.5 1.85"


class Collapsed(SlipBetway):
    def __init__(self, opens=True, **kw):
        super().__init__(legs=["1 Pick Parlay Over View All"], **kw)
        self.opens = opens

    def do(self, a, args):
        if a == "slip_legs" and args.get("expand"):
            if self.opens:
                self.legs = [LEG]
            return {"v": 1, "legs": [], "expanded": "view_all"}
        return super().do(a, args)


class Hidden(SlipBetway):
    """An old pick the closed slip hides until something is added."""

    def __init__(self, stuck_after=False):
        super().__init__(legs=[LEG])
        self.old = True
        self.open = False
        self.stuck_after = stuck_after

    def do(self, a, args):
        if a == "click_market_outcome":
            out = super().do(a, args)
            if self.old:
                self.slip.insert(0, "old pick")
                self.old, self.open = False, True
                if self.stuck_after:
                    self.stuck = len(self.slip)
            return out
        if a == "slip_state" and not self.open:
            return {"v": 1, "count": None, "deletes": 0}
        return super().do(a, args)


def test_collapsed_slip_is_opened_before_the_leg_check(run):
    out = run(Collapsed(), [_sel()])
    assert out["stage"] != "slip_leg_mismatch"


def test_slip_that_stays_collapsed_is_never_staked(run):
    bw = Collapsed(opens=False)
    out = run(bw, [_sel()])
    assert out["stage"] == "slip_leg_mismatch" and not (STAKE & set(bw.actions))


def test_hidden_old_pick_is_cleared_and_pick_added_again(run):
    bw = Hidden()
    out = run(bw, [_sel()])
    assert bw.actions.count("click_market_outcome") == 2
    assert out["slip_count"] == 1 and "old pick" not in bw.slip


def test_old_pick_that_cannot_be_removed_stops_the_slip(run):
    bw = Hidden(stuck_after=True)
    out = run(bw, [_sel()])
    assert out["success"] is False and not (STAKE & set(bw.actions)) and bw.place_clicks == 0


# The live slip renders "View All" as plain text, with no button around it.
PLAIN_VIEW_ALL = r"""
import { slipLegs, clearSlipStep } from "./dom_actions.mjs";
const el = (text, kids = 0) => ({ innerText: text, textContent: text, childElementCount: kids,
  clicked: 0, click() { this.clicked++; },
  getBoundingClientRect: () => ({ width: 10, height: 10 }) });
globalThis.getComputedStyle = () => ({ display: "block", visibility: "visible" });
const out = {};
for (const [name, fn] of [["legs", slipLegs], ["clear", clearSlipStep]]) {
  const span = el("View All");
  const qb = el("2 Pick Parlay Over, Over View All", 2);
  qb.querySelectorAll = (css) => (css === "*" ? [el("Over, Over"), span] : []);
  globalThis.document = {
    querySelector: (css) => (css === "[data-testid='quickbet']" ? qb : null),
    querySelectorAll: () => [],
  };
  const fresh = (0, eval)("(" + fn.toString() + ")");
  out[name] = { result: fresh({ expand: true }), clicked: span.clicked };
}
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_plain_text_view_all_is_clicked(tmp_path):
    ext = pathlib.Path(__file__).resolve().parents[2] / "companion" / "extension"
    (tmp_path / "dom_actions.mjs").write_text((ext / "dom_actions.js").read_text())
    (tmp_path / "h.mjs").write_text(PLAIN_VIEW_ALL)
    res = subprocess.run(["node", "h.mjs"], cwd=tmp_path, capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    for got in json.loads(res.stdout).values():
        assert got["result"]["expanded"] == "view_all" and got["clicked"] == 1
