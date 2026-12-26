"""Ticket follow-up (26 Dec): live step updates + leg diagnostics.

* The Session Bridge runner never reported progress, so the Bet Slip panel
  stayed on "Launching browser..." while the automation kept running.
  run_bridge_parlay now takes ``on_stage(stage, detail)`` and reports every
  step (opening Betway, adding pick N of M, stake, placing, confirming).
* A leg whose pick is not found now says what the market section showed,
  so a failure can be matched to Betway's page instead of guessed.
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
from betway_bridge import BridgeClient, _add_leg  # noqa: E402
from tests.test_bridge_slip_safety import Betway, _sel  # noqa: E402
from tests.test_bridge_market_and_stake import Ext, TARGET as T2, _sel as _sel2  # noqa: E402

TARGET = "https://betway.com/g/en-ca/"


def _patch(monkeypatch, bw):
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", no_sleep)
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/sports/event/1")
    mod = sys.modules.get("routes.companion_routes")
    if mod is not None and hasattr(mod, "_bridge_rpc"):
        monkeypatch.setattr(mod, "_bridge_rpc", bw.rpc)
    else:
        class _Shim:
            companion_mode = None
            _bridge_rpc = staticmethod(bw.rpc)
        monkeypatch.setitem(sys.modules, "routes.companion_routes", _Shim)


def _go(monkeypatch, bw, sels, on_stage=None, **kw):
    _patch(monkeypatch, bw)
    req = {"selections": sels, "stake": "1", "betway_url": TARGET, "action": "place", **kw}
    if on_stage is None:
        return asyncio.run(betway_bridge.run_bridge_parlay(None, "u", req))
    return asyncio.run(betway_bridge.run_bridge_parlay(None, "u", req, on_stage=on_stage))


# ─── live progress ───────────────────────────────────────────────────
def test_placed_slip_reports_every_step_in_order(monkeypatch):
    seen = []

    async def on_stage(stage, detail=None):
        seen.append((stage, detail))

    sels = [_sel(), _sel("1X2 Match Result", "Away Win", "Tiaret", "Kolea"),
            _sel("1X2 Match Result", "Draw", "Bejaia", "Oran")]
    out = _go(monkeypatch, Betway(), sels, on_stage)
    assert out["success"] is True
    stages = [s for s, _ in seen]
    order = ["opening_betway", "adding_selection", "selections_complete",
             "entering_stake", "placing_bet", "confirming"]
    idx = [stages.index(s) for s in order]
    assert idx == sorted(idx)
    adds = [d for s, d in seen if s == "adding_selection"]
    assert len(adds) == 3 and adds[0].startswith("Adding pick 1 of 3") and adds[2].startswith("Adding pick 3 of 3")


def test_progress_is_optional(monkeypatch):
    assert _go(monkeypatch, Betway(), [_sel()])["success"] is True


def test_broken_progress_callback_never_aborts_the_bet(monkeypatch):
    def boom(stage, detail=None):
        raise RuntimeError("db down")
    assert _go(monkeypatch, Betway(), [_sel()], boom)["success"] is True


def test_single_argument_callback_is_supported(monkeypatch):
    # the cross-pod stage writer takes one argument
    got = []

    async def one_arg(stage):
        got.append(stage)
    assert _go(monkeypatch, Betway(), [_sel()], one_arg)["success"] is True
    assert any(s.startswith("entering_stake") for s in got)


def test_aborted_slip_reports_why_it_stopped(monkeypatch):
    seen = []

    async def on_stage(stage, detail=None):
        seen.append(stage)
    bw = Betway(fail_markets={"Draw No Bet"})
    out = _go(monkeypatch, bw, [_sel(), _sel("Draw No Bet (DNB)", "Away Win (Draw Refunded)", "Tiaret", "Kolea")],
              on_stage, require_all_legs=True)
    assert out["success"] is False
    assert "adding_selection" in seen and "placing_bet" not in seen


# ─── leg diagnostics ─────────────────────────────────────────────────
def test_pick_not_found_says_what_the_market_showed(monkeypatch):
    async def no_sleep(_s):
        return None
    monkeypatch.setattr(betway_bridge, "_sleep", no_sleep)
    monkeypatch.setattr(betway_bridge, "_cached_event_href", lambda *a: "/sports/event/1")
    e = Ext({"click_market_outcome": [{"ok": False, "reason": "line_not_found", "count": 4,
                                       "line_checked": True,
                                       "names": ["Over 0.5", "Under 0.5", "Over 2.5", "Under 2.5"]}]})
    mod = sys.modules.get("routes.companion_routes")
    if mod is not None and hasattr(mod, "_bridge_rpc"):
        monkeypatch.setattr(mod, "_bridge_rpc", e.rpc)
    else:
        class _Shim:
            companion_mode = None
            _bridge_rpc = staticmethod(e.rpc)
        monkeypatch.setitem(sys.modules, "routes.companion_routes", _Shim)
    r = asyncio.run(_add_leg(BridgeClient("u"),
                             _sel2("Over/Under 1.5 Goals", "Over 1.5 Goals", "Everton", "Sunderland"), T2))
    assert r["ok"] is False
    assert r["reason"].startswith("outcome_not_found:line_not_found")
    assert "Over 0.5" in r["reason"] and "Under 2.5" in r["reason"]


JS = r"""
import { DOM_ACTIONS } from "EXT/dom_actions.js";
const f = new Function("return (" + DOM_ACTIONS.click_market_outcome.toString() + ")")();
const mk = (tag, o = {}) => { const n = { tag, attrs: o.attrs || {}, text: o.text || "", kids: [], parent: null,
  get tagName() { return tag; }, get innerText() { return this.text || this.kids.map(k => k.innerText).join(" "); },
  get textContent() { return this.innerText; }, className: "",
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
  getBoundingClientRect() { return { width: 10, height: 10 }; }, click() { this.c = (this.c || 0) + 1; },
  scrollIntoView() {}, contains(x) { for (let p = x; p; p = p.parent) if (p === this) return true; return false; },
  closest() { return null; },
  querySelectorAll(sel) { const all = (r) => [r, ...r.kids.flatMap(all)];
    const t = (m) => sel.includes("'" + m + "'") ; return all(this).filter(x => x !== this && sel.split(",").some(s => { s = s.trim();
      const m = s.match(/^\[data-testid='([^']+)'\]$/); if (m) return x.attrs["data-testid"] === m[1];
      if (s === "button") return x.tag === "BUTTON"; if (s === "[role='button']") return false;
      if (/^(h2|h3|h4|header)$/.test(s)) return x.tag === s.toUpperCase(); return false; })); },
  add(...ks) { for (const k of ks) { k.parent = this; this.kids.push(k); } return this; } }; return n; };
