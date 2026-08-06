"""
Iter 116 — Every `@app.on_event("startup")` handler in server.py
must finish its body in milliseconds.  Atlas-managed MongoDB cold
queries can take 10-30s each; if startup handlers await them inline,
FastAPI's startup phase blocks for minutes and the Cloudflare /
Kubernetes ingress returns 502 to every request.

This regression asserts that every startup handler defers DB / network
work into a background task (uses `_bg` or `asyncio.create_task`).
"""
from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _startup_handler_bodies():
    server_path = Path(__file__).resolve().parents[1] / "server.py"
    src = server_path.read_text()
    # Find all `@app.on_event("startup")` blocks
    pattern = re.compile(
        r'@app\.on_event\("startup"\)\s*\nasync def (\w+)\([^)]*\):\n(.*?)(?=\n@app\.on_event|\n@app\.middleware|\n@app\.|\nasync def [a-z]|\Z)',
        flags=re.DOTALL,
    )
    return list(pattern.finditer(src))


def test_startup_handlers_exist():
    handlers = _startup_handler_bodies()
    names = [m.group(1) for m in handlers]
    # Sanity: we have the handlers we care about
    expected = {
        "startup_sync_fixtures",
        "startup_playwright_check",
        "startup_betway_availability",
        "startup_team_aliases",
        "startup_calibration_meta",
        "startup_backfill_yesterday",
        "startup_cron_jobs",
        "startup_prewarm",
    }
    missing = expected - set(names)
    assert not missing, f"expected startup handlers missing: {missing}"


def test_every_startup_handler_defers_dbwork_to_background():
    """Each handler's body must either:
      - Schedule work via `_bg(...)` / `asyncio.create_task(...)`
      - OR be a no-op (no `await` on a DB / network call)

    We allow `await db.<x>` ONLY inside a nested `async def` (the
    background task body).  The TOP-LEVEL handler body must not have
    `await db.` or `await load_` patterns running directly.
    """
    handlers = _startup_handler_bodies()
    assert handlers, "no startup handlers found — pattern broken?"
    for m in handlers:
        name, body = m.group(1), m.group(2)
        # Strip nested `async def` blocks before scanning
        outer = re.sub(
            r"async def _\w+\(\):.*?(?=\n    _bg|\n    asyncio\.create_task|\Z)",
            "",
            body,
            flags=re.DOTALL,
        )
        # The outer body should now only schedule.  Detect any leftover
        # `await db.` or `await load_persisted_` / `await prime_` /
        # `await ensure_ttl_index(` — these would block boot.
        blocking_patterns = [
            r"await db\.",
            r"await load_persisted_",
            r"await prime_trust_cache",
            r"await ensure_ttl_index",
            r"await sync_fixtures",
            r"await backfill_yesterday",
            r"await load_calibration_meta",
            r"await load_active_filters",
            r"loop\.run_in_executor",
        ]
        for pat in blocking_patterns:
            assert not re.search(pat, outer), (
                f"startup handler `{name}` has top-level blocking call "
                f"matching `{pat}` — wrap in `_bg(...)` or "
                f"`asyncio.create_task(...)` so it doesn't block boot"
            )


def test_bg_helper_exists():
    """`_bg(coro_fn, name)` helper must be defined to schedule background
    startup work with named logging."""
    server_path = Path(__file__).resolve().parents[1] / "server.py"
    src = server_path.read_text()
    assert re.search(r"def _bg\(coro_fn, name: str\):", src), (
        "expected `_bg(coro_fn, name)` helper to exist in server.py"
    )
