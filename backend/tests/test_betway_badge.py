"""
Iter 105 — `betway_available` field surfaced on /api/live/now-playing.
"""
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))


def test_betway_available_helper_unknown_when_module_missing(monkeypatch):
    """If the betway_availability import fails, `_betway_available`
    must return None (unknown) rather than raise."""
    from now_playing import _betway_available

    # Force the import inside the helper to fail by injecting a broken
    # module under sys.modules.
    import importlib
    import sys as _sys

    monkeypatch.setitem(_sys.modules, "betway_availability", None)
    importlib.invalidate_caches()
    out = _betway_available("Home FC", "Away FC", "Premier League", "England")
    assert out is None


def test_betway_available_helper_returns_bool(monkeypatch):
    from now_playing import _betway_available

    fake_calls = []

    def fake_is_match_available(home, away, league, country=None):
        fake_calls.append((home, away, league, country))
        return True

    fake_mod = type("M", (), {"is_match_available": fake_is_match_available})
    monkeypatch.setitem(__import__("sys").modules, "betway_availability", fake_mod)
    out = _betway_available("Home FC", "Away FC", "Premier League", "England")
    assert out is True
    assert fake_calls == [("Home FC", "Away FC", "Premier League", "England")]