const hdr = mk("BUTTON", { text: "Total Goals", attrs: { "data-testid": "table-header", "aria-expanded": "true" } });
const title = mk("SPAN", { text: "Total Goals", attrs: { "data-testid": "table-header-title" } });
const sec = mk("SECTION", { attrs: { "data-testid": "market-table-section" } }).add(hdr);
hdr.add(title);
for (const [nm, odds] of [["Over 0.5", "1.10"], ["Under 0.5", "7.00"], ["Over 2.5", "1.90"], ["Under 2.5", "1.90"]])
  sec.add(mk("BUTTON", { text: odds, attrs: { "data-testid": "outcome", "data-outcomename": nm } }));
const root = mk("DIV").add(sec);
globalThis.document = { querySelectorAll(sel) { const all = (r) => [r, ...r.kids.flatMap(all)];
  return all(root).filter(x => sel.split(",").some(s => { s = s.trim(); const m = s.match(/^\[data-testid='([^']+)'\]$/);
    if (m) return x.attrs["data-testid"] === m[1]; if (s === "button") return x.tag === "BUTTON";
    if (/^(h2|h3|h4|header)$/.test(s)) return x.tag === s.toUpperCase(); return false; })); } };
globalThis.getComputedStyle = () => ({ display: "block", visibility: "visible" });
console.log(JSON.stringify(f({ labels: ["Total Goals"], variants: ["O 1.5", "Over 1.5"], pos: null })));
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_extension_lists_the_outcomes_it_saw(tmp_path):
    f = tmp_path / "h.mjs"
    f.write_text(JS.replace("EXT/", (ROOT / "companion" / "extension").as_uri() + "/"))
    r = subprocess.run(["node", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["ok"] is False and out["reason"] == "outcome_not_in_market"
    assert out["names"] == ["over 0.5", "under 0.5", "over 2.5", "under 2.5"]
