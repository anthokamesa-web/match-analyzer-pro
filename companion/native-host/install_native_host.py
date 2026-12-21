#!/usr/bin/env python3
"""Install the NDAKUBET native messaging host manifest for Chrome.

Usage:
    python3 install_native_host.py <EXTENSION_ID>

The <EXTENSION_ID> is the 32-character lowercase id Chrome assigns
to your sideloaded extension.  Open ``chrome://extensions``, enable
Developer mode, find "NDAKUBET Local Session Bridge" and copy the
ID shown under its name.

What this writes (per-user, never system-wide):

    macOS:   ~/Library/Application Support/Google/Chrome/NativeMessagingHosts/com.ndakubet.companion.json
    Linux:   ~/.config/google-chrome/NativeMessagingHosts/com.ndakubet.companion.json
    Windows: HKCU\\Software\\Google\\Chrome\\NativeMessagingHosts\\com.ndakubet.companion

The manifest ``allowed_origins`` entry is locked to the single
extension id you pass in, so no other extension can talk to the host.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import sys
from typing import Optional


HOST_NAME = "com.ndakubet.companion"
HERE = pathlib.Path(__file__).resolve().parent
HOST_PY = HERE / "ndakubet_native_host.py"
TEMPLATE = HERE / "com.ndakubet.companion.template.json"
LAUNCHER = HERE / "ndakubet_native_host.bat"

NO_REAL_PYTHON_MSG = (
    "ERROR: {exe} is the Python install manager / Microsoft Store shortcut.\n"
    "Chrome cannot use it: it opens its own console window, so the native\n"
    "host's messages never reach Chrome and every bridge command times out.\n"
    "No real python.exe was found under %LOCALAPPDATA%\\Python\\.\n"
    "Install a runtime (for example `py install 3.13`, or the python.org\n"
    "installer), then re-run this script with that python.exe."
)


def _is_windowsapps(path: str) -> bool:
    return "\\windowsapps\\" in path.replace("/", "\\").lower()


def _version_key(name: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", name))


def resolve_windows_python(executable: str, localappdata: Optional[str]) -> str:
    """Absolute path of a real python.exe (never the WindowsApps shortcut)."""
    if executable and not _is_windowsapps(executable):
        return executable
    found = []
    if localappdata:
        root = pathlib.Path(localappdata) / "Python"
        found = [
            p for p in root.glob("*/python.exe")
            if p.parent.name.lower() != "bin" and not _is_windowsapps(str(p))
        ]
    if not found:
        raise SystemExit(NO_REAL_PYTHON_MSG.format(exe=executable))
    found.sort(key=lambda p: _version_key(p.parent.name), reverse=True)
    return str(found[0])


def build_windows_launcher(python_exe: str, host_py: str) -> str:
    """The .bat Chrome runs.  Prints nothing itself; stdout is the pipe."""
    return f'@echo off\r\n"{python_exe}" -u "{host_py}" %*\r\n'


def _chrome_dirs() -> list[pathlib.Path]:
    home = pathlib.Path.home()
    plat = sys.platform
    if plat == "darwin":
        return [
            home / "Library/Application Support/Google/Chrome/NativeMessagingHosts",
            home / "Library/Application Support/Google/Chrome Beta/NativeMessagingHosts",
            home / "Library/Application Support/Chromium/NativeMessagingHosts",
        ]
    if plat.startswith("linux"):
        return [
            home / ".config/google-chrome/NativeMessagingHosts",
            home / ".config/google-chrome-beta/NativeMessagingHosts",
            home / ".config/chromium/NativeMessagingHosts",
        ]
    if plat == "win32":
        return []   # handled via registry below
    raise RuntimeError(f"Unsupported platform: {plat}")


def _install_windows(ext_id: str, manifest: dict) -> list[str]:
    """Windows uses a per-user registry key pointing at the manifest file."""
    import winreg   # type: ignore
    python_exe = resolve_windows_python(sys.executable, os.environ.get("LOCALAPPDATA"))
    LAUNCHER.write_bytes(build_windows_launcher(python_exe, str(HOST_PY)).encode("utf-8"))
    manifest["path"] = str(LAUNCHER)
    print(f"Launcher {LAUNCHER} runs {python_exe} -u")
    # Drop the manifest next to the host so the path is predictable.
    target = HERE / "com.ndakubet.companion.json"
    target.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    key_path = fr"Software\Google\Chrome\NativeMessagingHosts\{HOST_NAME}"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(target))
    return [f"HKCU\\{key_path} → {target}"]


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    ext_id = sys.argv[1].strip().lower()
    if not re.fullmatch(r"[a-p]{32}", ext_id):
        print("ERROR: Chrome extension ids are 32 lowercase a-p characters.")
        return 2
    if not HOST_PY.exists():
        print(f"ERROR: native host missing at {HOST_PY}")
        return 2
    os.chmod(HOST_PY, 0o755)

    manifest = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    # macOS / Linux: absolute path to the executable script.
    # Windows: _install_windows() points this at the .bat launcher.
    manifest["path"] = str(HOST_PY)
    manifest["allowed_origins"] = [f"chrome-extension://{ext_id}/"]

    written: list[str] = []
    if sys.platform == "win32":
        written.extend(_install_windows(ext_id, manifest))
    else:
        for d in _chrome_dirs():
            try:
                d.mkdir(parents=True, exist_ok=True)
                p = d / f"{HOST_NAME}.json"
                p.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
                written.append(str(p))
            except Exception as e:
                print(f"skip {d}: {e}")

    if not written:
        print("ERROR: no Chrome native-messaging-hosts directories were writable.")
        return 1
    print("Installed native host manifest to:")
    for w in written:
        print(f"  • {w}")
    print()
    print("Now start the Companion with `python3 ndakubet_companion.py --bridge`")
    print("then click the NDAKUBET bridge toolbar icon in Chrome and")
    print("'Attach this tab' from the Betway tab you are signed in to.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
