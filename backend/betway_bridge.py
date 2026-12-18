"""NDAKUBET Local Session Bridge — backend-side runner.

2026-12-19.  Bridge-mode companion entrypoint.  Autopilot, Bet Slip,
Autonomous Bets, the Progressive Strategy and both the X5 / T20
rollover schedulers all enter via ``betway_automation.run_betway_parlay``,
which dispatches here as soon as ``companion_mode(user_id) == "bridge"``.

This runner uses the **same selectors and the same placement-check
helpers as the CDP path** (``betway_automation.SELECTORS`` and
``check_odds_band`` / ``check_require_all_legs``).  Only the transport
changes: every DOM read/write flows through ``bridge.exec`` in the
extension's ISOLATED world instead of a Playwright ``Page``.

Hard safety invariants:

  * **No real money moves in the test suite.**  Unit tests patch
    ``_bridge_rpc`` with a fake companion that counts every
    ``place-bets-button`` click; the only clicks that ever fire land
    on a static mock HTML button that writes to its own DOM.
  * **No verification is bypassed.**  If the extension reports
    ``bridge.paused`` (Cloudflare Turnstile, CAPTCHA, MFA or Betway
    verification) the runner stops with stage ``needs_review`` and
    Autopilot pauses so the user can finish the check manually in
    their own Chrome tab — we never click, submit, solve or hide any
    challenge.
  * **No cookies, tokens, local storage or browser identity leave
    Chrome.**  The extension runs in the ISOLATED world and the
    original Chrome tab remains the authentication authority.
  * **The CDP companion-window path and the Browserless fallback in
    ``betway_automation.py`` are byte-identical.**  The only addition
    there is a ~20-line dispatcher that branches on companion mode,
    plus the shared check helpers both runners now call.

Result-shape contract (identical to the CDP runner):

    {"success": bool, "stage": str, "message": str,
     "booking_code": str|None, "bet_id": str|None,
     "screenshot_b64": str, "skipped_selections": list[dict],
     "slip_odds": float|None, "slip_count": int|None}
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

# Share both the selector lists and the placement-check helpers with
# the CDP runner.  Importing lazily would break the mock tests (they
# need SELECTORS at module load); it's safe because betway_automation
# is already loaded in every entry point that reaches this file.
from betway_automation import (
    SELECTORS,
    build_outcome_locators,
    check_odds_band,
    check_require_all_legs,
)

logger = logging.getLogger("betway.bridge")


# ─── RPC transport ─────────────────────────────────────────────────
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
    async def click_first(self, selectors: List[Any]) -> bool:
        """Click the first visible element matched by any locator in
        the list.  Each entry may be either:

          * a plain CSS string — matches by ``querySelector`` only
          * a ``{"css": "...", "text": "..."}`` dict — matches by
            ``querySelectorAll(css)`` filtered by
            ``textContent`` substring (case-insensitive).

        Mirrors the ``[css] :has-text('v')`` race ``run_betway_parlay``
        runs through for every outcome tile — same structure, same
        order, just native ``querySelector`` on the bridge side so
        it works inside ``bridge.exec``'s ISOLATED world.
        """
        r = await self.exec(
            """function main({locators}) {
                const visible = (el) => {
                    if (!el || el.disabled) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                for (const loc of locators) {
                    const css  = (typeof loc === 'string') ? loc : (loc && loc.css);
                    const text = (typeof loc === 'object' && loc)   ? (loc.text || '') : '';
                    if (!css) continue;
                    let nodes = [];
                    try { nodes = Array.from(document.querySelectorAll(css)); }
                    catch (e) { continue; }
                    for (const el of nodes) {
                        if (!visible(el)) continue;
                        if (text) {
                            const t = (el.textContent || '').trim().toLowerCase();
                            if (!t.includes(text.toLowerCase())) continue;
                        }
                        el.click();
                        return {ok:true, css, text};
                    }
                }
                return {ok:false};
            }""",
            {"locators": selectors},
        )
        return bool(isinstance(r, dict) and r.get("ok"))

    async def fill_first(self, selectors: List[str], value: str) -> bool:
        """Fill the first match from ``selectors`` with ``value``.
        Mirrors the fallback behaviour of ``_safe_fill`` on the CDP
        runner (minus the keypad fallback — bridge sites use the
        normal <input>)."""
        r = await self.exec(
            """function main({selectors, value}) {
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (!el) continue;
                    el.focus();
                    if ('value' in el) {
                        el.value = value;
                    } else {
                        el.textContent = value;
                    }
                    el.dispatchEvent(new Event('input',  {bubbles:true}));
                    el.dispatchEvent(new Event('change', {bubbles:true}));
                    return {ok:true, selector:sel};
                }
                return {ok:false};
            }""",
            {"selectors": selectors, "value": value},
        )
        return bool(isinstance(r, dict) and r.get("ok"))

    async def text_first(self, selectors: List[str]) -> Optional[str]:
        """Return the textContent (or input .value) of the first
        matching selector, trimmed.  Mirrors ``_find_first`` + read
        on the CDP runner."""
        r = await self.exec(
            """function main({selectors}) {
                for (const sel of selectors) {
                    const el = document.querySelector(sel);
                    if (!el) continue;
                    const v = ('value' in el && el.value != null)
                              ? String(el.value)
                              : (el.textContent || '');
                    const t = v.trim();
                    if (t) return t;
                }
                return null;
            }""",
            {"selectors": selectors},
        )
        return r if isinstance(r, str) else None

    async def read_int(self, selectors: List[str]) -> Optional[int]:
        s = await self.text_first(selectors)
        if s is None:
            return None
        m = re.search(r"-?\d+", s)
        return int(m.group()) if m else None

    async def read_float(self, selectors: List[str]) -> Optional[float]:
        s = await self.text_first(selectors)
        if s is None:
            return None
        m = re.search(r"-?\d+(?:\.\d+)?", s)
        return float(m.group()) if m else None


# ─── add_leg over bridge.exec ───────────────────────────────────────
async def _add_leg(cli: BridgeClient, sel: Dict[str, Any]) -> Dict[str, Any]:
    """Attach a single selection to the slip through ``bridge.exec``.

    Strategy — identical in spirit to ``run_betway_parlay``'s per-leg
    flow, just with the transport swapped:

      1. If the selection carries a ``url`` / ``event_url`` and the
         current page isn't already on it, navigate there first.
      2. Build the ordered outcome-locator race from
         ``selection["selector"]`` + ``selection["alt_selectors"]``.
         When the caller didn't provide them (older callers, or edge
         cases) fall back to the shared ``build_outcome_locators``
         which runs the SAME match + market lookup the CDP runner
         uses live.
      3. Click the first visible match via
         ``BridgeClient.click_first``, which races the locator list
         through native ``querySelector`` in the extension's
         ISOLATED world.
      4. Read the slip-count badge via
         ``SELECTORS["slip_count_display"]`` and return
         ``{ok, slip_count}``.

    Returns ``{"ok": False, "reason": "..."}`` on any failure so
    ``run_bridge_parlay`` can push the leg onto ``skipped_selections``.
    """
    # Primary locator — accept either the structured {css,text} form
    # OR a plain CSS string (back-compat with older callers and the
    # mock fixture).
    locators: List[Any] = []
    primary = sel.get("selector")
    if primary:
        locators.append(primary)
    alt = sel.get("alt_selectors")
    if isinstance(alt, list):
        locators += list(alt)

    # If neither was supplied, run the shared match + market lookup
    # so bridge-mode still works for pre-enrichment callers.
    if not locators:
        locators = list(build_outcome_locators(sel))
    if not locators:
        return {"ok": False, "reason": "no_selector"}

    url = sel.get("url") or sel.get("event_url")
    if isinstance(url, str) and url.strip():
        try:
            await cli.navigate(url.strip())
        except BridgeError as e:
            return {"ok": False, "reason": f"navigate_failed:{e.detail}"}

    clicked = await cli.click_first(locators)
    if not clicked:
        return {"ok": False, "reason": "outcome_not_found"}
    sc = await cli.read_int(SELECTORS["slip_count_display"])
    return {"ok": True, "slip_count": sc}


# ─── Result shape helper ──────────────────────────────────────────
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

    The placement gates — ``check_require_all_legs`` and
    ``check_odds_band`` — are the **same functions**
    ``run_betway_parlay`` now calls, so stage names and messages are
    identical on both transports.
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

    cli = BridgeClient(user_id)
    skipped: List[Dict[str, Any]] = []

    try:
        # ── Step A: open the slip surface ────────────────────────
        await cli.navigate(betway_url or "about:blank")

        # ── Step B: add legs with per-leg slip-count verification ─
        added = 0
        for i, s in enumerate(selections):
            r = await _add_leg(cli, s)
            if not r.get("ok"):
                skipped.append({
                    **s, "idx": i, "reason": r.get("reason", "add_failed"),
                })
                continue
            sc = r.get("slip_count")
            # If the slip badge is present and did NOT move by 1, treat
            # the leg as skipped rather than silently placing a partial
            # slip.  (Matches ``run_betway_parlay`` which logs
            # ``slip_count_after_click`` per leg.)
            if sc is not None and sc != added + 1:
                skipped.append({
                    **s, "idx": i,
                    "reason": (f"slip_count_did_not_increment "
                               f"(expected {added + 1}, got {sc})"),
                })
                continue
            added += 1

        # ── Check 2: require_all_legs (shared helper) ────────────
        _ral = check_require_all_legs(require_all_legs, added, skipped)
        if _ral is not None:
            stage, msg, first = _ral
            logger.warning(
                f"Betway bridge: aborting slip (require_all_legs). "
                f"added={added} skipped={len(skipped)} "
                f"first_reason={first!r}"
            )
            return _result(
                success=False, stage=stage, message=msg,
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=added,
            )

        # ── Check 3: at least one leg attached ───────────────────
        if added == 0:
            return _result(
                success=False, stage="incomplete_slip",
                message="No selections attached to the slip.",
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=0,
            )

        # ── Branch A: booking_code action ────────────────────────
        if action == "booking_code":
            if not await cli.click_first(SELECTORS["booking_code_btn"]):
                return _result(
                    success=False, stage="booking_code_btn_not_found",
                    message="Share-betslip button not visible on the slip.",
                    skipped_selections=skipped,
                    screenshot_b64=(await cli.screenshot()) or "",
                    slip_count=added,
                )
            code = await cli.text_first(SELECTORS["booking_code_display"])
            shot = await cli.screenshot()
            if not code:
                return _result(
                    success=False, stage="booking_code_not_found",
                    message="Booking code was not displayed by the page.",
                    skipped_selections=skipped,
                    screenshot_b64=shot or "", slip_count=added,
                )
            return _result(
                success=True, stage="booking_code",
                booking_code=code, screenshot_b64=shot or "",
                skipped_selections=skipped, slip_count=added,
            )

        # ── Branch B: place action ───────────────────────────────
        # Check 4: fill stake using the real-Betway stake-input list.
        if stake is None:
            return _result(success=False, stage="stake_missing",
                           message="No stake supplied.",
                           skipped_selections=skipped, slip_count=added)
        stake_str = str(stake)
        if not await cli.fill_first(SELECTORS["betslip_stake_input"], stake_str):
            # Betway's Quickbet variant uses a <div role=textbox> — try
            # that selector list too.  Keypad-fallback stays on CDP;
            # the bridge path requires a real <input>/textbox.
            if not await cli.fill_first(SELECTORS["betslip_wager_textbox"], stake_str):
                return _result(
                    success=False, stage="stake_input_not_found",
                    message="Could not find a stake / wager input on the slip.",
                    skipped_selections=skipped,
                    screenshot_b64=(await cli.screenshot()) or "",
                    slip_count=added,
                )
        # Verify stake registered (read what the slip shows back).
        reg = await cli.text_first(SELECTORS["betslip_stake_input"]
                                   + SELECTORS["betslip_wager_textbox"])
        if not reg or reg.strip("$£€R ").strip() not in (
            stake_str, stake_str.rstrip("0").rstrip(".")
        ):
            return _result(
                success=False, stage="stake_not_registered",
                message=(f"Stake value did not register "
                         f"(saw {reg!r}, expected {stake_str!r})."),
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_count=added,
            )

        # Check 5: combined odds via SELECTORS["slip_odds_display"],
        # then the SHARED band helper.
        combined = await cli.read_float(SELECTORS["slip_odds_display"])
        _band = check_odds_band(combined, min_odds, max_odds)
        if _band is not None:
            stage, reason = _band
            logger.warning(reason)
            return _result(
                success=False, stage=stage, message=reason,
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_odds=combined, slip_count=added,
            )

        # Check 6: click Place Bet, wait for confirmation + receipt.
        if not await cli.click_first(SELECTORS["place_bet_btn"]):
            return _result(
                success=False, stage="place_btn_not_found",
                message="Place-bet button not visible / disabled.",
                skipped_selections=skipped,
                screenshot_b64=(await cli.screenshot()) or "",
                slip_odds=combined, slip_count=added,
            )
        confirmation = await cli.text_first(SELECTORS["bet_confirmation"])
        receipt      = await cli.text_first(SELECTORS["bet_receipt_id"])
        shot         = await cli.screenshot()
        if not confirmation:
            return _result(
                success=False, stage="placement_not_confirmed",
                message="No placement confirmation surfaced on the page.",
                skipped_selections=skipped,
                screenshot_b64=shot or "",
                slip_odds=combined, slip_count=added,
            )
        return _result(
            success=True, stage="placed",
            bet_id=receipt, screenshot_b64=shot or "",
            skipped_selections=skipped,
            slip_odds=combined, slip_count=added,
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
