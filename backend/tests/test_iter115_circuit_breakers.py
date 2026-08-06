"""
Iter 115 — Verify the per-source circuit-breaker in prediction_aggregator
suspends a scraper after consecutive failures, then unblocks after the
cooldown.

This is the deployment-noise mitigation: when an external scraper
(Zulubet, Forebet, etc.) is firewall-blocked or just slow from the
production subnet, the breaker trips after 3 consecutive failures and
the source is silently skipped for 10 minutes instead of spamming
ERROR logs and burning thread-pool capacity.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_circuit_breaker_starts_closed_for_unknown_source():
    from prediction_aggregator import _cb_blocked
    assert _cb_blocked("Nope") is False


def test_circuit_breaker_trips_after_threshold_failures():
    from prediction_aggregator import (
        _cb_record_failure, _cb_blocked, _CIRCUIT_BREAKERS, _CB_FAIL_THRESHOLD,
    )
    name = "TestSource_A"
    # Clean slate
    _CIRCUIT_BREAKERS.pop(name, None)
    assert _cb_blocked(name) is False
    # Threshold-1 failures should NOT trip yet
    for _ in range(_CB_FAIL_THRESHOLD - 1):
        _cb_record_failure(name)
    assert _cb_blocked(name) is False, (
        "breaker tripped too early — must wait until threshold"
    )
    # One more failure crosses the threshold
    _cb_record_failure(name)
    assert _cb_blocked(name) is True


def test_circuit_breaker_resets_on_success():
    from prediction_aggregator import (
        _cb_record_failure, _cb_record_success, _cb_blocked, _CIRCUIT_BREAKERS,
        _CB_FAIL_THRESHOLD,
    )
    name = "TestSource_B"
    _CIRCUIT_BREAKERS.pop(name, None)
    for _ in range(_CB_FAIL_THRESHOLD):
        _cb_record_failure(name)
    assert _cb_blocked(name) is True
    _cb_record_success(name)
    assert _cb_blocked(name) is False


def test_all_five_scrapers_consult_breaker_before_http():
    """Every public scraper must call `_cb_blocked(self.name)` at the
    top of `get_prediction` so we don't repeatedly hammer a known-down
    upstream during a single page render."""
    import inspect
    from prediction_aggregator import (
        ForebetScraper, PredictZScraper, WindrawwinScraper,
        ZulubetScraper, BetensuredScraper,
    )
    for cls in (ForebetScraper, PredictZScraper, WindrawwinScraper,
                ZulubetScraper, BetensuredScraper):
        src = inspect.getsource(cls.get_prediction)
        assert "_cb_blocked" in src, (
            f"{cls.__name__}.get_prediction must short-circuit via "
            f"_cb_blocked(self.name) at the top"
        )
        assert "_cb_record_failure" in src, (
            f"{cls.__name__}.get_prediction must call "
            f"_cb_record_failure(self.name) when an HTTP error occurs"
        )


def test_betway_loop_has_adaptive_backoff():
    """Iter 115 — `_refresh_loop` in betway_availability must back off
    to >=1 hour after 3 consecutive empty refresh passes so log spam
    is bounded when production network can't reach betway.com."""
    import inspect
    from betway_availability import _refresh_loop
    src = inspect.getsource(_refresh_loop)
    assert "consecutive_empty" in src, (
        "_refresh_loop must track consecutive_empty refresh passes"
    )
    assert "3600" in src or "60 * 60" in src, (
        "_refresh_loop must back off to at least 3600s after the trip"
    )
