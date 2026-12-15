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

    ``launch_persistent_context`` is used so cookies, localStorage
    and the sign-in survive restarts — the whole point of the
    companion.  The remote-debugging port is bound to 127.0.0.1
    (loopback), so the outside world cannot reach it; only this
    companion process tunnels frames in and out.
    """
    pw = await async_playwright().start()
    # ``--remote-debugging-port=0`` → Chrome picks a free port and
    # writes it to DevToolsActivePort in the profile dir.  Bound to
    # localhost by default in Chromium, so the port is not public.
    context = await pw.chromium.launch_persistent_context(
        str(profile_dir),
        headless=headless,
        args=[
            "--remote-debugging-port=0",
            "--remote-debugging-address=127.0.0.1",
        ],
        viewport=None,
    )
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


async def _serve(app_ws, port: int) -> None:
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
                    await _serve(app_ws, port)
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
                     help="Chrome profile directory")
    ap.add_argument("--pair-code",
                     help="One-time pairing code from /account; skip if already paired.")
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
