"""Half-time tab that appears after the section opens, same-game parlay
pick count, and event search by the other names of a team."""
import asyncio
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_bridge_over_under_line import JS, ROOT  # noqa: E402

import betway_bridge as bb  # noqa: E402

FAKE_DOM = JS.split("const btn =")[0]

SCRIPT = r"""
const out = {};
document.querySelector = (sel) => document.querySelectorAll(sel)[0] || null;
const mk = (expanded, outs) => {
  const hdr = node({ tag: "BUTTON", attrs: { "data-testid": "table-header", "aria-expanded": String(expanded) } })
    .add(node({ tag: "SPAN", text: "Both Teams To Score", attrs: { "data-testid": "table-header-title" } }));
  const sec = node({ tag: "SECTION", attrs: { "data-testid": "market-table-section" } }).add(hdr);
  if (outs) sec.add(node({ tag: "BUTTON", text: "No 1.30", attrs: { "data-testid": "outcome" } }));
  ROOT = node().add(sec);
  return { hdr, sec };
};
const call = (extra) => A.click_market_outcome({ labels: ["Both Teams To Score"], variants: ["No"], pos: 1,
                                                half: true, ...extra });
let m = mk(false, false);
out.closed = call({}); out.closedClicks = m.hdr.clicked;
out.waiting = call({ expandTries: 1 }); out.waitingClicks = m.hdr.clicked;
m.sec.add(node({ tag: "BUTTON", text: "1st Half", attrs: { "data-testid": "1st half" } }));
out.appeared = call({ expandTries: 1, tabWaits: 2 });
m = mk(true, true);
out.lateTab = call({});
out.never = call({ tabWaits: 8 });

ROOT = node().add(node({ attrs: { "data-testid": "quickbet" },
                         text: "2 Pick Same Game Parlay @ 3.10 View All" }));
out.sgp = A.slip_state({});
console.log(JSON.stringify(out));
"""


@pytest.fixture
def page(tmp_path):
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    f = tmp_path / "h.mjs"
    f.write_text((FAKE_DOM + SCRIPT).replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    r = subprocess.run(["node", str(f)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_closed_section_is_opened_before_looking_for_the_half_time_tab(page):
    assert page["closed"]["reason"] == "expanding" and page["closedClicks"] == 1
    assert page["waiting"]["reason"] == "tab_waiting" and page["waitingClicks"] == 1
    assert page["appeared"]["reason"] == "tab_switched"


def test_late_half_time_tab_is_waited_for_then_reported(page):
    assert page["lateTab"]["reason"] == "tab_waiting"
    assert page["never"]["reason"] == "ht_tab_not_found"


def test_same_game_parlay_counts_both_picks(page):
    assert page["sgp"]["count"] == 2


async def _no_sleep(*_a):
    return None


def test_bridge_counts_the_tab_waits(monkeypatch):
    monkeypatch.setattr(bb, "_sleep", _no_sleep)

    class Cli:
        async def exec(self, action, args):
            if args.get("tabWaits", 0) < 3:
                return {"ok": False, "reason": "tab_waiting", "pending": True}
            return {"ok": True}

    assert asyncio.run(bb._click_market_outcome(Cli(), {"half": True}))["ok"] is True


class SearchCli:
    """Betway's search only finds the event for one of the names."""

    def __init__(self, listed):
        self.listed, self.typed = listed, []

    async def fill_first(self, selectors, value):
        self.typed.append(value)
        return True

    async def navigate(self, url):
        return None

    async def exec(self, action, args):
        if action == "find_event_href" and self.typed and self.typed[-1].lower() == self.listed:
            return "/sports/event/7"
        return 0


@pytest.mark.parametrize("listed", ["la louviere", "sk beveren"])
def test_search_tries_other_names(monkeypatch, listed):
    monkeypatch.setattr(bb, "_sleep", _no_sleep)
    monkeypatch.setattr(bb, "_cached_event_href", lambda *a: None)
    monkeypatch.setattr(bb, "_league_url_path", lambda *a: None)

    async def arrived(*_a):
        return True
    monkeypatch.setattr(bb, "_arrived", arrived)
    cli = SearchCli(listed)
    sel = {"home_team": "RAAL La Louvi\u00e8re", "away_team": "SK Beveren"}
    via = asyncio.run(bb._open_event_page(cli, sel, "https://www.betway.ca"))
    assert via == "search" and cli.typed[0] == "RAAL La Louvi\u00e8re"
