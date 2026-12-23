"""Bridge mode for the NDAKUBET Local Companion.

Extension-first architecture (critical requirement from the user):

  [User's real, signed-in Chrome  — authentication authority]
                ▲
                │  chrome.scripting / chrome.tabs
   [NDAKUBET Chrome Extension (MV3)]
                ▲
                │  chrome.runtime.connectNative (stdio, len-prefixed JSON)
                ▼
     [Native Messaging Host program]
                ▲
                │  loopback TCP line-delimited JSON (127.0.0.1 :<random>)
                ▼
     [NDAKUBET Local Companion — THIS MODULE]
                ▲
                │  outbound wss   (authenticated with pairing token)
                ▼
     [NDAKUBET Server]

Key properties:

  * The authentication authority is the user's *existing* Chrome
    session.  This module never launches a second browser, never
    opens a profile directory, never reads cookies or sessionStorage.
    All we do is relay bridge COMMAND frames (navigate / exec /
    screenshot / verification) between the extension and the server.

  * The companion-side TCP socket binds to 127.0.0.1 with a short
    pre-shared token written to ``.bridge-endpoint`` next to the
    companion script.  The host reads that file to connect; nothing
    about this path is reachable from outside the user's machine.

  * Verification (Cloudflare / CAPTCHA / MFA / OTP) is detected by
    the extension's content script, PAUSES automation, and surfaces
    on the Account page.  The companion's job is only to relay the
    pause/resume signals — it never clears a challenge itself.

  * Chrome enforces the Native Messaging Host's ``allowed_origins``
    list, so only the one extension id the user installed can speak
    to the host.  The companion also validates the pre-shared token
    in the first frame, so even a local process that somehow guessed
    the port cannot hijack the socket.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import secrets
import socket
import time
from typing import Optional

import websockets

logger = logging.getLogger("ndakubet-companion.bridge")

HERE = pathlib.Path(__file__).resolve().parent
ENDPOINT_FILE = HERE / ".bridge-endpoint"
RECONNECT_BACKOFF_SEC = 2          # first retry delay (kept for compatibility)
RECONNECT_BACKOFF_MIN_SEC = 2
RECONNECT_BACKOFF_MAX_SEC = 30
RECONNECT_RESET_AFTER_SEC = 60     # a link that lived longer resets backoff
WS_PING_INTERVAL_SEC = 25
WS_PING_TIMEOUT_SEC = 60           # tolerate a short server stall

# Mirror the limit imposed by Chrome's native messaging transport so
# a misbehaving extension cannot flood this process with large frames.
MAX_FRAME_BYTES = 1 << 20


# ─── Bridge → Server authentication (reuses the companion WS) ────
async def _ws_connect(server: str, pair_code: Optional[str], token: Optional[str]):
    wss = server.replace("http://", "ws://").replace("https://", "wss://").rstrip("/")
    url = f"{wss}/api/companion/ws"
    # 2026-12-19 — The app-level {__companion: ping/pong} heartbeat
    # (HEARTBEAT_SEC/STALE_SEC on the server) already proves liveness.
    # Leaving the websockets library's own transport-level ping on too
    # meant that when host_sender() blocked briefly on a slow/absent
    # native-host write, the library could miss acking its own PING
    # within WS_PING_TIMEOUT_SEC and tear the link down itself
    # (logged here as "ws stream ended: ..."), even though the app
    # heartbeat was still healthy. Disabling it matches ndakubet_companion.py
    # window mode, which never hit this failure.
    ws = await websockets.connect(url, max_size=None, ping_interval=None)
    # Server expects the first message to carry ``__companion:"auth"``.
    hello: dict = {"__companion": "auth", "mode": "bridge"}
    if token:     hello["token"]     = token
    if pair_code: hello["pair_code"] = pair_code
    await ws.send(json.dumps(hello))
    first = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
    if first.get("ok") is not True:
        raise SystemExit(f"Pairing refused: {first.get('error') or first}")
    issued = first.get("token")
    if issued and issued != token:
        try:
            (HERE / ".companion_token").write_text(issued, encoding="utf-8")
            os.chmod(HERE / ".companion_token", 0o600)
        except Exception:
            pass
        logger.info("Companion paired — token saved locally.")
    return ws


# ─── Local TCP endpoint for the Native Messaging Host ────────────
def _read_saved_token() -> Optional[str]:
    try:
        t = (HERE / ".companion_token").read_text(encoding="utf-8").strip()
        return t or None
    except Exception:
        return None


def _publish_endpoint(port: int, token: str) -> None:
    data = {"host": "127.0.0.1", "port": port, "token": token}
    ENDPOINT_FILE.write_text(json.dumps(data), encoding="utf-8")
    try:
        os.chmod(ENDPOINT_FILE, 0o600)
    except Exception:
        pass


def _unpublish_endpoint() -> None:
    try:
        ENDPOINT_FILE.unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass


async def _recv_line(reader: asyncio.StreamReader) -> Optional[dict]:
    raw = await reader.readuntil(b"\n")
    if not raw or len(raw) > MAX_FRAME_BYTES:
        return None
    try:
        return json.loads(raw.decode("utf-8").strip() or "null")
    except Exception:
        return None


async def _send_line(writer: asyncio.StreamWriter, obj: dict) -> None:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(raw) > MAX_FRAME_BYTES:
        return
    writer.write(raw)
    await writer.drain()


async def run_bridge(server: str, pair_code: Optional[str], token: Optional[str]) -> None:
    """Main entry point for `--bridge` mode."""
    ws_token = secrets.token_hex(16)

    # Shared state so both pumps (host→ws, ws→host) can see the current
    # peer connection and gracefully drop in-flight frames when it
    # disconnects.
    host_writer: Optional[asyncio.StreamWriter] = None
    host_lock = asyncio.Lock()
    host_write_lock = asyncio.Lock()
    roundtrip_pending: dict = {}   # request_id -> monotonic start

    async def to_host(w: asyncio.StreamWriter, msg: dict) -> None:
        async with host_write_lock:
            await _send_line(w, msg)

    async def start_roundtrip(w: asyncio.StreamWriter) -> None:
        rid = "rt-" + secrets.token_hex(6)
        roundtrip_pending[rid] = time.monotonic()
        logger.info("Round trip test → native host request_id=%s", rid)
        await to_host(w, {"type": "bridge.roundtrip", "request_id": rid})

    async def handle_host(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        nonlocal host_writer
        peer = writer.get_extra_info("peername")
        logger.info("native host connected from %s", peer)
        # First frame must be {"type":"bridge.hello","token":<ws_token>}
        first = await _recv_line(reader)
        if not first or first.get("type") != "bridge.hello" or first.get("token") != ws_token:
            logger.warning("native host handshake failed, closing")
            writer.close()
            try: await writer.wait_closed()
            except Exception: pass
            return
        async with host_lock:
            if host_writer is not None:
                # Only one active host at a time: close the previous.
                try: host_writer.close()
                except Exception: pass
            host_writer = writer
        try:
            while True:
                frame = await _recv_line(reader)
                if frame is None:
                    break
                ftype, rid = frame.get("type"), frame.get("request_id")
                # Local self-test reply: confirm to the extension, never forward.
                if ftype == "bridge.roundtrip.result":
                    started = roundtrip_pending.pop(rid, None)
                    if started is None:
                        logger.info("Stale round trip reply request_id=%s", rid)
                        continue
                    logger.info("Round trip OK request_id=%s (%.0f ms)",
                                rid, (time.monotonic() - started) * 1000)
                    await to_host(writer, {"type": "bridge.roundtrip.ok", "request_id": rid})
                    continue
                if rid is not None:
                    logger.info("← native host reply %s request_id=%s", ftype, rid)
                if ftype == "bridge.tab.attached":
                    await start_roundtrip(writer)
                # Forward native-host → server.  We do NOT interpret
                # payloads — only the server gets to decide what to
                # do with `bridge.*` events (pause, resume, result).
                await ws_out.put(frame)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            pass
        finally:
            async with host_lock:
                if host_writer is writer:
                    host_writer = None
            logger.info("native host disconnected")
            try: writer.close()
            except Exception: pass

    # Each pump puts outgoing frames on an asyncio.Queue so the other
    # side can drain it without blocking reads.
    ws_out: asyncio.Queue  = asyncio.Queue(maxsize=256)
    host_out: asyncio.Queue = asyncio.Queue(maxsize=256)

    # Bind to 127.0.0.1 with Chrome-chosen-equivalent: let the OS
    # pick a free high port and record it.
    # limit=MAX_FRAME_BYTES: readuntil must accept frames up to 1 MiB
    # (screenshots); the 64 KiB default raised LimitOverrunError.
    server_obj = await asyncio.start_server(
        handle_host, host="127.0.0.1", port=0, limit=MAX_FRAME_BYTES,
    )
    sockname = next(iter(server_obj.sockets)).getsockname()
    port = sockname[1]
    _publish_endpoint(port, ws_token)
    logger.info("Bridge listening on 127.0.0.1:%s (token in %s)", port, ENDPOINT_FILE)

    async def ws_sender(ws):
        while True:
            msg = await ws_out.get()
            try:
                await ws.send(json.dumps(msg, separators=(",", ":")))
            except Exception as e:
                logger.warning("ws send failed: %s", e)
                return

    async def ws_receiver(ws):
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                # Keep-alive: the server pings every ~30s to refresh
                # ``last_seen_at``.  Answer here and do NOT forward to
                # the native host — pings have no browser-side work.
                if isinstance(msg, dict) and msg.get("__companion") == "ping":
                    try:
                        await ws.send(json.dumps({"__companion": "pong"}))
                    except Exception as e:
                        logger.info("ws pong send failed: %s", e)
                    continue
                await host_out.put(msg)
        except Exception as e:
            logger.info("ws stream ended: %s", e)

    async def host_sender():
        while True:
            msg = await host_out.get()
            async with host_lock:
                w = host_writer
            if w is None:
                # No native host connected — drop this frame; the
                # server already knows the bridge is "waiting" and
                # will resend once we come back.
                logger.info("dropped (no host attached): %s", msg.get("type"))
                continue
            try:
                await to_host(w, msg)
                logger.info("→ native host %s request_id=%s",
                            msg.get("type"), msg.get("request_id"))
            except Exception as e:
                logger.warning("host send failed: %s", e)

    backoff = RECONNECT_BACKOFF_MIN_SEC
    try:
        while True:
            connected_at = None
            try:
                ws = await _ws_connect(server, pair_code, token)
                connected_at = time.monotonic()
                logger.info("Companion ONLINE in bridge mode.")
                # A pairing code is single-use.  Once the server has
                # issued a token (saved by _ws_connect), every later
                # attempt must re-authenticate with that token.
                saved = _read_saved_token()
                if saved:
                    token, pair_code = saved, None
                tasks = [
                    asyncio.create_task(ws_sender(ws)),
                    asyncio.create_task(ws_receiver(ws)),
                    asyncio.create_task(host_sender()),
                ]
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED,
                )
                for t in pending: t.cancel()
                try: await ws.close()
                except Exception: pass
                lived = time.monotonic() - connected_at
                logger.info("Link closed after %.1fs, will reconnect.", lived)
            except SystemExit:
                raise
            except Exception as e:
                lived = (time.monotonic() - connected_at) if connected_at else 0.0
                logger.warning("Link down after %.1fs (%s); retrying in %ss …",
                               lived, e, backoff)
            if lived > RECONNECT_RESET_AFTER_SEC:
                backoff = RECONNECT_BACKOFF_MIN_SEC
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, RECONNECT_BACKOFF_MAX_SEC)
    finally:
        _unpublish_endpoint()
        server_obj.close()
        try: await server_obj.wait_closed()
        except Exception: pass
