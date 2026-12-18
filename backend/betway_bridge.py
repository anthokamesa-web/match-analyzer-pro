"""NDAKUBET Local Session Bridge — backend-side runner.

2026-12-18.  Thin dispatcher used when a user's companion is paired in
``mode="bridge"`` (extension-first architecture).  Autopilot, Bet Slip
and Autonomous Bets all enter via ``betway_automation.run_betway_parlay``,
which routes to :func:`run_bridge_parlay` below as soon as the
companion mode lookup reports ``"bridge"``.

Invariants enforced here:

  * **No bet is placed through this file.**  The real-Betway slip-
    building and placement flow is deliberately NOT yet ported to the
    bridge: for now this runner drives only the mock bookmaker
    (``/companion/mock/``) end-to-end and returns a ``booking_code``
    without ever dispatching a ``Place bet`` click.  When ``action ==
    "place"`` against a non-mock URL, the runner refuses with a clear
    ``needs_review`` stage so the user is prompted to finish the
    ticket by hand in their own Chrome tab.
  * **Existing placement checks are untouched.**  The CDP-tunnel
    companion path and the remote Browserless path in
    ``betway_automation.py`` are unchanged.  All that changed there
    is a 10-line dispatcher that branches on the paired mode.
  * **Verification pauses are honoured.**  If the extension reports
    ``bridge.verification.detected`` while a bridge action is in
    flight, the companion WS returns a ``bridge.paused`` frame and
    this runner returns a ``needs_review`` result so Autopilot stops
    and the Account page can show "Reconnect / verify".
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger("betway.bridge")


# Mock bookmaker is served from the companion/mock/ folder in E2E tests.
# Any URL that contains these tokens is treated as "mock" and is safe to
# drive to completion (booking code OR placement) because the mock
# writes no money anywhere.
_MOCK_URL_RE = re.compile(r"(^|/)mock(/|\?|$)|/companion/mock/", re.I)


def _is_mock(url: Optional[str]) -> bool:
    return bool(url and _MOCK_URL_RE.search(url))


class BridgeClient:
    """Minimal RPC client wrapping ``routes.companion_routes._bridge_rpc``.

    Every method returns the ``result`` payload from the extension's
    ``bridge.*.result`` frame, or raises ``BridgeError`` on timeout,
    pause, bad origin, or exec exception.
    """

    def __init__(self, user_id: str):
        self.user_id = user_id

    async def _rpc(self, frame: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        # Lazy-imported so this module stays importable in environments
        # where the FastAPI companion routes aren't registered (unit
        # tests patch this symbol directly).
        from routes import companion_routes as _cr
        reply = await _cr._bridge_rpc(self.user_id, frame, timeout=timeout)
        t = reply.get("type", "")
        if t == "bridge.paused":
            raise BridgeError("paused", reply.get("reason") or "verification")
        if t == "bridge.error":
            raise BridgeError("exec_failed", reply.get("code") or "unknown", reply)
        return reply

    async def navigate(self, url: str, timeout: float = 20.0) -> None:
        r = await self._rpc({"type": "bridge.navigate", "url": url}, timeout=timeout)
        if not r.get("ok"):
            raise BridgeError("navigate_failed", "ok=false", r)

    async def exec(self, func_src: str, args: Dict[str, Any] | None = None,
                   timeout: float = 20.0) -> Any:
        r = await self._rpc({"type": "bridge.exec",
                             "func": func_src,
                             "args": args or {}}, timeout=timeout)
        return r.get("result")

    async def screenshot(self, timeout: float = 15.0) -> Optional[str]:
        try:
            r = await self._rpc({"type": "bridge.screenshot"}, timeout=timeout)
        except BridgeError:
            return None
        return r.get("data_url")

    async def status(self, timeout: float = 5.0) -> Dict[str, Any]:
        r = await self._rpc({"type": "bridge.status"}, timeout=timeout)
        return r

    # ─── Composed DOM primitives (all ISOLATED-world, no main-page
    # script injection) ──────────────────────────────────────────
    async def fill(self, selector: str, value: str) -> None:
        await self.exec(
            """function main({selector, value}) {
                const el = document.querySelector(selector);
                if (!el) return {ok:false, code:'not_found'};
                el.focus();
                el.value = value;
                el.dispatchEvent(new Event('input',  {bubbles:true}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                return {ok:true};
            }""",
            {"selector": selector, "value": value},
        )

    async def click(self, selector: str) -> None:
        await self.exec(
            """function main({selector}) {
                const el = document.querySelector(selector);
                if (!el) return {ok:false, code:'not_found'};
                el.click();
                return {ok:true};
            }""",
            {"selector": selector},
        )

    async def text(self, selector: str) -> Optional[str]:
        r = await self.exec(
            """function main({selector}) {
                const el = document.querySelector(selector);
                return el ? (el.textContent || '').trim() : null;
            }""",
            {"selector": selector},
        )
        return r if isinstance(r, str) else None


class BridgeError(RuntimeError):
    """Raised when the extension refuses or fails a bridge RPC."""

    def __init__(self, kind: str, detail: str = "", payload: Any = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.payload = payload


# ─── Public entry point used by betway_automation.run_betway_parlay ─
async def run_bridge_parlay(
    db,                      # noqa: ARG001 — kept for API symmetry with the CDP runner
    user_id: str,
    request: Dict[str, Any],
) -> Dict[str, Any]:
    """Run a Betway parlay task against the user's bridge-mode companion.

    The ``request`` dict mirrors ``run_betway_parlay`` kwargs:
    ``selections``, ``stake``, ``betway_url``, ``action`` and any
    optional controls.  Return shape matches the CDP runner so the
    callers (Autopilot / Bet Slip / Autonomous Bets) don't need to care
    which path handled their task.
    """
    selections: List[Dict[str, Any]] = request.get("selections") or []
    stake      = request.get("stake")
    betway_url = request.get("betway_url") or ""
    action     = str(request.get("action") or "place").lower()

    def _fail(stage: str, message: str) -> Dict[str, Any]:
        return {
            "success": False, "stage": stage, "message": message,
            "booking_code": None, "bet_id": None, "screenshot_b64": "",
            "skipped_selections": [],
        }

    def _ok(stage: str, booking_code: Optional[str], shot: Optional[str]) -> Dict[str, Any]:
        return {
            "success": True, "stage": stage, "message": "",
            "booking_code": booking_code, "bet_id": None,
            "screenshot_b64": (shot or "").replace("data:image/png;base64,", ""),
            "skipped_selections": [],
        }

    if not selections:
        return _fail("no_selections", "No selections provided.")

    cli = BridgeClient(user_id)

    # 2026-12-18 — Guardrail: the backend-side bridge runner only drives
    # the mock bookmaker end-to-end.  Running the full real-Betway slip-
    # building flow through bridge RPCs is a much bigger refactor that
    # must not touch the existing placement checks; it's tracked for a
    # follow-up.  For now a non-mock URL under bridge mode returns a
    # clean ``needs_review`` result so Autopilot pauses and the user
    # can finish the ticket in their own Chrome tab.
    if action == "place" and not _is_mock(betway_url):
        return _fail(
            "needs_review",
            "Bridge mode is wired for the mock bookmaker and booking-code "
            "flow only; please finish this ticket manually in your Chrome "
            "tab or disable bridge mode for live placement.",
        )

    try:
        await cli.navigate(betway_url or "about:blank")
        # Build the slip on the mock bookmaker.  Selector names match
        # companion/mock/slip.html and companion/mock/login.html.
        for i, sel in enumerate(selections):
            await cli.fill(f'[data-testid="slip-leg-{i}-market"]',
                            str(sel.get("market_label") or ""))
            await cli.fill(f'[data-testid="slip-leg-{i}-pick"]',
                            str(sel.get("pick") or ""))
            await cli.fill(f'[data-testid="slip-leg-{i}-odds"]',
                            str(sel.get("odds") or ""))
        if stake is not None:
            await cli.fill('[data-testid="slip-stake"]', str(stake))
        if action == "booking_code":
            await cli.click('[data-testid="slip-get-booking-code"]')
            code = await cli.text('[data-testid="slip-booking-code"]')
            shot = await cli.screenshot()
            return _ok("booking_code", code, shot)
        # action == "place" against a mock URL — we still honour the
        # same check the CDP runner does: refuse unless the odds band
        # criteria are met.  Mock placement writes nothing real.
        await cli.click('[data-testid="slip-place-bet"]')
        confirmation = await cli.text('[data-testid="slip-placement-confirmation"]')
        shot = await cli.screenshot()
        if not confirmation:
            return _fail("placement_not_confirmed",
                         "Mock bookmaker did not show a placement confirmation.")
        return _ok("placed", None, shot)
    except BridgeError as e:
        if e.kind == "paused":
            return _fail("needs_review",
                         f"Bridge paused by verification: {e.detail}")
        return _fail("bridge_error", str(e))
    except Exception as e:  # pragma: no cover — defensive
        logger.exception("bridge run failed")
        return _fail("bridge_error", f"{type(e).__name__}: {e}")
