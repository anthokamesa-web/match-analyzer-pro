"""Shared pytest configuration for /app/backend/tests."""
import pytest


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
