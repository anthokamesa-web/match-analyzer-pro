"""Shared pytest configuration for /app/backend/tests."""
import os
import pathlib

import pytest

# Load /app/backend/.env for every pytest run so tests don't need
# ``set -a && . ./.env`` beforehand.  Only variables that aren't
# already set in the environment are populated, so an outer
# ``docker --env`` / CI secret always wins.
def _load_backend_env() -> None:
    env_path = pathlib.Path(__file__).resolve().parent.parent / ".env"
    if not env_path.exists():
        return
    try:
        for raw in env_path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            # Strip optional surrounding quotes.
            if (len(val) >= 2
                and val[0] == val[-1]
                and val[0] in ("'", '"')):
                val = val[1:-1]
            os.environ.setdefault(key, val)
    except OSError:
        # Reading is best-effort; a missing/unreadable .env must not
        # crash the entire test collection.
        pass


_load_backend_env()


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "slow: tests that invoke the real ``betway_automation._run`` "
        "end-to-end with mocked browser helpers.  Each test's add-"
        "selection loop runs the production scroll+retry loops which "
        "take ~70 s per leg.  Skipped by default; run with "
        "``pytest --run-slow`` or ``-m slow`` to include.",
    )


def pytest_addoption(parser):
    parser.addoption(
        "--run-slow", action="store_true", default=False,
        help="run tests marked @slow (real _run end-to-end)",
    )


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-slow") or config.getoption("-m") == "slow":
        return
    skip_slow = pytest.mark.skip(reason="skipped by default; use --run-slow")
    for item in items:
        if "slow" in item.keywords:
            item.add_marker(skip_slow)


# Ticket 347646: bridge runs now check the extension build first.  The
# older fake Betways in these tests predate that action, so the check is
# skipped for them; test_bridge_t347646_* exercises the real one.
@pytest.fixture(autouse=True)
def _bridge_ext_build_ok(request, monkeypatch):
    if request.module.__name__.split(".")[-1].startswith("test_bridge_t347646"):
        return
    try:
        import betway_bridge
    except Exception:  # noqa: BLE001
        return

    async def _ok(cli):
        return False
    monkeypatch.setattr(betway_bridge, "_extension_outdated", _ok, raising=False)
