"""Session Bridge only trusts a match it actually opened (ticket 347646).

25 Dec: three slips on USM Alger vs MC Alger failed with
``outcome_not_found:market_not_found`` while the tab sat on Betway's
home page; the lookup had reported the match as found.

(1) A calendar card with an empty href but a Betway event id gives a
    direct /sports/event/<id> link under the account's region root, and
    only when BOTH teams are on the card.
(2) After every lookup step the tab must show an /event/ page
    (``page_info``); otherwise the next way is tried.  An extension
    without ``page_info`` keeps the old behaviour.
(3) A word both team names share ("alger", also inside "Algeria") is
    never used to match a card.
Mock transport only - no real Betway, no bets.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
EXT = ROOT / "companion" / "extension"
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

import betway_availability as ba  # noqa: E402
import betway_bridge  # noqa: E402
from betway_bridge import BridgeClient  # noqa: E402

TARGET = "https://betway.com/g/en-ca/"
HOME = TARGET
EVENT = "/g/en-ca/sports/event/17647956"
USM = {"home_team": "USM Alger", "away_team": "MC Alger", "league": "Ligue 1",
       "country": "Algeria", "market_label": "Over/Under 2.5", "pick": "Over 2.5"}


class Tab:
    """Fake attached tab: navigate moves it; a JS-clicked card may not."""

    def __init__(self, finds=(), page_info=True):
        self.url = HOME
        self.finds = list(finds)
        self.page_info = page_info
        self.frames = []

    async def rpc(self, user_id, frame, timeout=30.0):
        self.frames.append(frame)
        t = frame["type"]
        res = {"type": f"{t}.result"}
        if t == "bridge.navigate":
            self.url = frame["url"]
            return {**res, "ok": True}
        if t != "bridge.exec":
            return {**res, "ok": True}
        a = frame["action"]
        if a == "page_info":
            if not self.page_info:
                return {"type": "bridge.error", "code": "unknown_action", "detail": a}
            return {**res, "result": {"href": self.url, "markets": 0}}
        if a == "find_event_href":
            return {**res, "result": self.finds.pop(0) if self.finds else None}
        if a == "fill_first":
            return {**res, "result": {"ok": True, "selector": "input"}}
        if a == "scroll_page":
            return {**res, "result": 1000}
        return {**res, "result": {"ok": False}}

    def navs(self):
        return [f["url"] for f in self.frames if f["type"] == "bridge.navigate"]


@pytest.fixture
def use(monkeypatch):
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", no_sleep)
    monkeypatch.setattr(betway_bridge, "_league_url_path", lambda *a: None)

    def attach(fake):
        async def impl(user_id, frame, timeout=30.0):
            return await fake.rpc(user_id, frame, timeout)
        mod = sys.modules.get("routes.companion_routes")
        if mod is not None and hasattr(mod, "_bridge_rpc"):
            monkeypatch.setattr(mod, "_bridge_rpc", impl)
        else:
            class _Shim:
                companion_mode = None
                _bridge_rpc = staticmethod(impl)
            monkeypatch.setitem(sys.modules, "routes.companion_routes", _Shim)
        return fake
    return attach


def _open(sel=USM):
    return asyncio.run(betway_bridge._open_event_page(BridgeClient("u"), sel, TARGET))


def _cache(monkeypatch, cards):
    monkeypatch.setitem(ba._CACHE, "updated_at", time.time())
    monkeypatch.setattr(ba, "_resolve_cards", lambda league, country: cards)
    monkeypatch.setattr(ba, "get_match_href", lambda *a, **k: "")


CARD = {"home": "USM Alger", "away": "MC Alger", "href": "", "betway_event_id": 17647956,
        "norm": "usm alger mc alger", "source": "calendar_v2"}


# ─── (1) direct link from the cached event id ───────────────────
@pytest.mark.parametrize("target,expected", [
    ("https://betway.com/g/en-ca/", "/g/en-ca/sports/event/5"),
    ("https://betway.com/g/en-ca", "/g/en-ca/sports/event/5"),
    ("https://www.betway.ca/en/sports", "/en/sports/event/5"),
])
def test_event_path_from_id_keeps_region_root(target, expected):
    assert betway_bridge._event_path_from_id(target, 5) == expected
    assert betway_bridge._event_path_from_id(target, None) is None


def test_card_with_empty_href_gives_event_link_from_id(monkeypatch):
    _cache(monkeypatch, [CARD])
    assert betway_bridge._cached_event_href("USM Alger", "MC Alger", "Ligue 1",
                                            "Algeria", TARGET) == EVENT


def test_card_with_only_one_of_the_teams_is_never_used(monkeypatch):
    one_team = {**CARD, "norm": "paradou ac mc alger", "betway_event_id": 999}
    _cache(monkeypatch, [one_team])
    assert betway_bridge._cached_event_href("USM Alger", "MC Alger", "Ligue 1",
                                            "Algeria", TARGET) is None


def test_stale_cache_gives_no_link(monkeypatch):
    _cache(monkeypatch, [CARD])
    monkeypatch.setitem(ba._CACHE, "updated_at", time.time() - ba.STALENESS_UNKNOWN_S - 60)
    assert betway_bridge._cached_event_href("USM Alger", "MC Alger", "Ligue 1",
                                            "Algeria", TARGET) is None


def test_cached_event_id_opens_the_match_directly(use, monkeypatch):
    _cache(monkeypatch, [CARD])
    tab = use(Tab())
    assert _open() == "cached_event_link"
    assert tab.navs() == ["https://betway.com" + EVENT]


# ─── (2) the tab must really be on the match page ───────────────
def test_search_click_that_stays_on_home_falls_through_to_soccer_list(use, monkeypatch):
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: None)
    # search "finds" the card by clicking it, but the tab stays on home;
    # the soccer list then gives the real link.
    tab = use(Tab(finds=["__JS_CLICKED__", EVENT]))
    via = _open()
    assert via == "hub:/sports/cat/soccer/calendar"
    assert tab.navs()[-1] == "https://betway.com" + EVENT
    assert "/event/" in tab.url


def test_cached_link_that_lands_on_home_is_not_trusted(use, monkeypatch):
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/g/en-ca/")
    tab = use(Tab(finds=[EVENT]))
    via = _open()
    assert via == "search"
    assert "/event/" in tab.url


def test_match_never_opened_reports_event_not_found(use, monkeypatch):
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: None)
    use(Tab(finds=["__JS_CLICKED__"]))
    out = asyncio.run(betway_bridge._add_leg(BridgeClient("u"), dict(USM), TARGET))
    assert out == {"ok": False, "reason": "event_not_found"}


def test_old_extension_without_page_info_keeps_old_behaviour(use, monkeypatch):
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: None)
    use(Tab(finds=["__JS_CLICKED__"], page_info=False))
    assert _open() == "search"


# ─── (3) shared team words are not used ─────────────────────────
def test_shared_word_is_dropped_from_both_teams():
    a, b = betway_bridge._distinct_sides("USM Alger", "MC Alger")
    assert a["tokens"] == [] and b["tokens"] == []
    txt = " algeria ligue 1 cr belouizdad js kabylie "
    assert not betway_bridge._side_in_text(a, txt)
    assert betway_bridge._side_in_text(a, " usm alger mc alger ")
    assert betway_bridge._side_in_text(b, " usm alger mc alger ")


def test_distinct_teams_keep_their_words():
    a, b = betway_bridge._distinct_sides("Arsenal", "Chelsea")
    assert "arsenal" in a["tokens"] and "chelsea" in b["tokens"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_page_info_reports_tab_url_and_market_count(tmp_path):
    (tmp_path / "dom_actions.mjs").write_text((EXT / "dom_actions.js").read_text())
    (tmp_path / "h.mjs").write_text("""
globalThis.location = { href: "https://betway.com/g/en-ca/sports/event/17647956" };
globalThis.document = { querySelectorAll: (s) => s.includes("market-table-section") ? [1, 2, 3] : [] };
const m = await import("./dom_actions.mjs");
const f = new Function("return (" + m.DOM_ACTIONS.page_info.toString() + ")")();
console.log(JSON.stringify({ direct: m.pageInfo(), serialised: f() }));
""")
    res = subprocess.run(["node", "h.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    out = json.loads(res.stdout)
    want = {"href": "https://betway.com/g/en-ca/sports/event/17647956", "markets": 3}
    assert out == {"direct": want, "serialised": want}
