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
#
#   * stdout is Chrome's message pipe and carries ONLY framed
#     messages (4-byte native-order length + UTF-8 JSON).  All logging
#     goes to ``.bridge-host.log`` in the companion folder.
from __future__ import annotations

import json
import os
import pathlib
import socket
import struct
import sys
import threading
import time
from typing import BinaryIO, Optional

MAX_FRAME = 1 << 20        # 1 MiB — matches Chrome's native messaging limit
HEADER = struct.Struct("=I")   # Chrome: 32-bit length in native byte order
ENDPOINT_FILE = pathlib.Path(
    os.environ.get("NDAKUBET_BRIDGE_ENDPOINT")
    or pathlib.Path(__file__).resolve().parent.parent / ".bridge-endpoint"
)
LOG_FILE = pathlib.Path(
    os.environ.get("NDAKUBET_BRIDGE_LOG")
    or pathlib.Path(__file__).resolve().parent.parent / ".bridge-host.log"
)

_WRITE_LOCK = threading.Lock()


def _log(ev: str, **fields) -> None:
    """Append-only audit line.  No message contents, only type + size."""
    try:
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "ev": ev, **fields}
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(line, separators=(",", ":")) + "\n")
    except Exception:
        pass   # logging must never crash the host


def set_binary_mode(stdin=None, stdout=None) -> None:
    """Windows: stop the C runtime turning \\n into \\r\\n on the pipes."""
    if sys.platform != "win32":
        return
    import msvcrt   # type: ignore
    o_binary = getattr(os, "O_BINARY", 0x8000)
    for s in (stdin or sys.stdin, stdout or sys.stdout):
        msvcrt.setmode(s.fileno(), o_binary)


# ─── Native-messaging stdio framing ───────────────────────────────
def encode_frame(obj: dict) -> Optional[bytes]:
    raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_FRAME:
        return None
    return HEADER.pack(len(raw)) + raw


def read_frame(stream: BinaryIO) -> Optional[dict]:
    hdr = stream.read(4)
    if len(hdr) != 4:
        return None
    (n,) = HEADER.unpack(hdr)
    if n > MAX_FRAME:
        _log("oversize_in", size=n)
        return None
    raw = stream.read(n)
    if len(raw) != n:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        _log("bad_json_in")
        return None


def write_frame(stream: BinaryIO, obj: dict) -> bool:
    data = encode_frame(obj)
    if data is None:
        _log("oversize_out")
        return False
    with _WRITE_LOCK:
        stream.write(data)
        stream.flush()
    return True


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


def _companion_to_chrome(sk: socket.socket, out: BinaryIO) -> None:
    try:
        for msg in _recv_lines(sk):
            _log("in_from_companion", type=msg.get("type", "?"), request_id=msg.get("request_id"))
            write_frame(out, msg)
    except Exception as e:
        _log("companion_reader_err", err=str(e))


def main() -> int:
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    set_binary_mode()
    # Stray prints / tracebacks go to the log, never Chrome's pipe.
    try:
        sys.stdout = sys.stderr = LOG_FILE.open("a", encoding="utf-8", buffering=1)
    except Exception:
        sys.stdout = open(os.devnull, "w")
    _log("host_start", pid=os.getpid(), platform=sys.platform)
    try:
        sk = _open_companion()
    except FileNotFoundError:
        # Companion isn't running — tell Chrome, then exit so it
        # retries on the next ``connectNative`` call.
        write_frame(stdout, {"type": "bridge.host.error", "code": "companion_not_running"})
        _log("companion_not_running")
        return 0
    except Exception as e:
        write_frame(stdout, {"type": "bridge.host.error", "code": "companion_unreachable", "detail": str(e)})
        _log("companion_err", err=str(e))
        return 0

    t = threading.Thread(target=_companion_to_chrome, args=(sk, stdout), daemon=True)
    t.start()

    try:
        while True:
            frame = read_frame(stdin)
            if frame is None:
                break
            _log("out_to_companion", type=frame.get("type", "?"), request_id=frame.get("request_id"))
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
