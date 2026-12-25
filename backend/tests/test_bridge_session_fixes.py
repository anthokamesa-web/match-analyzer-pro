"""Session Bridge fixes: event-page lookup, post-navigation waits,
1 MiB companion frames.

(1) ``_add_leg`` reaches each leg's Betway event page via the
    run_betway_parlay lookup order (cached event link → league page →
    search) before clicking — for the real ``to_betway_selections`` /
    ``picks_to_parlay_selections`` output, which carries no url.
(2) ``bridge.navigate`` in background.js replies only after
    tabs.onUpdated reports ``complete`` (20 s timeout); ``_add_leg``
    retries ``click_first`` every 0.5 s for up to 15 s.
(3) bridge_mode accepts native-host frames up to MAX_FRAME_BYTES;
    screenshots are captured as JPEG quality 60.
Mock transport only — no real Betway, no bets.
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import shutil
import subprocess
import sys
from datetime import datetime, timezone

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
EXT = ROOT / "companion" / "extension"
for p in (ROOT / "backend", ROOT / "companion"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import betway_bridge  # noqa: E402
import bridge_mode  # noqa: E402
from betway_automation import SEARCH_INPUT_SELECTORS, build_event_side_payload  # noqa: E402
from betway_bridge import BridgeClient, _add_leg, run_bridge_parlay  # noqa: E402

TARGET = "https://www.betway.ca/en/sports"
node_only = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")


NEW_ACTIONS = ("click_market_outcome", "focus_stake", "tap_key", "type_stake")


# ─── fake companion transport ───────────────────────────────────
class Fake:
    def __init__(self, *, finds=("/sports/event/9",), click_misses=0, nav=None):
        self.frames = []
        self.finds = list(finds)
        self.click_misses = click_misses
        self.nav = nav or {"ok": True}

    async def rpc(self, user_id, frame, timeout=30.0):
        self.frames.append(frame)
        t = frame["type"]
        res = {"type": f"{t}.result", "request_id": frame.get("request_id")}
        if t == "bridge.navigate":
            return {**res, **self.nav}
        if t == "bridge.screenshot":
            return {**res, "data_url": "data:image/jpeg;base64,X"}
        if t != "bridge.exec":
            return {**res, "ok": True}
        a = frame["action"]
        if a in NEW_ACTIONS:   # models an extension without the new actions
            return {"type": "bridge.error", "code": "unknown_action", "detail": a}
        if a == "find_event_href":
            return {**res, "result": self.finds.pop(0) if self.finds else None}
        if a == "click_first":
            if self.click_misses:
                self.click_misses -= 1
                return {**res, "result": {"ok": False}}
            return {**res, "result": {"ok": True}}
        if a == "fill_first":
            return {**res, "result": {"ok": True, "selector": frame["args"]["selectors"][0]}}
        return {**res, "result": "1"}   # text_first → slip count 1

    def steps(self):
        out = []
        for f in self.frames:
            out.append(("nav", f["url"]) if f["type"] == "bridge.navigate"
                       else (f.get("action") or f["type"], None))
        return out


@pytest.fixture
def bridge(monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(betway_bridge, "_sleep", fake_sleep)
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: None)
    monkeypatch.setattr(betway_bridge, "_league_url_path", lambda *a: None)

    def use(fake):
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

    use.sleeps = sleeps
    return use


def _leg(**kw):
    sel = {"home_team": "Arsenal", "away_team": "Chelsea", "league": "Premier League",
           "country": "England", "market_label": "1X2", "pick": "Home", "odds": 2.0,
           "selector": {"css": "button, [role='button']", "text": "Home"}}
    sel.update(kw)
    return sel


def _add(sel, target=TARGET):
    return asyncio.run(_add_leg(BridgeClient("u"), sel, target))


def _first_click(steps):
    return next(i for i, s in enumerate(steps)
                if s[0] in ("click_first", "click_market_outcome"))


# ─── (1) event-page lookup ──────────────────────────────────────
def test_cached_event_link_navigates_before_click(bridge, monkeypatch):
    fake = bridge(Fake(finds=()))
    seen = []
    monkeypatch.setattr(betway_bridge, "_cached_event_href",
                        lambda a, b, lg, *rest: seen.append((a, b, lg)) or "/sports/event/123")
    assert _add(_leg()) == {"ok": True, "slip_count": 1}
    assert seen == [("Arsenal", "Chelsea", "Premier League")]
    steps = fake.steps()
    assert steps[0] == ("nav", "https://www.betway.ca/sports/event/123")
    # the tab is checked for the match page before the first click
    assert steps[1] == ("page_info", None)
    assert _first_click(steps) == 2
    assert ("find_event_href", None) not in steps   # cache hit skips the finder


def test_league_page_then_event_link(bridge, monkeypatch):
    fake = bridge(Fake(finds=(None, None, "/sports/event/77")))
    paths = []
    monkeypatch.setattr(betway_bridge, "_league_url_path",
                        lambda lg, c: paths.append((lg, c)) or "/soccer/england/premier-league")
    assert _add(_leg())["ok"] is True
    assert paths == [("Premier League", "England")]
    steps = fake.steps()
    navs = [u for k, u in steps if k == "nav"]
    assert navs == [TARGET + "/soccer/england/premier-league",
                    "https://www.betway.ca/sports/event/77"]
    # Finder polled until the card appeared, at the 0.5 s cadence.
    assert [k for k, _ in steps].count("find_event_href") == 3
    assert bridge.sleeps[:2] == [0.5, 0.5]
    assert _first_click(steps) > steps.index(("nav", navs[-1]))
    finder_args = next(f for f in fake.frames if f.get("action") == "find_event_href")["args"]
    assert finder_args["sides"] == [build_event_side_payload("Arsenal"),
                                    build_event_side_payload("Chelsea")]


def test_search_fallback_when_no_league_page(bridge):
    fake = bridge(Fake(finds=("/sports/event/5",)))
    assert _add(_leg(league=None))["ok"] is True
    fill = next(f for f in fake.frames if f.get("action") == "fill_first")
    assert fill["args"] == {"selectors": SEARCH_INPUT_SELECTORS, "value": "Arsenal"}
    steps = fake.steps()
    assert steps.index(("nav", "https://www.betway.ca/sports/event/5")) < _first_click(steps)


def test_js_clicked_card_needs_no_extra_navigation(bridge):
    fake = bridge(Fake(finds=("__JS_CLICKED__",)))
    assert _add(_leg())["ok"] is True
    assert [k for k, _ in fake.steps() if k == "nav"] == []
    assert fake.steps()[-2][0] == "click_first"


def test_event_not_found_skips_leg_without_clicking(bridge):
    fake = bridge(Fake(finds=()))
    assert _add(_leg()) == {"ok": False, "reason": "event_not_found"}
    assert "click_first" not in [k for k, _ in fake.steps()]


def test_caller_supplied_url_still_wins(bridge, monkeypatch):
    fake = bridge(Fake(finds=()))
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/never")
    assert _add(_leg(url="https://www.betway.ca/sports/event/1"))["ok"] is True
    assert fake.steps()[0] == ("nav", "https://www.betway.ca/sports/event/1")
    assert [k for k, _ in fake.steps() if k == "nav"] == ["nav"]


def test_slow_page_load_does_not_abort_the_leg(bridge, monkeypatch):
    # The tab is already on the URL when the 20 s load wait runs out;
    # the pick click retries until the content is there.
    fake = bridge(Fake(nav={"ok": False, "reason": "load_timeout"}))
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/sports/event/1")
    assert _add(_leg()) == {"ok": True, "slip_count": 1}
    assert ("click_first", None) in fake.steps()


def test_other_navigate_failures_are_still_reported(bridge, monkeypatch):
    bridge(Fake(nav={"ok": False, "reason": "bad_origin"}))
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/sports/event/1")
    assert _add(_leg()) == {"ok": False, "reason": "navigate_failed:bad_origin"}


def _engine_selection():
    import parlay_engine as pe
    leg = pe.ParlayLeg(match_id="m1", home_team="Arsenal", away_team="Chelsea",
                       league="Premier League", country="England",
                       kickoff_utc=datetime.now(tz=timezone.utc), market_label="1X2",
                       pick="Home", odds=2.0, quantum_confidence=0.7, is_live=False)
    return pe.to_betway_selections(pe.ParlayRequest(legs=[leg], stake=1.0))[0]


def _rollover_selection():
    import x5_rollover_engine as x5
    return x5.picks_to_parlay_selections([{
        "match_id": "m1", "home": "Arsenal", "away": "Chelsea",
        "league_name": "Premier League", "league_country": "England",
        "market_type": "BTTS", "prediction": "Yes", "odds": 1.9, "confidence": 0.7,
    }])[0]


@pytest.mark.parametrize("make", [_engine_selection, _rollover_selection])
def test_real_caller_selections_reach_the_event_page(bridge, monkeypatch, make):
    sel = make()
    assert not sel.get("url") and not sel.get("event_url")   # the original bug
    monkeypatch.setattr(betway_bridge, "_league_url_path",
                        lambda lg, c: "/soccer/england/premier-league"
                        if (lg, c) == ("Premier League", "England") else None)
    fake = bridge(Fake(finds=("/sports/event/42",)))
    out = asyncio.run(run_bridge_parlay(None, "u", {
        "betway_url": TARGET, "stake": "10", "action": "booking_code", "selections": [sel],
    }))
    navs = [u for k, u in fake.steps() if k == "nav"]
    assert navs[:3] == [TARGET, TARGET + "/soccer/england/premier-league",
                        "https://www.betway.ca/sports/event/42"]
    steps = fake.steps()
    assert _first_click(steps) > steps.index(("nav", navs[2]))
    assert out["skipped_selections"] == []


# ─── (2) click retry ────────────────────────────────────────────
def test_click_retried_every_half_second_until_tile_appears(bridge):
    fake = bridge(Fake(click_misses=4))
    assert _add(_leg(url="https://www.betway.ca/sports/event/1"))["ok"] is True
    assert [k for k, _ in fake.steps()].count("click_first") == 5
    assert bridge.sleeps == [0.5] * 4


def test_click_gives_up_after_15_seconds(bridge):
    fake = bridge(Fake(click_misses=10_000))
    assert _add(_leg(url="https://www.betway.ca/sports/event/1")) == \
        {"ok": False, "reason": "outcome_not_found"}
    assert [k for k, _ in fake.steps()].count("click_first") == 31   # t=0 … t=15 s
    assert sum(bridge.sleeps) == pytest.approx(15.0)


def test_side_payload_extracted_from_cdp_runner_unchanged():
    src = (ROOT / "backend" / "betway_automation.py").read_text()
    assert "_side_payload = build_event_side_payload" in src
    assert "page, SEARCH_INPUT_SELECTORS, timeout=1500" in src
    p = build_event_side_payload("MTK U19")
    assert p["full"] == "mtk u19" and " mtk " in p["tokens"]
    assert build_event_side_payload("") is None


# ─── (2) background.js navigate wait + (3) jpeg screenshot ──────
NAV_HARNESS = r"""
for (const k of ["log", "warn", "error"]) console[k] = () => {};
const posted = [], timers = [], updated = [], captures = [];
let onNative = null;
const listeners = (arr) => ({ addListener(f) { arr.push(f); },
                              removeListener(f) { const i = arr.indexOf(f); if (i >= 0) arr.splice(i, 1); } });
