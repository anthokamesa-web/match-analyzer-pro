"""NdakuBet Local Companion.

Opens a normal, visible Chrome window on YOUR computer, under YOUR
own Chrome profile, using YOUR own internet connection, and tunnels
Chrome's remote-debugging WebSocket back to the NdakuBet server
over an outbound wss connection.

Why a companion?
----------------
Betway's Cloudflare Turnstile ("Verify you are human") can only be
solved by a human on a persistent profile.  The shared remote
browser used by the app runs in a data-center IP that Turnstile
can and does reject.  With this companion the app's existing
Playwright code drives YOUR Chrome, from YOUR address, using the
session YOU authenticated — no credentials ever leave your machine,
no port on your computer is opened to the internet.

How the link is made
--------------------
1. You log in to NdakuBet, open /account > Betway > Companion and
   click "Create pairing code".  The server shows a 6-character
   code valid for 5 minutes.
2. You start this script: ``python ndakubet_companion.py``.
3. It prompts you for the pairing code.  It then opens a wss
   connection OUT TO the NdakuBet server, trades the code for a
   long-lived companion token, and starts the CDP tunnel.
4. The server stores the token encrypted so you don't have to
   re-pair every day.  To stop the companion, Ctrl-C it; to
   revoke, click "Unpair companion" on the account page.

What this program NEVER does
----------------------------
* Open an inbound port on your computer.
* Expose Chrome's --remote-debugging-port to the public internet.
* Save your Betway cookies / username / password anywhere outside
  the local Chrome profile.
* Auto-click or auto-solve the Cloudflare human-check.  Turnstile
  is YOUR job, always.
* Spoof TLS fingerprints, hide ``navigator.webdriver``, strip
  automation indicators, or bypass any security control.  Chrome
  announces itself as automated — that's correct and intentional.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import sys
from typing import Optional

try:
    import websockets
    from playwright.async_api import async_playwright
except ImportError as e:
    print("Missing dependency:", e, file=sys.stderr)
    print("Install with: pip install websockets playwright && playwright install chromium",
          file=sys.stderr)
    sys.exit(2)

logger = logging.getLogger("ndakubet-companion")

HERE = pathlib.Path(__file__).resolve().parent
DEFAULT_PROFILE_DIR = HERE / ".chrome_profile"
TOKEN_FILE = HERE / ".companion_token"

# User's app host; override with --server.
DEFAULT_SERVER = os.environ.get(
    "NDAKUBET_SERVER", "https://ndakubet.emergent.host",
)

HEARTBEAT_INTERVAL_SEC = 20
RECONNECT_BACKOFF_SEC = 5


# 2026-12-17 — Playwright ships its Chromium with a long list of CI-
# flavoured default flags that visibly change Chrome's network stack
# (disable-background-networking, disable-features=..., metrics,
# client-side-phishing-detection, …).  We strip the ones that tamper
# with TLS / HTTP / client-hints or that silence legitimate security
# features, so the companion behaves like a user's real Chrome from
# the target site's point of view.  We intentionally LEAVE IN
# ``--enable-automation`` (the legitimate automation indicator).
_PLAYWRIGHT_DEFAULTS_TO_DROP = [
    # Spoofs navigator.webdriver → the one thing we must never hide.
    "--disable-blink-features=AutomationControlled",
    # Breaks CRLSets / NEL / Reporting / component updates — all
    # legitimate pieces of Chrome's network stack.
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-client-side-phishing-detection",
    "--disable-sync",
    # Chrome's default feature list carries legitimate protocol
    # negotiation knobs (AcceptCHFrame, PaintHolding, HttpsUpgrades,
    # PrivacySandboxSettings4 …).  Playwright's blanket "disable
    # all of these" changes the TLS/HTTP posture the target site
    # sees, so we let Chrome use its own defaults instead.
    "--disable-features=ImprovedCookieControls,LazyFrameLoading,GlobalMediaControls,"
    "DestroyProfileOnBrowserClose,MediaRouter,DialMediaRouteProvider,AcceptCHFrame,"
    "AutoExpandDetailsElement,CertificateTransparencyComponentUpdater,"
    "AvoidUnnecessaryBeforeUnloadCheckSync,Translate,HttpsUpgrades,PaintHolding,"
    "PrivacySandboxSettings4",
    # Metrics / phishing / IPC / renderer-backgrounding: CI
    # conveniences that reduce Chrome's normal posture.
    "--metrics-recording-only",
    "--disable-ipc-flooding-protection",
    "--disable-renderer-backgrounding",
    "--disable-hang-monitor",
    "--disable-popup-blocking",
    "--disable-breakpad",
]


def _save_token(token: str) -> None:
    try:
        TOKEN_FILE.write_text(token, encoding="utf-8")
        try:
            os.chmod(TOKEN_FILE, 0o600)
        except Exception:
            pass
    except Exception as e:
        logger.warning("Could not save token locally: %s", e)


def _load_token() -> Optional[str]:
    if TOKEN_FILE.exists():
        try:
            return TOKEN_FILE.read_text(encoding="utf-8").strip() or None
        except Exception:
            return None
    return None


async def _launch_chrome(profile_dir: pathlib.Path, headless: bool = False):
    """Open a visible Chrome with CDP enabled on a random local port.

    Ordering of preference (highest = best TLS/HTTP compatibility with
    the target site, which is the whole point of the companion):

      1. ``channel="chrome"`` — the user's installed Google Chrome.
         Real Chrome binary, real Chrome TLS fingerprint, real
         Chrome client-hints, real auto-updated stack.
      2. ``channel="chrome-beta"`` — same posture, newer version.
      3. Playwright's bundled Chromium — last resort.  Still a genuine
         Chromium build, but its TLS fingerprint may differ slightly
         from the target site's expectations; we warn the user.

    No automation indicator is hidden; ``navigator.webdriver`` stays
    truthful and the "Chrome is being controlled by automated test
    software" infobar is left intact.  The remote-debugging port is
    bound to 127.0.0.1 so the outside world cannot reach it.
    """
    pw = await async_playwright().start()
    launch_kwargs = dict(
        user_data_dir=str(profile_dir),
        headless=headless,
        args=[
            # Chrome picks a free port and writes it to
            # DevToolsActivePort in the profile dir.  Loopback only.
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
        ],
        ignore_default_args=list(_PLAYWRIGHT_DEFAULTS_TO_DROP),
        viewport=None,
    )
    context = None
    last_err: Optional[Exception] = None
    for channel in ("chrome", "chrome-beta", None):
        try:
            if channel:
                context = await pw.chromium.launch_persistent_context(
                    channel=channel, **launch_kwargs
                )
                logger.info(
                    "Launched Google Chrome (channel=%s) — using the user's "
                    "real Chrome network stack for TLS and HTTP.",
                    channel,
                )
            else:
                context = await pw.chromium.launch_persistent_context(**launch_kwargs)
                logger.warning(
                    "Google Chrome not found — falling back to Playwright's "
                    "bundled Chromium.  For best compatibility with Betway, "
                    "install Chrome from https://www.google.com/chrome/ and "
                    "restart the companion."
                )
            break
        except Exception as e:  # pragma: no cover — channel availability
            last_err = e
            logger.info("Chrome channel %r unavailable: %s", channel, e)
            continue
    if context is None:
        raise RuntimeError(f"Could not launch any Chrome variant: {last_err}")
    # Read the port Chrome chose so we can connect its CDP WS.
    port_file = profile_dir / "DevToolsActivePort"
    for _ in range(40):   # ~8 s
        if port_file.exists():
            break
        await asyncio.sleep(0.2)
    if not port_file.exists():
        raise RuntimeError("Chrome did not expose a remote-debugging port")
    port = int(port_file.read_text().splitlines()[0])
    logger.info("Chrome is up on 127.0.0.1:%s with profile %s", port, profile_dir)
    # Fetch the browser-level CDP WebSocket URL.
    import urllib.request
    data = urllib.request.urlopen(
        f"http://127.0.0.1:{port}/json/version", timeout=5
    ).read()
    cdp_ws = json.loads(data)["webSocketDebuggerUrl"]
    return pw, context, cdp_ws, port


async def _chrome_ws_url(port: int) -> str:
    import urllib.request
    data = await asyncio.to_thread(
        lambda: urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/version", timeout=5
        ).read()
    )
    return json.loads(data)["webSocketDebuggerUrl"]


async def _scan_for_verification(context) -> dict:
    """Detection-only sweep for Cloudflare / Turnstile human-checks.

    Walks the companion context's currently open Betway pages and
    reports whether any of them is showing a bot-protection or
    human-verification challenge right now.  Pure read-only DOM
    inspection — no click, no focus, no form submit, no cookie read,
    no script injection beyond ``page.evaluate`` reading
    ``document.title`` and known Turnstile selectors.

    Returns ``{"challenge": bool, "signals": [...], "url": "..."}`` so
    the server can propagate the signal to the Account page and
    pause Autopilot until the user clears the check themselves.
    """
    signals: list[str] = []
    url = ""
    for page in list(context.pages):
        try:
            u = page.url or ""
            if not u.startswith("http"):
                continue
            # Only inspect Betway tabs — the companion must not snoop
            # on the user's other open sites.
            if "betway" not in u.lower():
                continue
            url = u
            found = await page.evaluate(
                """() => {
                    const out = [];
                    const sel = [
                        'iframe[src*="challenges.cloudflare.com"]',
                        'div.cf-turnstile',
                        'input[name="cf-turnstile-response"]',
                        '#challenge-running',
                        '#challenge-form',
                        '#cf-challenge-running',
                    ];
                    for (const s of sel) {
                        if (document.querySelector(s)) out.push(s);
                    }
                    const t = (document.title || '').toLowerCase();
                    if (t.includes('verify') || t.includes('just a moment')
                        || t.includes('attention required')) {
                        out.push('title:' + t);
                    }
                    return out;
                }"""
            )
            if found:
                signals.extend(found)
                break
        except Exception:
            # A navigating / crashed page is not a reason to crash
            # the scan — we just skip it.
            continue
    return {"challenge": bool(signals), "signals": signals, "url": url}


async def _serve(app_ws, port: int, context) -> None:
    """Serve one authenticated link to the app.

    For every Betway task the server sends ``cdp_open``: we open a
    FRESH local Chrome CDP connection and relay frames both ways, then
    close it on ``cdp_close``.  Nothing from one task can leak into
    the next.  Nothing of the CDP payload is logged or interpreted.
    """
    chrome_ws = None
    pump = None

    async def close_chrome() -> None:
        nonlocal chrome_ws, pump
        if pump is not None:
            pump.cancel()
            pump = None
        if chrome_ws is not None:
            try:
                await chrome_ws.close()
            except Exception:
                pass
            chrome_ws = None

    async def chrome_to_app(ws) -> None:
        try:
            async for msg in ws:
                await app_ws.send(msg)
        except Exception:
            pass

    try:
        async for msg in app_ws:
            if isinstance(msg, str) and msg.startswith('{"__companion"'):
                try:
                    env = json.loads(msg)
                except Exception:
                    env = {}
                kind = env.get("__companion")
                if kind == "ping":
                    await app_ws.send(json.dumps({"__companion": "pong"}))
                elif kind == "verify_scan":
                    # Detection-only sweep of open Betway tabs.  No
                    # click, no solve, no tampering — we tell the
                    # server what the user currently sees so Autopilot
                    # can pause until the human clears the check.
                    result = await _scan_for_verification(context)
                    await app_ws.send(json.dumps({
                        "__companion": "verify_result",
                        "request_id": env.get("request_id"),
                        **result,
                    }))
                elif kind == "cdp_open":
                    await close_chrome()
                    chrome_ws = await websockets.connect(
                        await _chrome_ws_url(port),
                        max_size=None, ping_interval=None,
                    )
                    pump = asyncio.create_task(chrome_to_app(chrome_ws))
                    logger.info("Betway task started.")
                elif kind == "cdp_close":
                    await close_chrome()
                    logger.info("Betway task finished.")
                continue
            if chrome_ws is not None:
                await chrome_ws.send(msg)
    finally:
        await close_chrome()


async def _connect_and_run(
    server: str, pair_code: Optional[str], token: Optional[str],
    profile_dir: pathlib.Path, headless: bool = False,
) -> None:
    """Spin Chrome up, pair/authenticate, keep the link running."""
    # Fail fast on obviously-wrong server strings so the user sees
    # the mistake before Chrome even launches.
    if not server.startswith(("http://", "https://")):
        raise SystemExit(f"--server must be an http(s) URL, got {server!r}")
    ws_server = server.replace("http://", "ws://").replace("https://", "wss://")
    pw, context, _chrome_cdp, port = await _launch_chrome(profile_dir, headless=headless)

    try:
        while True:
            # Codes and tokens go in the first message, never in the URL.
            url = f"{ws_server}/api/companion/ws"
            logger.info("Connecting to %s …", url)
            try:
                async with websockets.connect(
                    url, max_size=None, ping_interval=HEARTBEAT_INTERVAL_SEC,
                    open_timeout=15,
                ) as app_ws:
                    auth = {"__companion": "auth"}
                    if token:
                        auth["token"] = token
                    else:
                        auth["pair_code"] = pair_code
                    await app_ws.send(json.dumps(auth))
                    hello = json.loads(
                        await asyncio.wait_for(app_ws.recv(), timeout=20)
                    )
                    if hello.get("ok") is not True:
                        raise SystemExit(
                            f"Pairing refused: {hello.get('error') or hello}"
                        )
                    issued = hello.get("token")
                    if issued and issued != token:
                        token = issued
                        _save_token(token)
                        pair_code = None
                        logger.info("Companion paired — token saved locally.")
                    logger.info(
                        "Companion ONLINE. Sign in to Betway in the Chrome "
                        "window if you haven't yet."
                    )
                    await _serve(app_ws, port, context)
                    logger.info("Link closed, will reconnect.")
            except SystemExit:
                raise
            except Exception as e:
                logger.warning("Link down (%s); retrying in %ss …",
                               e, RECONNECT_BACKOFF_SEC)
            await asyncio.sleep(RECONNECT_BACKOFF_SEC)
    finally:
        try:
            await context.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


def _cli() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    ap = argparse.ArgumentParser(description="NdakuBet Local Companion")
    ap.add_argument("--server", default=DEFAULT_SERVER,
                     help="NdakuBet server URL (default: %(default)s)")
    ap.add_argument("--profile-dir", default=str(DEFAULT_PROFILE_DIR),
                     help="Chrome profile directory (Playwright mode only)")
    ap.add_argument("--pair-code",
                     help="One-time pairing code from /account; skip if already paired.")
    ap.add_argument("--bridge", action="store_true",
                     help=("Extension-first mode: do NOT launch a second Chrome.  "
                           "Listen on 127.0.0.1 for the NDAKUBET Chrome Extension's "
                           "native messaging host; reuse the user's existing, "
                           "already-signed-in Chrome tab.  See companion/extension/."))
    ap.add_argument("--headless", action="store_true",
                     help=argparse.SUPPRESS)  # automated tests only
    args = ap.parse_args()
    pair_code = args.pair_code
    # A fresh pairing code always wins over an old saved token.
    token = None if pair_code else _load_token()
    if not token and not pair_code:
        pair_code = input(
            "Paste the 6-character pairing code from /account: "
        ).strip().upper()
        if not pair_code:
            raise SystemExit("No pairing code given; aborting.")
    if args.bridge:
        # Delayed import — only needed in bridge mode.
        from bridge_mode import run_bridge
        try:
            asyncio.run(run_bridge(args.server, pair_code, token))
        except KeyboardInterrupt:
            print("\nBye.")
        return
    profile_dir = pathlib.Path(args.profile_dir).resolve()
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        asyncio.run(
            _connect_and_run(args.server, pair_code, token, profile_dir,
                             headless=args.headless)
        )
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    _cli()
