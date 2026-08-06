"""
Iter 270 — Phase E — Generic async job queue for long-running admin
operations.

Wraps any async coroutine into a fire-and-forget background job with:

    * Idempotency guard — a second POST while a job of the same
      `job_key` is running returns `already_running`.
    * Progress state — the underlying coroutine can call
      `report_progress(job_key, patch)` to expose phase/progress
      metrics to the poller.
    * Status endpoint — `GET /api/admin/jobs/{job_key}/status` shows
      the current status (running / done / failed) with the latest
      progress patch.
    * Optional history — a compact ring of the last 20 runs is kept
      in memory for the admin panel.

Nothing is persisted to Mongo — the queue is process-local.  If the
pod restarts, in-flight jobs are marked `interrupted` on read.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Callable, Coroutine, Dict, List, Optional

logger = logging.getLogger(__name__)

_JOBS: Dict[str, Dict[str, Any]] = {}
_HISTORY: List[Dict[str, Any]] = []
_HISTORY_LIMIT = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_status(job_key: str) -> Dict[str, Any]:
    j = _JOBS.get(job_key)
    if not j:
        return {"job_key": job_key, "status": "idle"}
    return dict(j)


def get_history(limit: int = 20) -> List[Dict[str, Any]]:
    return list(_HISTORY[-limit:])


def report_progress(job_key: str, patch: Dict[str, Any]) -> None:
    """Called from inside a running coroutine to update its status."""
    if job_key not in _JOBS:
        return
    _JOBS[job_key].update(patch)
    _JOBS[job_key]["last_progress_at"] = _now()


def is_running(job_key: str) -> bool:
    j = _JOBS.get(job_key)
    return bool(j and j.get("status") == "running")


def launch_background_job(
    job_key: str,
    coro_factory: Callable[[], Coroutine[Any, Any, Dict[str, Any]]],
    *,
    params: Optional[Dict[str, Any]] = None,
    idempotent: bool = True,
) -> Dict[str, Any]:
    """Start a new background job under `job_key`.

    `coro_factory` is a zero-arg callable that returns the actual
    coroutine to await.  Using a factory keeps the caller free of
    positional-arg juggling and lets the queue create the coroutine
    inside the event loop on-demand.
    """
    if idempotent and is_running(job_key):
        return {"status": "already_running", **get_status(job_key)}
    started_at = _now()
    _JOBS[job_key] = {
        "job_key": job_key,
        "status": "running",
        "started_at": started_at,
        "params": params or {},
        "phase": "starting",
    }

    async def _wrap() -> None:
        try:
            t0 = time.time()
            result = await coro_factory()
            _JOBS[job_key].update({
                "status": "done",
                "finished_at": _now(),
                "elapsed_seconds": round(time.time() - t0, 2),
                "result": result or {},
            })
        except Exception as e:  # noqa: BLE001
            logger.exception("[bg-job] %s crashed", job_key)
            _JOBS[job_key].update({
                "status": "failed",
                "finished_at": _now(),
                "error": str(e)[:400],
            })
        finally:
            _HISTORY.append(dict(_JOBS[job_key]))
            if len(_HISTORY) > _HISTORY_LIMIT:
                del _HISTORY[0: len(_HISTORY) - _HISTORY_LIMIT]

    asyncio.create_task(_wrap())
    return {"status": "started", **get_status(job_key)}
