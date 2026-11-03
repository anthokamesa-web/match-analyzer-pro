"""
one_cycle_test.py — Run one cycle of the offloaded jobs and prove
``/api/healthz`` stays responsive while they execute.

Usage:
    cd /app/backend && set -a && source .env && set +a && \
        MONGO_URL=... DB_NAME=... python3 tests/one_cycle_test.py

The script does three things in parallel:
  1. Calls ``rebuild_accuracy_summary(db)``.
  2. Calls ``rebuild_calibration_table(db)``.
  3. Polls ``REACT_APP_BACKEND_URL/api/healthz`` every 400 ms and
     records response time + status for each probe.

At the end it prints:
  - Total duration of each rebuild
  - Number of ``/healthz`` probes, max/avg response time, failures
  - PASS/FAIL for the responsiveness assertion (p95 ≤ 1500 ms)
"""
from __future__ import annotations

import asyncio
import os
import ssl
import sys
import time
from statistics import median
from urllib import request as _urlreq


sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from accuracy_tracker import rebuild_accuracy_summary  # noqa: E402
from calibration import rebuild_calibration_table  # noqa: E402


HEALTH_URL = (
    "http://127.0.0.1:8001/api/healthz"
)


async def _poll_health(samples: list, stop_evt: asyncio.Event):
    while not stop_evt.is_set():
        t0 = time.monotonic()
        status = 0
        err = None
        try:
            req = _urlreq.Request(
                HEALTH_URL,
                headers={"User-Agent": "ndakubet-cycle-test/1.0"},
            )
            r = await asyncio.to_thread(_urlreq.urlopen, req, None, 5)
            status = r.status
            r.read()
        except Exception as e:
            err = str(e)[:100]
        rt_ms = int((time.monotonic() - t0) * 1000)
        samples.append({"ts": time.strftime("%H:%M:%S"),
                        "ms": rt_ms, "status": status, "err": err})
        await asyncio.sleep(0.4)


async def main():
    url = os.environ["MONGO_URL"]
    db_name = os.environ.get("DB_NAME") or "ndakubet"
    client = AsyncIOMotorClient(url)
    db = client[db_name]

    samples: list = []
    stop_evt = asyncio.Event()
    poll_task = asyncio.create_task(_poll_health(samples, stop_evt))

    print(f"[test] HEALTH_URL={HEALTH_URL}")
    print(f"[test] polling /api/healthz every 400 ms in the background")

    print(f"[test] starting rebuild_accuracy_summary at {time.strftime('%H:%M:%S')}")
    acc_t0 = time.monotonic()
    acc_out = await rebuild_accuracy_summary(db)
    acc_elapsed_s = time.monotonic() - acc_t0
    print(
        f"[test] rebuild_accuracy_summary DONE in {acc_elapsed_s:.1f}s "
        f"— total={acc_out.get('total_predictions')} "
        f"correct={acc_out.get('correct_predictions')} "
        f"accuracy={acc_out.get('accuracy_rate')}"
    )

    print(f"[test] starting rebuild_calibration_table at {time.strftime('%H:%M:%S')}")
    cal_t0 = time.monotonic()
    cal_out = await rebuild_calibration_table(db)
    cal_elapsed_s = time.monotonic() - cal_t0
    print(
        f"[test] rebuild_calibration_table DONE in {cal_elapsed_s:.1f}s "
        f"— rows={cal_out.get('rows_written')} "
        f"team_rows={cal_out.get('team_rows_written')} "
        f"markets={cal_out.get('markets_tracked')} "
        f"fetch_ms={cal_out.get('fetch_ms')} "
        f"agg_off_loop_ms={cal_out.get('aggregate_off_loop_ms')}"
    )

    stop_evt.set()
    await poll_task

    # /healthz stats
    ok_samples = [s for s in samples if s["status"] == 200]
    bad_samples = [s for s in samples if s["status"] != 200]
    ms_list = [s["ms"] for s in ok_samples]
    if ms_list:
        ms_list.sort()
        p50 = ms_list[int(len(ms_list) * 0.5)]
        p95 = ms_list[int(len(ms_list) * 0.95)] if len(ms_list) >= 2 else ms_list[0]
        avg = sum(ms_list) / len(ms_list)
        max_ms = ms_list[-1]
    else:
        p50 = p95 = avg = max_ms = 0

    print()
    print("=== /api/healthz responsiveness summary ===")
    print(f"total_probes = {len(samples)}")
    print(f"ok           = {len(ok_samples)}")
    print(f"errors       = {len(bad_samples)}")
    print(f"p50_ms       = {p50}")
    print(f"p95_ms       = {p95}")
    print(f"avg_ms       = {int(avg)}")
    print(f"max_ms       = {max_ms}")

    if bad_samples:
        print(f"first few errors: {bad_samples[:3]}")
    if ok_samples:
        # Show the slowest 3 probes with timestamps
        slowest = sorted(ok_samples, key=lambda s: s["ms"], reverse=True)[:3]
        slowest_fmt = [(s["ts"], str(s["ms"]) + "ms") for s in slowest]
        print(f"slowest 3    = {slowest_fmt}")

    # PASS if p95 ≤ 1500 ms and no 5xx errors.
    passed = p95 <= 1500 and len(bad_samples) == 0
    print(f"RESULT: {'PASS' if passed else 'FAIL'} — "
          f"p95={p95}ms (target ≤1500), errors={len(bad_samples)}")
    client.close()


if __name__ == "__main__":
    asyncio.run(main())
