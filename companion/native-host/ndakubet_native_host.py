#!/usr/bin/env python3
# NDAKUBET Native Messaging Host.
#
# Role: Chrome launches this process when the NDAKUBET bridge extension
# calls ``chrome.runtime.connectNative("com.ndakubet.companion")``.
# We read the extension's length-prefixed JSON on stdin and relay to
# the local NDAKUBET Companion over 127.0.0.1 TCP (loopback, random
# port, short-lived token).  Nothing of the content is logged; only
# open / close / command type is written to an audit log.
#
# Architectural invariants:
#
#   * No cookies, sessionStorage or auth tokens pass through here.
#     This host only shuttles bridge COMMAND frames (navigate, exec,
#     screenshot, verification signals).  The Betway session stays
#     inside Chrome at all times.
#
#   * TCP bind is 127.0.0.1 only (the Companion writes a one-shot
#     token + port into ``.bridge-endpoint`` next to the Companion
#     script; this host reads it).  We never dial the public internet
#     from here.
#
#   * Chrome enforces the ``allowed_origins`` list in the host
#     manifest, so a different extension cannot steal this channel.
#
#   * We ignore any frame larger than 1 MiB — Chrome's own limit is
#     1 MiB per message; we match it to fail closed.
from __future__ import annotations

import json
import os
import pathlib
import socket
import struct
import sys
import threading
import time
from typing import Optional

MAX_FRAME = 1 << 20        # 1 MiB — matches Chrome's native messaging limit
ENDPOINT_FILE = pathlib.Path(
    os.environ.get("NDAKUBET_BRIDGE_ENDPOINT")
    or pathlib.Path(__file__).resolve().parent.parent / ".bridge-endpoint"
)
LOG_FILE = pathlib.Path(
    os.environ.get("NDAKUBET_BRIDGE_LOG")
    or pathlib.Path(__file__).resolve().parent.parent / ".bridge-host.log"
)


def _log(ev: str, **fields) -> None:
    """Append-only audit line.  No message contents, only type + size."""
    try:
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ev": ev, **fields}
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, separators=(",", ":")) + "\n")
    except Exception:
        pass   # logging must never crash the host


# ─── Native-messaging stdio framing ───────────────────────────────
def _read_frame() -> Optional[dict]:
    hdr = sys.stdin.buffer.read(4)
    if len(hdr) != 4:
        return None
    (n,) = struct.unpack("<I", hdr)
    if n > MAX_FRAME:
        _log("oversize_in", size=n)
        return None
    raw = sys.stdin.buffer.read(n)
    if len(raw) != n:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        _log("bad_json_in")
        return None


def _write_frame(obj: dict) -> None:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_FRAME:
        _log("oversize_out", size=len(raw))
        return
    sys.stdout.buffer.write(struct.pack("<I", len(raw)))
    sys.stdout.buffer.write(raw)
    sys.stdout.buffer.flush()


# ─── TCP line-delimited framing to the Companion ─────────────────
def _read_endpoint() -> tuple[str, int, str]:
    data = json.loads(ENDPOINT_FILE.read_text(encoding="utf-8"))
    return data["host"], int(data["port"]), str(data["token"])


def _open_companion() -> socket.socket:
    host, port, token = _read_endpoint()
    sk = socket.create_connection((host, port), timeout=5)
    sk.settimeout(None)
    # Hand the companion our token so an unrelated local process
    # cannot hijack the channel.
    sk.sendall((json.dumps({"type": "bridge.hello", "token": token}) + "\n").encode("utf-8"))
    return sk


def _recv_lines(sk: socket.socket):
    buf = b""
    while True:
        chunk = sk.recv(65536)
        if not chunk:
            return
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if not line.strip():
                continue
            try:
                yield json.loads(line.decode("utf-8"))
            except Exception:
                _log("bad_json_from_companion")


def _companion_to_chrome(sk: socket.socket) -> None:
    try:
        for msg in _recv_lines(sk):
            _log("in_from_companion", type=msg.get("type", "?"))
            _write_frame(msg)
    except Exception as e:
        _log("companion_reader_err", err=str(e))


def main() -> int:
    _log("host_start", pid=os.getpid())
    try:
        sk = _open_companion()
    except FileNotFoundError:
        # Companion isn't running — tell Chrome, then exit so it
        # retries on the next ``connectNative`` call.
        _write_frame({"type": "bridge.host.error", "code": "companion_not_running"})
        _log("companion_not_running")
        return 0
    except Exception as e:
        _write_frame({"type": "bridge.host.error", "code": "companion_unreachable", "detail": str(e)})
        _log("companion_err", err=str(e))
        return 0

    t = threading.Thread(target=_companion_to_chrome, args=(sk,), daemon=True)
    t.start()

    try:
        while True:
            frame = _read_frame()
            if frame is None:
                break
            _log("out_to_companion", type=frame.get("type", "?"))
            try:
                sk.sendall((json.dumps(frame, separators=(",", ":")) + "\n").encode("utf-8"))
            except Exception as e:
                _log("send_err", err=str(e))
                break
    finally:
        try: sk.close()
        except Exception: pass
        _log("host_stop")
    return 0


if __name__ == "__main__":
    sys.exit(main())
