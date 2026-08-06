"""
Iter 107 — Lightweight in-memory rate limiter + brute-force lockout.

Why in-memory rather than slowapi or Redis:
  - Single backend pod (per the supervisor setup), so per-process
    storage gives a correct picture of recent traffic.
  - Zero new dependencies; deterministic, fast, easy to reason about.
  - Lockout state for failed-login is also persisted to MongoDB so
    a backend restart cannot wipe the protection.

Public surfaces:
  - `RateLimiter(max_calls, window_seconds)` — generic IP-keyed limiter.
  - `record_failed_login(db, email)`  — increments counters, returns
    `(locked_until_iso, remaining_attempts)` on lock.
  - `record_successful_login(db, email)` — clears any failed counter.
  - `check_login_lockout(db, email)`  — raises HTTP 429 if locked.
"""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict, deque
from datetime import datetime, timezone, timedelta
from typing import Deque, Dict

from fastapi import HTTPException, Request, status

# ---- Tunables ------------------------------------------------------------

# Login: 5 wrong passwords inside 15-minute window → lock the account
# for 15 minutes.  Counter resets on a successful login.
LOGIN_MAX_FAILS = 5
LOGIN_FAIL_WINDOW_SEC = 15 * 60
LOGIN_LOCK_DURATION_SEC = 15 * 60

# Generic rate-limit applied to /api/auth/login and /api/auth/register
# at the IP level — defeats credential-stuffing across many emails.
LOGIN_IP_MAX = 20
LOGIN_IP_WINDOW_SEC = 60


# ---- Generic in-memory IP rate limiter ----------------------------------

class RateLimiter:
    """Sliding-window IP rate limiter.  Not thread-safe; FastAPI runs
    on a single asyncio loop so this is fine.

    Iter 110 — Self-evicting: every check sweeps the global bucket
    map ~1% of the time and drops empty deques (idle IPs that aged
    out).  Without this, `_hits` grew unbounded per unique IP
    forever — on a busy production setup with bot scanners this
    accumulated 100k+ dead entries.
    """

    # Probability (0-1) that any given .check() also runs the
    # global janitor.  Keeps amortised cost per request near zero.
    _JANITOR_PROB = 0.01

    def __init__(self, max_calls: int, window_seconds: int):
        self.max_calls = max_calls
        self.window = window_seconds
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._janitor_count = 0

    def _client_ip(self, request: Request) -> str:
        # Prefer Cloudflare / forwarded-for headers when present.
        for h in ("cf-connecting-ip", "x-forwarded-for", "x-real-ip"):
            v = request.headers.get(h)
            if v:
                return v.split(",")[0].strip()
        return request.client.host if request.client else "anon"

    def _janitor(self, now: float) -> None:
        """Drop empty / expired buckets so the dict can't grow forever."""
        cutoff = now - self.window
        # Snapshot keys so we can mutate while iterating.
        for ip in list(self._hits.keys()):
            bucket = self._hits[ip]
            while bucket and bucket[0] < cutoff:
                bucket.popleft()
            if not bucket:
                del self._hits[ip]

    def check(self, request: Request, raise_on_limit: bool = True) -> bool:
        ip = self._client_ip(request)
        now = time.time()
        bucket = self._hits[ip]
        cutoff = now - self.window
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        # Opportunistic global sweep — runs on roughly 1 in 100 calls,
        # OR every 1000 unique IPs we've ever seen as a hard guarantee.
        self._janitor_count += 1
        if (self._janitor_count % 100 == 0) or len(self._hits) > 1000:
            self._janitor(now)
        if len(bucket) >= self.max_calls:
            if raise_on_limit:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many requests — try again in {self.window} seconds.",
                )
            return False
        bucket.append(now)
        return True


# Singleton applied to login + register
login_ip_limiter = RateLimiter(LOGIN_IP_MAX, LOGIN_IP_WINDOW_SEC)


# ---- Per-account brute-force lockout (DB-persisted) ---------------------

async def check_login_lockout(db, email: str) -> None:
    """Raise 429 if the account is currently locked.  Called BEFORE
    verifying the password so an attacker can't keep guessing."""
    doc = await db.users.find_one(
        {"email": email}, {"_id": 0, "locked_until": 1}
    )
    if not doc:
        return
    locked_until = doc.get("locked_until")
    if not locked_until:
        return
    try:
        until = datetime.fromisoformat(locked_until)
    except Exception:
        return
    if until > datetime.now(timezone.utc):
        seconds = int((until - datetime.now(timezone.utc)).total_seconds())
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=(
                f"Account temporarily locked after too many failed "
                f"attempts. Retry in {seconds // 60 + 1} min."
            ),
        )


async def record_failed_login(db, email: str) -> None:
    """Increment failed counter; lock the account for
    LOGIN_LOCK_DURATION_SEC once LOGIN_MAX_FAILS is reached."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(seconds=LOGIN_FAIL_WINDOW_SEC)
    user = await db.users.find_one(
        {"email": email}, {"_id": 0, "id": 1, "failed_logins": 1}
    )
    if not user:
        # Don't leak whether the email exists; just no-op.
        return
    fails = [
        f for f in (user.get("failed_logins") or [])
        if datetime.fromisoformat(f) > cutoff
    ]
    fails.append(now.isoformat())
    update: dict = {"failed_logins": fails}
    if len(fails) >= LOGIN_MAX_FAILS:
        update["locked_until"] = (now + timedelta(seconds=LOGIN_LOCK_DURATION_SEC)).isoformat()
    await db.users.update_one({"id": user["id"]}, {"$set": update})


async def record_successful_login(db, email: str) -> None:
    """Clear any prior failed-login counter / lockout."""
    await db.users.update_one(
        {"email": email},
        {"$unset": {"failed_logins": "", "locked_until": ""}},
    )
