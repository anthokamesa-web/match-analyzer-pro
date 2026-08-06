"""
Iter 110 — Memory-leak fixes for in-process caches.

Three caches were growing unbounded over a long-running production
process:
  - `security_limits.RateLimiter._hits` (per-IP bucket map)
  - `lineup_monitor._CACHE` (per-fixture lineup alert cache)
  - `forebet_scraper._CACHE` (per-day forebet index cache)

These tests pin the eviction contract.  Pure in-process — no HTTP / DB.
"""

import time
from unittest.mock import MagicMock


def test_rate_limiter_evicts_idle_buckets():
    """Idle IPs that aged out of the window must be dropped from
    `_hits`, otherwise we leak ~1 dict entry per unique scanner IP."""
    from security_limits import RateLimiter

    rl = RateLimiter(max_calls=5, window_seconds=1)

    def _req(ip):
        m = MagicMock()
        m.headers = {"x-forwarded-for": ip}
        m.client = MagicMock(host=ip)
        return m

    # Hit 50 distinct IPs once each
    for i in range(50):
        rl.check(_req(f"1.1.1.{i}"), raise_on_limit=False)
    assert len(rl._hits) == 50

    # Wait so the window expires
    time.sleep(1.1)

    # Trigger janitor by forcing the periodic sweep — 100 calls is
    # the threshold (`_janitor_count % 100 == 0`).
    for _ in range(100):
        rl.check(_req("9.9.9.9"), raise_on_limit=False)

    # Only the most recent IP (9.9.9.9) should remain — everyone else aged out
    remaining = set(rl._hits.keys())
    assert remaining == {"9.9.9.9"}, f"expected only 9.9.9.9, got {remaining}"


def test_rate_limiter_hard_cap_triggers_sweep():
    """When the dict ever exceeds 1000 unique IPs, the janitor runs
    on the next call regardless of probability."""
    from security_limits import RateLimiter

    rl = RateLimiter(max_calls=5, window_seconds=1)

    def _req(ip):
        m = MagicMock()
        m.headers = {"x-forwarded-for": ip}
        m.client = MagicMock(host=ip)
        return m

    for i in range(1100):
        rl.check(_req(f"10.0.{i // 256}.{i % 256}"), raise_on_limit=False)

    time.sleep(1.1)

    # One more call → janitor sees `> 1000` and sweeps everything stale
    rl.check(_req("8.8.8.8"), raise_on_limit=False)

    # We should be back near zero; only the most recent IP survives
    assert len(rl._hits) <= 5, (
        f"hard-cap janitor failed to sweep ({len(rl._hits)} entries left)"
    )


def test_lineup_monitor_cache_bounded():
    """`_CACHE` evicts expired entries when over the soft cap."""
    import lineup_monitor

    lineup_monitor._CACHE.clear()
    # Pre-fill with `_CACHE_MAX_ENTRIES + 50` aged entries
    aged = time.monotonic() - 10_000
    for i in range(lineup_monitor._CACHE_MAX_ENTRIES + 50):
        lineup_monitor._CACHE[i] = (aged, [])

    # `_cache_set` must trigger a sweep when len >= cap
    lineup_monitor._cache_set(99_999, [])

    # Everything aged should be gone, only the new fresh entry remains
    assert len(lineup_monitor._CACHE) <= lineup_monitor._CACHE_MAX_ENTRIES
    assert 99_999 in lineup_monitor._CACHE


def test_forebet_cache_eviction():
    """`forebet_scraper._evict_expired_cache` drops entries past TTL."""
    import forebet_scraper

    forebet_scraper._CACHE.clear()
    now = time.time()
    # Mix of fresh + expired entries
    for i in range(5):
        forebet_scraper._CACHE[f"fresh_{i}"] = {"data": {}, "expires_at": now + 1000}
    for i in range(5):
        forebet_scraper._CACHE[f"stale_{i}"] = {"data": {}, "expires_at": now - 10}

    forebet_scraper._evict_expired_cache(now)

    keys = set(forebet_scraper._CACHE.keys())
    # Stale entries must be gone, fresh ones survive
    assert all(not k.startswith("stale_") for k in keys), f"stale entries leaked: {keys}"
    assert sum(1 for k in keys if k.startswith("fresh_")) == 5


def test_forebet_cache_hard_cap_drops_oldest():
    """When all entries are still fresh but above the cap, the
    oldest-expiring ones are dropped first."""
    import forebet_scraper

    forebet_scraper._CACHE.clear()
    now = time.time()
    # Insert MAX + 10 entries with monotonically increasing expiries
    for i in range(forebet_scraper._CACHE_MAX_ENTRIES + 10):
        forebet_scraper._CACHE[f"k{i}"] = {"data": {}, "expires_at": now + 100 + i}

    forebet_scraper._evict_expired_cache(now)

    assert len(forebet_scraper._CACHE) == forebet_scraper._CACHE_MAX_ENTRIES
    # The 10 oldest (smallest expires_at) should have been dropped
    assert "k0" not in forebet_scraper._CACHE
    assert f"k{forebet_scraper._CACHE_MAX_ENTRIES + 9}" in forebet_scraper._CACHE


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
