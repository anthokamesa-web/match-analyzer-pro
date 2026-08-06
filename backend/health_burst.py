"""
Health Burst Test (Iter 91 #2)
==============================

Fires N parallel internal calls to the slowest paths and reports
per-path latency percentiles (p50 / p95 / p99 / max) + success rate.

Run weekly from your phone:
    GET /api/admin/health/burst-test

Output:
    {
      "concurrency": 10,
      "paths": [
        {
          "path": "/api/predictions/top15?day=tomorrow",
          "n": 10,
          "ok": 10,
          "errors": 0,
          "p50_ms": 412, "p95_ms": 980, "p99_ms": 1340, "max_ms": 1455,
        },
        ...
      ],
      "verdict": "healthy" | "warning" | "critical",
      "verdict_reason": "p95 of /api/predictions/top15 = 8200ms exceeds 5000ms",
    }

If the p95 of any path exceeds `P95_WARN_MS`, verdict is "warning".
If p95 exceeds `P95_CRIT_MS` OR any path has >20% errors, "critical".
This lets you eyeball trends without setting up monitoring.
"""

import asyncio
import logging
import statistics
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger(__name__)

# Thresholds
P95_WARN_MS = 3000
P95_CRIT_MS = 8000
ERROR_RATE_CRIT = 0.20

# Paths to test — focus on the user-perceived hot loops
DEFAULT_PATHS = [
    "/api/diagnose/upstream",
    "/api/predictions/top15?day=today",
    "/api/predictions/top15?day=tomorrow",
    "/api/weekend/big-slate",
    "/api/live/snapshot",
    "/api/fixtures/status",
    "/api/cron/status",
]


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    sv = sorted(values)
    k = (len(sv) - 1) * pct
    lo = int(k)
    hi = min(lo + 1, len(sv) - 1)
    frac = k - lo
    return sv[lo] * (1 - frac) + sv[hi] * frac


def _hit_sync(base: str, path: str, timeout_s: float = 60.0) -> Tuple[bool, float, Optional[int]]:
    """Synchronous timed call (run via asyncio.to_thread for parallelism)."""
    t0 = time.perf_counter()
    try:
        r = requests.get(f"{base}{path}", timeout=timeout_s)
        elapsed = (time.perf_counter() - t0) * 1000
        return (r.status_code < 500, elapsed, r.status_code)
    except Exception as e:
        elapsed = (time.perf_counter() - t0) * 1000
        logger.debug(f"burst-test {path} error: {e}")
        return (False, elapsed, None)


async def run_burst_test(
    base_url: str,
    concurrency: int = 10,
    paths: Optional[List[str]] = None,
    timeout_s: float = 60.0,
) -> Dict[str, Any]:
    """
    Run `concurrency` parallel GETs against each path and aggregate
    per-path latency stats.
    """
    paths = paths or DEFAULT_PATHS
    rows: List[Dict[str, Any]] = []

    for path in paths:
        results = await asyncio.gather(
            *[asyncio.to_thread(_hit_sync, base_url, path, timeout_s) for _ in range(concurrency)],
            return_exceptions=False,
        )
        latencies = [r[1] for r in results]
        ok = sum(1 for r in results if r[0])
        errors = concurrency - ok
        rows.append({
            "path": path,
            "n": concurrency,
            "ok": ok,
            "errors": errors,
            "p50_ms": round(_percentile(latencies, 0.50)),
            "p95_ms": round(_percentile(latencies, 0.95)),
            "p99_ms": round(_percentile(latencies, 0.99)),
            "max_ms": round(max(latencies)) if latencies else 0,
            "mean_ms": round(statistics.mean(latencies)) if latencies else 0,
        })

    # Verdict
    verdict = "healthy"
    reason = None
    for row in rows:
        err_rate = row["errors"] / max(row["n"], 1)
        if err_rate >= ERROR_RATE_CRIT:
            verdict = "critical"
            reason = f"{row['path']} error rate {err_rate*100:.0f}% (>{int(ERROR_RATE_CRIT*100)}%)"
            break
        if row["p95_ms"] >= P95_CRIT_MS:
            verdict = "critical"
            reason = f"{row['path']} p95={row['p95_ms']}ms exceeds {P95_CRIT_MS}ms"
            break
        if row["p95_ms"] >= P95_WARN_MS and verdict == "healthy":
            verdict = "warning"
            reason = f"{row['path']} p95={row['p95_ms']}ms exceeds {P95_WARN_MS}ms"

    return {
        "concurrency": concurrency,
        "paths": rows,
        "verdict": verdict,
        "verdict_reason": reason,
        "p95_warn_ms": P95_WARN_MS,
        "p95_crit_ms": P95_CRIT_MS,
        "ts": int(time.time()),
    }