globalThis.setTimeout = (fn, ms) => { timers.push({ fn, ms, live: true }); return timers.length; };
globalThis.clearTimeout = (id) => { if (timers[id - 1]) timers[id - 1].live = false; };
globalThis.chrome = {
  runtime: { connectNative() { return { onMessage: { addListener(f) { onNative = f; } },
                                        onDisconnect: { addListener() {} },
                                        postMessage(m) { posted.push(m); } }; },
             getManifest() { return { version: "t" }; }, onMessage: { addListener() {} } },
  storage: { session: { async get() { return { attachedTabId: 7 }; }, async set() {} } },
  tabs: { onRemoved: { addListener() {} }, onUpdated: listeners(updated),
          async update() {}, async get(id) { return { id, windowId: 3 }; },
          async captureVisibleTab(w, o) { captures.push({ w, o }); return "data:image/jpeg;base64,Q"; } },
  scripting: {},
};
await import("./background.mjs");
await new Promise((r) => setImmediate(r));
posted.length = 0;   // boot-time hello frames
const tick = () => new Promise((r) => setImmediate(r));
const fire = (id, info) => [...updated].forEach((f) => f(id, info, {}));
const out = { baseListeners: updated.length };

// complete for the attached tab → ok, only after "complete"
let p = onNative({ type: "bridge.navigate", request_id: "n1", url: "https://www.betway.ca/sports/event/1" });
await tick();
out.waitingListeners = updated.length;
out.timerMs = timers.at(-1).ms;
out.beforeComplete = posted.length;
fire(8, { status: "complete" });            // other tab: ignored
fire(7, { status: "loading" });
await tick();
out.afterLoading = posted.length;
fire(7, { status: "complete" });
await p;
out.ok = posted.splice(0);
out.listenersAfterOk = updated.length;
out.timerCleared = !timers.at(-1).live;

