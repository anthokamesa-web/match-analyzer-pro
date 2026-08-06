"""
Iter 117 — `/api/healthz` must be DB-free and respond in <50ms even
on a cold pod.  It's used by:
  - K8s liveness probe to avoid false 502s during Atlas warm-up
  - Frontend's pre-login warmup ping (AuthContext._warmupBackend)
  - External uptime monitors to keep Atlas free-tier alive

Any future PR that adds a `await db.*` call to this handler MUST be
caught immediately — otherwise we're back to 502s on cold pods.
"""
from __future__ import annotations

import inspect
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_healthz_handler_does_not_touch_db():
    """`healthz` must NOT call any `db.*` method, await `motor`, or
    import anything heavyweight at request time."""
    import server
    src = inspect.getsource(server.healthz)
    # Forbidden patterns
    forbidden = [
        "db.",
        "motor",
        "AsyncIOMotorClient",
        "await prime_",
        "await load_",
        "await sync_",
        "ensure_ttl_index",
    ]
    for pat in forbidden:
        assert pat not in src, (
            f"/api/healthz must not touch `{pat}` — it would defeat the "
            f"point of having a DB-free liveness probe"
        )


def test_healthz_returns_status_ok_in_under_50ms():
    """Call the handler directly (no FastAPI routing overhead) and
    assert it returns the expected shape fast.  Doesn't validate
    network/serialization latency — just the handler body."""
    import asyncio
    import server
    started = time.perf_counter()
    res = asyncio.get_event_loop().run_until_complete(server.healthz())
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert res.get("status") == "ok", f"unexpected body: {res}"
    assert "ts" in res
    assert elapsed_ms < 50, f"healthz took {elapsed_ms:.1f}ms (>50ms budget)"
