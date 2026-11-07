"""Tests for the autopilot availability-degraded safeguard.

When ``betway_availability.refresh_once`` finishes with too few fixtures
(absolute floor OR a large single-refresh drop from a healthy baseline),
it sets ``_CACHE['degraded'] = True`` and ``is_availability_degraded()``
returns the reason.  The autopilot ticks consume this at the top of
each run and pause rather than selecting legs from an impoverished
pool.
"""
from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class TestAvailabilitySafeguard:
    def _reset(self):
        import betway_availability as ba
        ba._CACHE["leagues"] = {}
        ba._CACHE["degraded"] = False
        ba._CACHE["degraded_reason"] = None
        ba._CACHE["degraded_at"] = None

    def test_cold_cache_never_pauses(self):
        """A brand-new container with no cache yet must NOT auto-pause —
        the flag only engages after we've observed at least one refresh
        with real data."""
        import betway_availability as ba
        self._reset()
        degraded, reason = ba.is_availability_degraded()
        assert degraded is False
        assert reason is None

    def test_healthy_cache_does_not_pause(self):
        import betway_availability as ba
        self._reset()
        # Populate cache; leave degraded flag False.
        ba._CACHE["leagues"] = {"premier league": [{"home": "A"}] * 10,
                                "serie a": [{"home": "B"}] * 8}
        degraded, reason = ba.is_availability_degraded()
        assert degraded is False

    def test_degraded_flag_surfaces_reason(self):
        import betway_availability as ba
        self._reset()
        ba._CACHE["leagues"] = {"premier league": [{"home": "A"}] * 3}
        ba._CACHE["degraded"] = True
        ba._CACHE["degraded_reason"] = "only 3 fixtures across 1 leagues"
        degraded, reason = ba.is_availability_degraded()
        assert degraded is True
        assert "only 3 fixtures" in reason

    def test_constants_are_sane(self):
        import betway_availability as ba
        assert ba._MIN_HEALTHY_FIXTURES > 0
        assert 0 < ba._DEGRADED_DROP_FRAC < 1
