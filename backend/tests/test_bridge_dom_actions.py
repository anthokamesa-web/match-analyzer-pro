"""bridge.exec runs named, packaged DOM actions — never source text.

* companion/extension/dom_actions.js — the three actions, run in Node
  against a fake DOM, both directly and after Chrome-style
  serialisation (func.toString()) to prove they are self-contained.
* companion/extension/background.js — loaded in Node with a stubbed
  ``chrome`` API: known actions go to executeScript as ``func``,
  unknown names (or legacy ``func`` source) get ``unknown_action``,
  executeScript errors come back with their detail.
* backend/betway_bridge.py — sends action names, and the extension's
  error detail reaches BridgeError, the run message and the log.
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
EXT = ROOT / "companion" / "extension"
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from betway_bridge import BridgeClient, BridgeError, run_bridge_parlay  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")

FAKE_DOM = r"""
function el(o = {}) {
  const e = { textContent: o.text || "", w: o.w ?? 10, h: o.h ?? 10,
              disabled: !!o.disabled, clicked: 0, focused: false, events: [],
              getBoundingClientRect() { return { width: this.w, height: this.h }; },
              click() { this.clicked++; }, focus() { this.focused = true; },
              dispatchEvent(ev) { this.events.push(ev.type); } };
  if ("value" in o) e.value = o.value;
  return e;
}
export function makeDom() {
  const nodes = {
    "button.tile": [el({ text: "Home 2.0", w: 0 }), el({ text: "Home 2.0" }), el({ text: "Away 3.1" })],
    "[data-testid='place-bets-button']": [el({ text: "Place Bet" })],
    "input.stake": [el({ value: "" })],
    "div.count": [el({ text: "  3 " })],
    "div.empty": [el({ text: "   " })],
  };
  return { nodes, document: {
    querySelectorAll(css) { if (css === "bad[") throw new SyntaxError("bad"); return nodes[css] || []; },
    querySelector(css) { if (css === "bad[") throw new SyntaxError("bad"); return (nodes[css] || [])[0] || null; },
  } };
}
"""

ACTIONS_HARNESS = r"""
import { DOM_ACTIONS, clickFirst, fillFirst, textFirst } from "./dom_actions.mjs";
import { makeDom } from "./fake_dom.mjs";
const reserialise = (fn) => (0, eval)("(" + fn.toString() + ")");
const out = { keys: Object.keys(DOM_ACTIONS), frozen: Object.isFrozen(DOM_ACTIONS), runs: {} };
for (const mode of ["direct", "serialised"]) {
  const pick = (fn) => mode === "direct" ? fn : reserialise(fn);
  const { nodes, document } = makeDom();
  globalThis.document = document;
  const r = {};
  r.click = pick(clickFirst)({ locators: ["bad[", "missing", { css: "button.tile", text: "home" }] });
  r.clickHidden = nodes["button.tile"][0].clicked;
  r.clickVisible = nodes["button.tile"][1].clicked;
  r.clickPlain = pick(clickFirst)({ locators: ["[data-testid='place-bets-button']"] });
  r.clickNone = pick(clickFirst)({ locators: [{ css: "button.tile", text: "draw" }] });
  r.fill = pick(fillFirst)({ selectors: ["bad[", "missing", "input.stake"], value: "25" });
  r.fillValue = nodes["input.stake"][0].value;
  r.fillEvents = nodes["input.stake"][0].events;
  r.fillFocused = nodes["input.stake"][0].focused;
  r.fillNone = pick(fillFirst)({ selectors: ["missing"], value: "1" });
  r.text = pick(textFirst)({ selectors: ["bad[", "div.empty", "div.count"] });
  r.textInput = pick(textFirst)({ selectors: ["input.stake"] });
  r.textNone = pick(textFirst)({ selectors: ["missing"] });
  out.runs[mode] = r;
}
process.stdout.write(JSON.stringify(out));
"""

BACKGROUND_HARNESS = r"""
import { DOM_ACTIONS } from "./dom_actions.mjs";
import { makeDom } from "./fake_dom.mjs";
for (const k of ["log", "warn", "error"]) console[k] = () => {};
const posted = [], calls = [];
let onNative = null, failWith = null;
const noop = { addListener() {} };
globalThis.chrome = {
  runtime: {
    connectNative() { return { onMessage: { addListener(f) { onNative = f; } },
                               onDisconnect: noop, postMessage(m) { posted.push(m); } }; },
    getManifest() { return { version: "test" }; }, onMessage: noop, lastError: undefined,
  },
  storage: { session: { async get() { return { attachedTabId: 7 }; }, async set() {} } },
  tabs: { async get(id) { return { id, windowId: 1 }; }, onRemoved: noop, onUpdated: noop },
  scripting: {
    async executeScript(opts) {
      calls.push({ isFunction: typeof opts.func === "function",
                   known: Object.values(DOM_ACTIONS).includes(opts.func),
                   world: opts.world, tabId: opts.target.tabId, args: opts.args });
      if (failWith) throw new Error(failWith);
      globalThis.document = makeDom().document;
      const f = (0, eval)("(" + opts.func.toString() + ")");   // Chrome serialises func
      return [{ result: f(...opts.args) }];
    },
  },
};
await import("./background.mjs");
await new Promise((r) => setTimeout(r, 20));
const send = async (m) => { posted.length = 0; await onNative(m); return posted.slice(); };
const out = {};
out.text = await send({ type: "bridge.exec", request_id: "r1", action: "text_first", args: { selectors: ["div.count"] } });
out.click = await send({ type: "bridge.exec", request_id: "r2", action: "click_first", args: { locators: [{ css: "button.tile", text: "away" }] } });
out.unknown = await send({ type: "bridge.exec", request_id: "r3", action: "eval", args: {} });
out.proto = await send({ type: "bridge.exec", request_id: "r4", action: "toString", args: {} });
out.legacy = await send({ type: "bridge.exec", request_id: "r5", func: "function main(){return 1}", args: {} });
failWith = "Cannot access contents of the page";
out.failed = await send({ type: "bridge.exec", request_id: "r6", action: "fill_first", args: { selectors: ["input.stake"], value: "5" } });
out.calls = calls;
process.stdout.write(JSON.stringify(out));
"""


def _node(tmp_path: pathlib.Path, harness: str) -> dict:
    (tmp_path / "dom_actions.mjs").write_text((EXT / "dom_actions.js").read_text())
    bg = (EXT / "background.js").read_text().replace('"./dom_actions.js"', '"./dom_actions.mjs"')
    (tmp_path / "background.mjs").write_text(bg)
    (tmp_path / "fake_dom.mjs").write_text(FAKE_DOM)
    (tmp_path / "harness.mjs").write_text(harness)
    res = subprocess.run(["node", "harness.mjs"], cwd=tmp_path, capture_output=True,
                         text=True, timeout=30, check=False)
    assert res.returncode == 0, res.stderr
    return json.loads(res.stdout)


# ─── extension source ───────────────────────────────────────────
def test_background_has_no_dynamic_code_evaluation():
    src = (EXT / "background.js").read_text()
    assert "new Function" not in src
    assert "eval(" not in src
    assert 'import { DOM_ACTIONS } from "./dom_actions.js"' in src
    assert "func:   DOM_ACTIONS[action]" in src
    assert "unknown_action" in src
    manifest = json.loads((EXT / "manifest.json").read_text())
    assert manifest["background"]["type"] == "module"   # static import allowed


def test_dom_actions_run_directly_and_after_serialisation(tmp_path):
    out = _node(tmp_path, ACTIONS_HARNESS)
    assert out["keys"] == ["ext_info", "click_first", "fill_first", "text_first", "find_event_href",
                           "scroll_page", "click_market_outcome", "focus_stake",
                           "tap_key", "type_stake", "page_info",
                           "slip_state", "slip_legs", "clear_slip_step", "placement_status",
                           "read_balance"]
    assert out["frozen"] is True
    for mode, r in out["runs"].items():
        assert r["click"] == {"ok": True, "css": "button.tile", "text": "home"}, mode
        assert (r["clickHidden"], r["clickVisible"]) == (0, 1), mode
        assert r["clickPlain"]["ok"] is True, mode
        assert r["clickNone"] == {"ok": False}, mode
        assert r["fill"] == {"ok": True, "selector": "input.stake"}, mode
        assert r["fillValue"] == "25" and r["fillFocused"] is True, mode
        assert r["fillEvents"] == ["input", "change"], mode
        assert r["fillNone"] == {"ok": False}, mode
        assert r["text"] == "3", mode
        assert r["textInput"] == "25", mode      # reads input .value just filled
        assert r["textNone"] is None, mode


def test_background_dispatches_named_actions_only(tmp_path):
    out = _node(tmp_path, BACKGROUND_HARNESS)
    assert out["text"] == [{"type": "bridge.exec.result", "action": "text_first",
                            "result": "3", "request_id": "r1"}]
    assert out["click"][0]["result"] == {"ok": True, "css": "button.tile", "text": "away"}
    for key, rid, name in (("unknown", "r3", "eval"), ("proto", "r4", "toString"),
                           ("legacy", "r5", "")):
        assert out[key] == [{"type": "bridge.error", "code": "unknown_action",
                             "detail": name, "request_id": rid}], key
    assert out["failed"] == [{"type": "bridge.error", "code": "exception",
                              "detail": "Error: Cannot access contents of the page",
                              "request_id": "r6"}]
    # Only the 3 known actions reached executeScript, as real functions.
    assert len(out["calls"]) == 3
    for c in out["calls"]:
        assert c["isFunction"] and c["known"] and c["world"] == "ISOLATED" and c["tabId"] == 7


# ─── backend client ─────────────────────────────────────────────
def _patch_rpc(monkeypatch, impl):
    if "routes.companion_routes" in sys.modules \
       and hasattr(sys.modules["routes.companion_routes"], "_bridge_rpc"):
        monkeypatch.setattr(sys.modules["routes.companion_routes"], "_bridge_rpc", impl)
    else:
        class _Shim:
            companion_mode = None
            _bridge_rpc = staticmethod(impl)
        monkeypatch.setitem(sys.modules, "routes.companion_routes", _Shim)


def test_client_sends_action_names_matching_extension(tmp_path, monkeypatch):
    sent = []

    async def rpc(user_id, frame, timeout=30.0):
        sent.append(frame)
        return {"type": "bridge.exec.result", "result": {"ok": True}}

    _patch_rpc(monkeypatch, rpc)
    cli = BridgeClient("u")

    async def go():
        await cli.click_first([{"css": "button", "text": "Home"}])
        await cli.fill_first(["input.stake"], "10")
        await cli.text_first(["div.count"])
        await cli.exec("find_event_href", {"sides": [{"full": "a", "tokens": []}]})
        await cli.exec("scroll_page", {})
        await cli.exec("click_market_outcome", {"labels": ["Draw No Bet"], "variants": [], "pos": 1})
        await cli.exec("focus_stake", {"selectors": [], "multi": False})
        await cli.exec("tap_key", {"key": "1"})
        await cli.exec("type_stake", {"value": "1"})
        await cli.exec("page_info", {})
        await cli.exec("slip_state", {})
        await cli.exec("slip_legs", {})
        await cli.exec("clear_slip_step", {"expand": True})
        await cli.exec("placement_status", {})
        await cli.exec("ext_info", {})
        await cli.exec("read_balance", {})

    asyncio.run(go())
    assert [f["action"] for f in sent] == ["click_first", "fill_first", "text_first",
                                           "find_event_href", "scroll_page",
                                           "click_market_outcome", "focus_stake",
                                           "tap_key", "type_stake", "page_info",
                           "slip_state", "slip_legs", "clear_slip_step", "placement_status",
                           "ext_info", "read_balance"]
    assert all("func" not in f and f["type"] == "bridge.exec" for f in sent)
    assert sent[0]["args"] == {"locators": [{"css": "button", "text": "Home"}]}
    assert sent[1]["args"] == {"selectors": ["input.stake"], "value": "10"}
    keys = _node(tmp_path, ACTIONS_HARNESS)["keys"]
    assert {f["action"] for f in sent} == set(keys)


def test_extension_error_detail_reaches_bridge_error_and_log(monkeypatch, caplog):
    detail = "EvalError: Refused to evaluate a string as JavaScript"

    async def rpc(user_id, frame, timeout=30.0):
        if frame["type"] == "bridge.exec":
            return {"type": "bridge.error", "code": "exception", "detail": detail}
        return {"type": f"{frame['type']}.result", "ok": True}

    _patch_rpc(monkeypatch, rpc)
    with pytest.raises(BridgeError) as e:
        asyncio.run(BridgeClient("u").text_first(["x"]))
    assert e.value.kind == "exec_failed"
    assert e.value.detail == f"exception: {detail}"

    caplog.set_level(logging.WARNING, logger="betway.bridge")
    out = asyncio.run(run_bridge_parlay(None, "u-9", {
        "betway_url": "http://127.0.0.1:1/slip.html", "stake": "10", "action": "place",
        "selections": [{"market_label": "M", "pick": "P", "odds": 2.0,
                        "selector": "[data-testid='outcome-1']"}],
    }))
    assert out["stage"] == "bridge_error"
    assert detail in out["message"]
    assert any(detail in r.getMessage() and "u-9" in r.getMessage() for r in caplog.records)


def test_error_without_detail_keeps_plain_code(monkeypatch):
    async def rpc(user_id, frame, timeout=30.0):
        return {"type": "bridge.error", "code": "no_tab"}

    _patch_rpc(monkeypatch, rpc)
    with pytest.raises(BridgeError) as e:
        asyncio.run(BridgeClient("u").text_first(["x"]))
    assert e.value.detail == "no_tab"
