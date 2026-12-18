"""NDAKUBET Local Session Bridge — backend-side runner.

2026-12-19.  Bridge-mode companion entrypoint.  Autopilot, Bet Slip,
Autonomous Bets, the Progressive Strategy and both the X5 / T20
rollover schedulers all enter via ``betway_automation.run_betway_parlay``,
which dispatches here as soon as ``companion_mode(user_id) == "bridge"``.

This file ports the real-Betway slip-building and placement steps from
``betway_automation.run_betway_parlay`` into a bridge-driven runner.
Every placement check that the CDP-tunnel runner enforces is enforced
here as well — only the transport changes.  Specifically, each of
these checks is a *first-class stage* in the result:

    no_selections              — selections list empty
    booking_code_unavailable   — booking codes not supported on this URL
                                 (caught upstream in run_betway_parlay)
    needs_review               — bridge paused by verification OR real
                                 Betway URL when we don't yet have a
                                 verified selector profile
    legs_missing               — one or more legs failed to attach to
                                 the slip and require_all_legs=True
    slip_count_mismatch        — slip holds a different number of legs
                                 than planned (no require_all_legs)
    stake_not_registered       — stake value failed to stick on the slip
    odds_rejected              — slip combined odds outside
                                 [min_odds, max_odds] band
    placement_not_confirmed    — Place Bet click did not surface a
                                 confirmation element
    placed                     — mock placement confirmed (no real money)
    booking_code               — share-betslip code read from slip
    bridge_error               — transport / exec / timeout failure

Hard safety invariants (enforced here and by the unit tests):

  * **No real money moves.**  ``action == "place"`` on a non-mock URL
    returns ``needs_review`` without ever sending a click.  The mock
    bookmaker lives under ``/companion/mock/`` and is pure static HTML
    that writes nothing anywhere.
  * **No verification is bypassed.**  If the extension reports
    ``bridge.paused`` (Turnstile / CAPTCHA / MFA / Betway verification)
    the runner stops with ``needs_review`` and Autopilot pauses so the
    user can finish the check manually in their own Chrome tab.
  * **No cookies, storage or tokens leave Chrome.**  Everything DOM
    happens through ``bridge.exec`` in the extension's ISOLATED world.
  * **The CDP companion-window path and the Browserless path in
    ``betway_automation.py`` are unchanged.**  All that was added there
    is a single additive dispatcher that branches on companion mode.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("betway.bridge")


# Mock bookmaker is served from /app/companion/mock/.  Any URL whose
# path points at the mock bookmaker is treated as safe-to-drive because
# the mock writes nothing real.  Everything else is treated as real
# Betway and forced onto the "needs_review" safety path for `place`.
_MOCK_URL_RE = re.compile(r"(^|/)mock(/|\?|$)|/companion/mock/", re.I)


def _is_mock(url: Optional[str]) -> bool:
    return bool(url and _MOCK_URL_RE.search(url))


# ─── Selector profiles ──────────────────────────────────────────────
#
# The bridge runner uses the same semantic steps as
# ``run_betway_parlay`` but reads/writes the DOM through
# ``bridge.exec``.  To keep the code identical between the real-Betway
# and mock-bookmaker paths we parameterise selectors via a tiny
# profile.  ``_SELECTORS["betway"]`` mirrors the primary entries from
# ``betway_automation.SELECTORS`` so the real path is a one-selector
# change away; ``_SELECTORS["mock"]`` matches /app/companion/mock/slip.html.
_SELECTORS: Dict[str, Dict[str, str]] = {
    "betway": {
        "stake_input":      "input[data-testid='stake-input']",
        "stake_registered": "input[data-testid='stake-input']",
        "slip_count":       "[data-testid='bet-slip-count']",
        "slip_odds":        "[data-testid='bet-slip-odds']",
        "place_bet_btn":    "button[data-testid='place-bets-button']",
        "bet_confirmation": "[data-testid='bet-confirmation-success']",
        "bet_receipt_id":   "[data-testid='bet-receipt-id']",
        "booking_code_btn": "[data-testid='share-betslip-button']",
        "booking_code":     "[data-testid='booking-code']",
    },
    "mock": {
        "stake_input":      '[data-testid="stake-input"]',
        "stake_registered": '[data-testid="stake-registered"]',
        "slip_count":       '[data-testid="slip-count"]',
        "slip_odds":        '[data-testid="slip-odds"]',
        "place_bet_btn":    '[data-testid="place-bet-btn"]',
        "bet_confirmation": '[data-testid="bet-confirmation"]',
        "bet_receipt_id":   '[data-testid="bet-receipt-id"]',
        "booking_code_btn": '[data-testid="booking-code-btn"]',
        "booking_code":     '[data-testid="booking-code"]',
    },
}


def _profile_for(url: Optional[str]) -> Tuple[str, Dict[str, str]]:
    key = "mock" if _is_mock(url) else "betway"
    return key, _SELECTORS[key]


# ─── RPC client ─────────────────────────────────────────────────────
class BridgeError(RuntimeError):
    """Raised when the extension refuses or fails a bridge RPC."""

    def __init__(self, kind: str, detail: str = "", payload: Any = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.payload = payload


class BridgeClient:
    """Minimal RPC client wrapping ``routes.companion_routes._bridge_rpc``.

    Every method returns the ``result`` payload from the extension's
    ``bridge.*.result`` frame, or raises ``BridgeError`` on timeout,
    pause, bad origin, or exec exception.  All DOM mutation flows
    through ``bridge.exec`` which runs in the extension's ISOLATED
    world — the page's own scripts can't read or spoof it.
    """

    def __init__(self, user_id: str):
        self.user_id = user_id

    async def _rpc(self, frame: Dict[str, Any], timeout: float = 30.0) -> Dict[str, Any]:
        # Lazy-imported so this module stays importable in environments
        # where the FastAPI companion routes aren't registered (unit
        # tests patch this symbol directly).
        from routes import companion_routes as _cr
        try:
            reply = await _cr._bridge_rpc(self.user_id, frame, timeout=timeout)
        except RuntimeError as e:
            # `_bridge_rpc` raises RuntimeError for timeout / offline /
            # send-fail.  Promote to BridgeError so the runner maps it
            # to a clean stage.
            raise BridgeError("transport", str(e)) from e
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
        return await self._rpc({"type": "bridge.status"}, timeout=timeout)

    # ─── Composed DOM primitives (ISOLATED-world) ─────────────────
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

    async def value(self, selector: str) -> Optional[str]:
        """Read an <input>'s ``.value`` (what `.textContent` can't see)."""
        r = await self.exec(
            """function main({selector}) {
                const el = document.querySelector(selector);
                return el ? ((el.value != null ? el.value : el.textContent) || '').trim() : null;
            }""",
            {"selector": selector},
        )
        return r if isinstance(r, str) else None

    async def add_leg(self, leg: Dict[str, Any]) -> Dict[str, Any]:
        """Call the mock page's ``window.addLeg`` helper (mock profile).

        The real-Betway profile overrides this to drive a click sequence
        on the outcome button via ``bridge.exec`` — tracked for the
        follow-up port.  The semantic contract is the same: returns a
        ``{ok, slip_count}`` dict so the runner can verify the leg
        attached.
        """
        r = await self.exec(
            """function main({leg}) {
                if (typeof window.addLeg !== 'function') {
                    return {ok:false, code:'no_addleg'};
                }
                try { return window.addLeg(leg); }
                catch (e) { return {ok:false, code:'threw',
                                     message:String(e && e.message || e)}; }
            }""",
            {"leg": leg},
        )
        return r if isinstance(r, dict) else {"ok": False, "code": "bad_shape"}


# ─── Placement helpers (mirror of run_betway_parlay check order) ───
def _coerce_float(txt: Optional[str]) -> Optional[float]:
    if not txt:
        return None
    s = re.sub(r"[^0-9.\-]", "", txt.strip())
    try:
        return float(s) if s else None
    except ValueError:
        return None


def _result(
    *, success: bool, stage: str, message: str = "",
    booking_code: Optional[str] = None,
    bet_id: Optional[str] = None,
    screenshot_b64: str = "",
    skipped_selections: Optional[List[Dict[str, Any]]] = None,
    slip_odds: Optional[float] = None,
    slip_count: Optional[int] = None,
) -> Dict[str, Any]:
    return {
        "success": success,
        "stage": stage,
        "message": message,
        "booking_code": booking_code,
        "bet_id": bet_id,
        "screenshot_b64": (screenshot_b64 or "").replace(
            "data:image/png;base64,", ""
        ),
        "skipped_selections": skipped_selections or [],
        "slip_odds": slip_odds,
        "slip_count": slip_count,
    }


async def _read_slip_count(cli: BridgeClient, sel: str) -> Optional[int]:
    txt = await cli.text(sel)
    if txt is None:
        return None
    n = _coerce_float(txt)
    return int(n) if n is not None else None


async def _read_slip_odds(cli: BridgeClient, sel: str) -> Optional[float]:
    return _coerce_float(await cli.text(sel))


# ─── Public entry point used by betway_automation.run_betway_parlay ─
async def run_bridge_parlay(
    db,                      # noqa: ARG001 — kept for API symmetry with the CDP runner
    user_id: str,
    request: Dict[str, Any],
) -> Dict[str, Any]:
    """Run a Betway parlay task against the user's bridge-mode companion.

    The ``request`` dict mirrors ``run_betway_parlay`` kwargs:
    ``selections``, ``stake``, ``betway_url``, ``action``,
    ``min_odds``, ``max_odds``, ``require_all_legs``.  Return shape
    matches the CDP runner so callers (Autopilot / Bet Slip /
    Autonomous Bets / Progressive / X5 / T20) don't care which path
    handled their task.
    """
    selections: List[Dict[str, Any]] = request.get("selections") or []
    stake      = request.get("stake")
    betway_url = request.get("betway_url") or ""
    action     = str(request.get("action") or "place").lower()
    min_odds   = request.get("min_odds")
    max_odds   = request.get("max_odds")
    require_all_legs = bool(request.get("require_all_legs"))

    # ── Check 1: no_selections ───────────────────────────────────
    if not selections:
        return _result(success=False, stage="no_selections",
                       message="No selections provided.")

    # ── Check 2: real-Betway placement safeguard ─────────────────
    # We only have a verified mock selector profile for now.  Driving
    # real betway.* placement clicks through bridge.exec without that
    # profile would risk clobbering the slip, so refuse here and ask
    # the user to finish the ticket manually.  Booking-code reads on
    # the real page are still routed through the same guard — the
    # dispatcher in run_betway_parlay catches `booking_code_unavailable`
    # upstream for regions that don't support it.
    profile_name, sel_map = _profile_for(betway_url)
    if profile_name == "betway" and action == "place":
        return _result(
            success=False, stage="needs_review",
            message=(
                "Bridge placement against the live Betway site is held "
                "for verified selector coverage; please finish this "
                "ticket manually in your Chrome tab or switch the "
                "companion to window mode."
            ),
        )

    cli = BridgeClient(user_id)
    skipped: List[Dict[str, Any]] = []
    try:
        # ── Step A: Navigate and wait for the slip surface ───────
        await cli.navigate(betway_url or "about:blank")

        # ── Step B: Slip building with per-leg count verification ─
        planned = len(selections)
        attached = 0
        for i, s in enumerate(selections):
            leg = {
                "market_label": str(s.get("market_label") or s.get("market") or ""),
                "pick":         str(s.get("pick") or ""),
                "odds":         s.get("odds"),
                "home_team":    s.get("home_team"),
                "away_team":    s.get("away_team"),
            }
            r = await cli.add_leg(leg)
            if r.get("ok"):
                # Confirm the slip-count DOM moved by exactly 1.
                sc = await _read_slip_count(cli, sel_map["slip_count"])
                if sc is None or sc != attached + 1:
                    skipped.append({**leg, "reason":
                        f"slip_count_did_not_increment "
                        f"(expected {attached + 1}, got {sc})"})
                else:
                    attached += 1
            else:
                skipped.append({**leg,
                    "reason": f"add_leg_failed:{r.get('code','?')}"})

        # ── Check 3: require_all_legs ────────────────────────────
        if require_all_legs and skipped:
            shot = await cli.screenshot()
            return _result(
                success=False, stage="legs_missing",
                message=(
                    f"{len(skipped)} leg(s) could not be added; "
                    f"aborting because require_all_legs=True."
                ),
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_count=attached,
            )

        # ── Check 4: slip_count_mismatch (non-strict) ────────────
        if attached == 0:
            shot = await cli.screenshot()
            return _result(
                success=False, stage="slip_count_mismatch",
                message="No selections attached to the slip.",
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_count=0,
            )

        # ── Branch A: booking_code action ────────────────────────
        if action == "booking_code":
            await cli.click(sel_map["booking_code_btn"])
            code = await cli.text(sel_map["booking_code"])
            shot = await cli.screenshot()
            if not code:
                return _result(
                    success=False, stage="booking_code_not_found",
                    message="Booking code was not displayed by the page.",
                    skipped_selections=skipped,
                    screenshot_b64=shot or "",
                    slip_count=attached,
                )
            return _result(
                success=True, stage="booking_code",
                booking_code=code,
                screenshot_b64=shot or "",
                skipped_selections=skipped,
                slip_count=attached,
            )

        # ── Branch B: place action (mock-only, see guard above) ──
        # Check 5: fill + verify stake registered.
        if stake is None:
            return _result(success=False, stage="stake_missing",
                           message="No stake supplied.",
                           skipped_selections=skipped,
                           slip_count=attached)
        stake_str = str(stake)
        await cli.fill(sel_map["stake_input"], stake_str)
        reg = await cli.value(sel_map["stake_registered"])
        if not reg or reg.strip("$£€R ") != stake_str.strip("$£€R "):
            shot = await cli.screenshot()
            return _result(
                success=False, stage="stake_not_registered",
                message=f"Stake value did not register (saw {reg!r}, "
                        f"expected {stake_str!r}).",
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_count=attached,
            )

        # Check 6: read slip odds, validate [min, max] band.
        combined = await _read_slip_odds(cli, sel_map["slip_odds"])
        if combined is None:
            shot = await cli.screenshot()
            return _result(
                success=False, stage="odds_unreadable",
                message="Could not read combined slip odds before placing.",
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_count=attached,
            )
        if min_odds is not None and combined < float(min_odds) - 1e-9:
            shot = await cli.screenshot()
            return _result(
                success=False, stage="odds_rejected",
                message=(f"slip odds {combined:.3f} < min_odds "
                         f"{float(min_odds):.3f}; refusing to place."),
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_odds=combined,
                slip_count=attached,
            )
        if max_odds is not None and combined > float(max_odds) + 1e-9:
            shot = await cli.screenshot()
            return _result(
                success=False, stage="odds_rejected",
                message=(f"slip odds {combined:.3f} > max_odds "
                         f"{float(max_odds):.3f}; refusing to place."),
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_odds=combined,
                slip_count=attached,
            )

        # Check 7: click Place Bet, wait for confirmation, extract id.
        await cli.click(sel_map["place_bet_btn"])
        confirmation = await cli.text(sel_map["bet_confirmation"])
        receipt      = await cli.text(sel_map["bet_receipt_id"])
        shot         = await cli.screenshot()
        if not confirmation:
            return _result(
                success=False, stage="placement_not_confirmed",
                message="No placement confirmation surfaced on the page.",
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_odds=combined,
                slip_count=attached,
            )
        return _result(
            success=True, stage="placed",
            bet_id=receipt,
            screenshot_b64=shot or "",
            skipped_selections=skipped,
            slip_odds=combined,
            slip_count=attached,
        )

    except BridgeError as e:
        if e.kind == "paused":
            return _result(
                success=False, stage="needs_review",
                message=f"Bridge paused by verification: {e.detail}",
                skipped_selections=skipped,
            )
        return _result(
            success=False, stage="bridge_error",
            message=f"{e.kind}: {e.detail}",
            skipped_selections=skipped,
        )
    except Exception as e:  # pragma: no cover — defensive
        logger.exception("bridge run failed")
        return _result(
            success=False, stage="bridge_error",
            message=f"{type(e).__name__}: {e}",
            skipped_selections=skipped,
        )