// no complete → 20 s timeout reply
p = onNative({ type: "bridge.navigate", request_id: "n2", url: "https://www.betway.ca/sports/event/2" });
await tick();
timers.at(-1).fn();
await p;
out.timeout = posted.splice(0);
out.listenersAfterTimeout = updated.length;

await onNative({ type: "bridge.screenshot", request_id: "s1" });
out.shot = posted.splice(0);
out.captures = captures;
process.stdout.write(JSON.stringify(out));
"""


@node_only
def test_navigate_waits_for_complete_and_screenshot_is_jpeg(tmp_path):
    (tmp_path / "dom_actions.mjs").write_text((EXT / "dom_actions.js").read_text())
    (tmp_path / "background.mjs").write_text(
        (EXT / "background.js").read_text().replace('"./dom_actions.js"', '"./dom_actions.mjs"'))
    (tmp_path / "h.mjs").write_text(NAV_HARNESS)
    res = subprocess.run(["node", "h.mjs"], cwd=tmp_path, capture_output=True, text=True,
                         timeout=30, check=False)
    assert res.returncode == 0, res.stderr
    o = json.loads(res.stdout)
    assert o["waitingListeners"] == o["baseListeners"] + 1
    assert o["timerMs"] == 20000
    assert o["beforeComplete"] == 0 and o["afterLoading"] == 0
    assert o["ok"] == [{"type": "bridge.navigate.result", "ok": True, "request_id": "n1"}]
    assert o["listenersAfterOk"] == o["baseListeners"] and o["timerCleared"]
    assert o["timeout"] == [{"type": "bridge.navigate.result", "ok": False,
                             "reason": "load_timeout", "request_id": "n2"}]
    assert o["listenersAfterTimeout"] == o["baseListeners"]
    assert o["captures"] == [{"w": 3, "o": {"format": "jpeg", "quality": 60}}]
    assert o["shot"][0]["data_url"].startswith("data:image/jpeg")


FIND_HARNESS = r"""
import { findEventHref } from "./dom_actions.mjs";
const SIDES = __SIDES__;
const node = (text, parent = null) => ({ innerText: text, parentElement: parent });
const link = (href, parent) => ({ parentElement: parent, getAttribute: () => href });
const run = (fn, anchors, cards) => {
  globalThis.document = { querySelectorAll: (css) => css.includes("/event/") ? anchors : cards };
  return fn({ sides: SIDES });
};
const serialised = (0, eval)("(" + findEventHref.toString() + ")");
const out = {};
for (const [mode, fn] of [["direct", findEventHref], ["serialised", serialised]]) {
  const good = node("Arsenal v Chelsea  2.10 3.40 3.20");
  const anchors = [link("/sports/event/222", node("Arsenal v Spurs 1.9 3.0 4.1")),
                   link("/sports/event/111", node("", good))];
  const more = { clicked: 0, click() { this.clicked++; } };
  const card = { innerText: "Arsenal Chelsea More Bets 2.1", querySelector: () => more, click() {} };
  out[mode] = {
    anchor: run(fn, anchors, []),
    oneSideOnly: run(fn, [anchors[0]], []),
    card: run(fn, [], [card]),
    moreClicked: more.clicked,
    none: run(fn, [], []),
    noSides: fn({ sides: [] }),
  };
}
process.stdout.write(JSON.stringify(out));
"""


@node_only
def test_find_event_href_matches_both_teams(tmp_path):
    sides = [build_event_side_payload("Arsenal"), build_event_side_payload("Chelsea")]
    (tmp_path / "dom_actions.mjs").write_text((EXT / "dom_actions.js").read_text())
    (tmp_path / "h.mjs").write_text(FIND_HARNESS.replace("__SIDES__", json.dumps(sides)))
    res = subprocess.run(["node", "h.mjs"], cwd=tmp_path, capture_output=True, text=True,
                         timeout=30, check=False)
    assert res.returncode == 0, res.stderr
    for mode, r in json.loads(res.stdout).items():
        assert r["anchor"] == "/sports/event/111", mode
        assert r["oneSideOnly"] is None, mode
        assert r["card"] == "__JS_CLICKED__" and r["moreClicked"] == 1, mode
        assert r["none"] is None and r["noSides"] is None, mode


# ─── (3) 1 MiB frames through the companion ─────────────────────
class FakeWS:
    def __init__(self):
        self.sent, self.inbox = [], asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.inbox.get()

    async def close(self):
        pass


def test_start_server_uses_max_frame_limit():
    src = (ROOT / "companion" / "bridge_mode.py").read_text()
    assert "limit=MAX_FRAME_BYTES" in src
    assert bridge_mode.MAX_FRAME_BYTES == 1 << 20


def test_large_screenshot_frame_forwarded_and_companion_survives(tmp_path, monkeypatch):
    ws = FakeWS()

    async def fake_connect(*_a):
        return ws

    monkeypatch.setattr(bridge_mode, "_ws_connect", fake_connect)
    monkeypatch.setattr(bridge_mode, "_read_saved_token", lambda: None)
    monkeypatch.setattr(bridge_mode, "ENDPOINT_FILE", tmp_path / ".bridge-endpoint")

    async def scenario():
        task = asyncio.create_task(bridge_mode.run_bridge("http://x", None, "t"))
        for _ in range(100):
            if (tmp_path / ".bridge-endpoint").exists():
                break
            await asyncio.sleep(0.02)
        ep = json.loads((tmp_path / ".bridge-endpoint").read_text())

        async def host():
            r, w = await asyncio.open_connection(ep["host"], ep["port"])
            w.write((json.dumps({"type": "bridge.hello", "token": ep["token"]}) + "\n").encode())
            await w.drain()
            return r, w

        _, w = await host()
        big = {"type": "bridge.screenshot.result", "request_id": "s1",
               "data_url": "data:image/jpeg;base64," + "A" * 900_000}   # > 64 KiB default
        w.write((json.dumps(big) + "\n").encode())
        w.write((json.dumps({"type": "bridge.status.result", "request_id": "s2"}) + "\n").encode())
        await w.drain()
        for _ in range(200):
            if len(ws.sent) >= 2:
                break
            await asyncio.sleep(0.02)
        got = [(m["type"], len(m.get("data_url", ""))) for m in ws.sent]

        # A frame over 1 MiB drops that host connection but not the companion.
        w.write(b"B" * ((1 << 20) + 10) + b"\n")
        await w.drain()
        await asyncio.sleep(0.3)
        alive = not task.done()
        _, w2 = await host()
        w2.write((json.dumps({"type": "bridge.status.result", "request_id": "s3"}) + "\n").encode())
        await w2.drain()
        for _ in range(100):
            if any(m.get("request_id") == "s3" for m in ws.sent):
                break
            await asyncio.sleep(0.02)
        task.cancel()
        return got, alive

    got, alive = asyncio.run(scenario())
    assert got[0] == ("bridge.screenshot.result", len("data:image/jpeg;base64,") + 900_000)
    assert got[1] == ("bridge.status.result", 0)
    assert alive
    assert any(m.get("request_id") == "s3" for m in ws.sent)


class _NoSearchFake(Fake):
    """Betway page without a header search box; hub page grows once."""
    def __init__(self, **kw):
        super().__init__(**kw)
        self.heights = [1000, 2000]

    async def rpc(self, user_id, frame, timeout=30.0):
        a = frame.get("action")
        if frame["type"] == "bridge.exec" and a == "fill_first":
            self.frames.append(frame)
            return {"type": "bridge.exec.result", "request_id": frame.get("request_id"),
                    "result": {"ok": False}}
        if frame["type"] == "bridge.exec" and a == "scroll_page":
            self.frames.append(frame)
            h = self.heights.pop(0) if self.heights else 2000
            return {"type": "bridge.exec.result", "request_id": frame.get("request_id"),
                    "result": h}
        return await super().rpc(user_id, frame, timeout)


def test_hub_fallback_when_no_league_page_and_no_search_box(bridge):
    # Ticket 347646: Tunisia Ligue 1 has no league page and the search box
    # is missing; the card is found on the calendar hub after one scroll.
    fake = bridge(_NoSearchFake(finds=(None, "/sports/event/77")))
    assert _add(_leg(league="Ligue 1", country="Tunisia"))["ok"] is True
    steps = fake.steps()
    assert ("nav", f"{TARGET}/sports/cat/soccer/calendar") in steps
    assert "scroll_page" in [k for k, _ in steps]
    assert steps.index(("nav", "https://www.betway.ca/sports/event/77")) < _first_click(steps)


def test_hub_scan_stops_when_page_stops_growing(bridge):
    fake = bridge(_NoSearchFake(finds=()))
    fake.heights = []
    assert _add(_leg(league="Ligue 1", country="Tunisia")) == {"ok": False, "reason": "event_not_found"}
    navs = [u for k, u in fake.steps() if k == "nav"]
    assert navs[-2:] == [f"{TARGET}/sports/cat/soccer/calendar",
                         f"{TARGET}/sports/cat/soccer"]
    assert [k for k, _ in fake.steps()].count("scroll_page") <= 2 * 5
    assert "click_first" not in [k for k, _ in fake.steps()]
