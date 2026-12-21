"""Windows native-host fix: stdio framing, launcher, companion round trip."""
from __future__ import annotations

import asyncio
import importlib
import io
import json
import logging
import os
import pathlib
import socket
import struct
import subprocess
import sys
import threading

import pytest

COMPANION = pathlib.Path(__file__).resolve().parents[2] / "companion"
NATIVE = COMPANION / "native-host"
for p in (COMPANION, NATIVE):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

host = importlib.import_module("ndakubet_native_host")
installer = importlib.import_module("install_native_host")
bridge_mode = importlib.import_module("bridge_mode")


class CountingStream(io.BytesIO):
    flushes = 0

    def flush(self):
        self.flushes += 1
        super().flush()


@pytest.fixture(autouse=True)
def _host_log(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "LOG_FILE", tmp_path / "host.log")


# ─── framing ─────────────────────────────────────────────────────
def test_frame_is_native_order_length_plus_utf8_json():
    msg = {"type": "bridge.exec.result", "request_id": "r1", "result": "Équipe ✓"}
    data = host.encode_frame(msg)
    body = json.dumps(msg, separators=(",", ":")).encode("utf-8")
    assert data[:4] == struct.pack("=I", len(body))
    assert data[4:] == body
    assert host.read_frame(io.BytesIO(data)) == msg


def test_write_frame_flushes_after_every_message():
    out = CountingStream()
    for i in range(3):
        assert host.write_frame(out, {"type": "t", "i": i})
    assert out.flushes == 3
    src = io.BytesIO(out.getvalue())
    assert [host.read_frame(src)["i"] for _ in range(3)] == [0, 1, 2]
    assert host.read_frame(src) is None   # clean EOF


def test_no_newline_translation_in_frames():
    out = io.BytesIO()
    host.write_frame(out, {"text": "a\nb"})
    raw = out.getvalue()
    assert b"\r" not in raw
    assert host.read_frame(io.BytesIO(raw)) == {"text": "a\nb"}


@pytest.mark.parametrize("raw", [
    b"", b"\x05\x00", struct.pack("=I", 10) + b'{"a":1', struct.pack("=I", 3) + b"not",
])
def test_truncated_or_bad_frames_return_none(raw):
    assert host.read_frame(io.BytesIO(raw)) is None


def test_oversize_frames_rejected_both_ways():
    assert host.read_frame(io.BytesIO(struct.pack("=I", host.MAX_FRAME + 1))) is None
    out = CountingStream()
    assert host.write_frame(out, {"blob": "x" * (host.MAX_FRAME + 1)}) is False
    assert out.getvalue() == b"" and out.flushes == 0


def test_binary_mode_set_on_windows_only(monkeypatch):
    calls = []
    fake = type("M", (), {"setmode": staticmethod(lambda fd, mode: calls.append((fd, mode)))})
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    stdin = type("S", (), {"fileno": lambda self: 0})()
    stdout = type("S", (), {"fileno": lambda self: 1})()
    monkeypatch.setattr(sys, "platform", "linux")
    host.set_binary_mode(stdin, stdout)
    assert calls == []
    monkeypatch.setattr(sys, "platform", "win32")
    host.set_binary_mode(stdin, stdout)
    o_binary = getattr(os, "O_BINARY", 0x8000)
    assert calls == [(0, o_binary), (1, o_binary)]


# ─── real host process: stdout carries frames only ──────────────
def _fake_companion(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    port = srv.getsockname()[1]
    (tmp_path / "endpoint").write_text(json.dumps({"host": "127.0.0.1", "port": port, "token": "tok"}))
    seen = []

    def serve():
        conn, _ = srv.accept()
        f = conn.makefile("rb")
        seen.append(json.loads(f.readline()))            # bridge.hello
        cmd = {"type": "bridge.exec", "request_id": "r-42", "func": "x"}
        conn.sendall((json.dumps(cmd) + "\n").encode())
        seen.append(json.loads(f.readline()))            # reply from Chrome side
        conn.close()
        srv.close()

    threading.Thread(target=serve, daemon=True).start()
    return seen


def _run_host(tmp_path, stdin_bytes):
    env = {**os.environ,
           "NDAKUBET_BRIDGE_ENDPOINT": str(tmp_path / "endpoint"),
           "NDAKUBET_BRIDGE_LOG": str(tmp_path / "proc.log")}
    return subprocess.run(
        [sys.executable, "-u", str(NATIVE / "ndakubet_native_host.py")],
        input=stdin_bytes, capture_output=True, env=env, timeout=20,
    )


def test_host_process_round_trips_frames_and_keeps_stdout_clean(tmp_path):
    seen = _fake_companion(tmp_path)
    reply = {"type": "bridge.exec.result", "request_id": "r-42", "result": 7}
    # Give the companion's command time to reach stdout before EOF.
    proc = subprocess.Popen(
        [sys.executable, "-u", str(NATIVE / "ndakubet_native_host.py")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ,
             "NDAKUBET_BRIDGE_ENDPOINT": str(tmp_path / "endpoint"),
             "NDAKUBET_BRIDGE_LOG": str(tmp_path / "proc.log")},
    )
    got = host.read_frame(proc.stdout)
    assert got == {"type": "bridge.exec", "request_id": "r-42", "func": "x"}
    proc.stdin.write(host.encode_frame(reply))
    proc.stdin.flush()
    proc.stdin.close()
    rest = proc.stdout.read()
    proc.wait(timeout=10)
    assert rest == b""                       # nothing but frames on stdout
    assert seen == [{"type": "bridge.hello", "token": "tok"}, reply]
    log = (tmp_path / "proc.log").read_text()
    assert '"request_id":"r-42"' in log and "host_stop" in log


def test_host_process_reports_missing_companion_as_one_frame(tmp_path):
    res = _run_host(tmp_path, b"")
    src = io.BytesIO(res.stdout)
    assert host.read_frame(src) == {"type": "bridge.host.error", "code": "companion_not_running"}
    assert src.read() == b""


# ─── Windows installer launcher ─────────────────────────────────
def test_real_interpreter_kept_as_is():
    exe = r"C:\Users\me\AppData\Local\Python\pythoncore-3.13-64\python.exe"
    assert installer.resolve_windows_python(exe, None) == exe


def test_windowsapps_shortcut_replaced_by_newest_real_python(tmp_path):
    for d in ("pythoncore-3.9-64", "pythoncore-3.14-64", "pythoncore-3.13-64", "bin"):
        (tmp_path / "Python" / d).mkdir(parents=True)
        (tmp_path / "Python" / d / "python.exe").write_text("")
    shortcut = (r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.PythonManager_"
                r"25.0_x64__3847v3x7pw1km\python.exe")
    got = installer.resolve_windows_python(shortcut, str(tmp_path))
    assert pathlib.Path(got) == tmp_path / "Python" / "pythoncore-3.14-64" / "python.exe"


def test_windowsapps_shortcut_without_real_python_stops_clearly(tmp_path):
    shortcut = r"C:\Program Files\WindowsApps\PythonSoftwareFoundation.PythonManager_x\python.exe"
    with pytest.raises(SystemExit) as e:
        installer.resolve_windows_python(shortcut, str(tmp_path))
    assert "%LOCALAPPDATA%\\Python\\" in str(e.value)
    assert "install manager" in str(e.value)


def test_launcher_is_silent_and_unbuffered():
    bat = installer.build_windows_launcher(r"C:\Py\python.exe", r"C:\nd\ndakubet_native_host.py")
    lines = bat.split("\r\n")
    assert lines[0] == "@echo off"
    assert lines[1] == r'"C:\Py\python.exe" -u "C:\nd\ndakubet_native_host.py" %*'
    assert all(line == "" for line in lines[2:])
    assert "echo " not in bat.lower().replace("@echo off", "")


# ─── companion: round trip + request_id logging ─────────────────
class FakeWS:
    def __init__(self):
        self.sent, self.inbox = [], asyncio.Queue()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self.inbox.get()

    async def close(self):
        pass


def test_companion_round_trip_and_request_id_logs(tmp_path, monkeypatch, caplog):
    ws = FakeWS()

    async def fake_connect(*_a):
        return ws

    monkeypatch.setattr(bridge_mode, "_ws_connect", fake_connect)
    monkeypatch.setattr(bridge_mode, "_read_saved_token", lambda: None)
    monkeypatch.setattr(bridge_mode, "ENDPOINT_FILE", tmp_path / ".bridge-endpoint")
    caplog.set_level(logging.INFO, logger="ndakubet-companion.bridge")

    async def scenario():
        task = asyncio.create_task(bridge_mode.run_bridge("http://x", None, "t"))
        for _ in range(100):
            if (tmp_path / ".bridge-endpoint").exists():
                break
            await asyncio.sleep(0.02)
        ep = json.loads((tmp_path / ".bridge-endpoint").read_text())
        reader, writer = await asyncio.open_connection(ep["host"], ep["port"])

        async def send(obj):
            writer.write((json.dumps(obj) + "\n").encode())
            await writer.drain()

        async def recv():
            return json.loads(await asyncio.wait_for(reader.readline(), 5))

        await send({"type": "bridge.hello", "token": ep["token"]})
        await asyncio.sleep(0.1)
        await ws.inbox.put(json.dumps({"type": "bridge.exec", "request_id": "r-7"}))
        assert (await recv())["request_id"] == "r-7"
        await send({"type": "bridge.exec.result", "request_id": "r-7", "result": 1})

        await send({"type": "bridge.tab.attached", "tab_id": 3})
        rt = await recv()
        assert rt["type"] == "bridge.roundtrip" and rt["request_id"].startswith("rt-")
        await send({"type": "bridge.roundtrip.result", "request_id": rt["request_id"]})
        ok = await recv()
        assert ok == {"type": "bridge.roundtrip.ok", "request_id": rt["request_id"]}
        await asyncio.sleep(0.1)
        task.cancel()
        writer.close()
        return rt["request_id"]

    rid = asyncio.run(scenario())
    types = [m.get("type") for m in ws.sent]
    assert "bridge.exec.result" in types and "bridge.tab.attached" in types
    assert "bridge.roundtrip.result" not in types   # self-test stays local
    text = caplog.text
    assert "→ native host bridge.exec request_id=r-7" in text
    assert "← native host reply bridge.exec.result request_id=r-7" in text
    assert f"Round trip OK request_id={rid}" in text
