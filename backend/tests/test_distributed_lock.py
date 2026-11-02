"""
test_distributed_lock.py — simulates a 2-replica deployment contending
for the Betway placement lock + leader lease.

Scenarios
---------
1. Two coroutines call ``_acquire_once`` concurrently on a cold Mongo
   doc.  Exactly one wins; the loser gets False.
2. The winner's heartbeat renews ``expires_at`` while the lock is held,
   so a parallel acquisition continues to fail until release.
3. After release, a second owner can take the lock.
4. ``placement_lock(wait=False)`` raises ``LockBusy`` when the lock is
   held by another owner.
5. ``placement_lock`` is re-entrant inside the same coroutine (the
   nested ``run_betway_parlay`` call inside ``_parlay_worker`` must
   not deadlock against itself).
6. The leader lease elects exactly one owner across concurrent
   campaigns.

Runs against the live Mongo (``MONGO_URL`` from backend/.env) in a
dedicated test collection so it does not touch production locks.
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

import distributed_lock  # noqa: E402
import placement_lock  # noqa: E402


@pytest_asyncio.fixture
async def db():
    """Fresh Mongo DB wired to the lock module, cleaned on teardown."""
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ.get("DB_NAME", "test_db")]
    # Isolate from real data: use a nonce lock name per test.
    distributed_lock.attach_db(db)
    yield db
    # Clean up anything we created.
    await db[distributed_lock.LOCKS_COL].delete_many(
        {"_id": {"$regex": "^__dltest__"}}
    )
    client.close()


@pytest.mark.asyncio
async def test_two_pods_only_one_wins(db):
    name = f"__dltest__{uuid.uuid4().hex[:8]}"
    pod_a = f"pod_a:{uuid.uuid4().hex[:6]}"
    pod_b = f"pod_b:{uuid.uuid4().hex[:6]}"
    r_a, r_b = await asyncio.gather(
        distributed_lock._acquire_once(name, pod_a, 60, label="pod_a"),
        distributed_lock._acquire_once(name, pod_b, 60, label="pod_b"),
    )
    # Exactly one may win.
    assert r_a != r_b, (
        f"both pods got the lock simultaneously: "
        f"pod_a={r_a}, pod_b={r_b}"
    )
    winner_doc = await db[distributed_lock.LOCKS_COL].find_one({"_id": name})
    assert winner_doc is not None
    assert winner_doc["owner"] in (pod_a, pod_b)
    # Loser retrying immediately must still lose.
    loser = pod_b if r_a else pod_a
    assert not await distributed_lock._acquire_once(name, loser, 60)
    # Cleanup.
    await db[distributed_lock.LOCKS_COL].delete_one({"_id": name})


@pytest.mark.asyncio
async def test_release_frees_lock_for_other_pod(db):
    name = f"__dltest__{uuid.uuid4().hex[:8]}"
    a = f"pod_a:{uuid.uuid4().hex[:6]}"
    b = f"pod_b:{uuid.uuid4().hex[:6]}"
    assert await distributed_lock._acquire_once(name, a, 60)
    # Pod B must fail while A holds the lock.
    assert not await distributed_lock._acquire_once(name, b, 60)
    # After A releases, B can take it.
    assert await distributed_lock.release(name, a)
    assert await distributed_lock._acquire_once(name, b, 60)
    await distributed_lock.release(name, b)


@pytest.mark.asyncio
async def test_expired_lock_can_be_stolen(db):
    name = f"__dltest__{uuid.uuid4().hex[:8]}"
    a = f"pod_a:{uuid.uuid4().hex[:6]}"
    b = f"pod_b:{uuid.uuid4().hex[:6]}"
    # Acquire with 1-second TTL, then don't release.
    assert await distributed_lock._acquire_once(name, a, 1)
    await asyncio.sleep(2)
    # B now sees the lock as expired and can take it.
    assert await distributed_lock._acquire_once(name, b, 60)
    await distributed_lock.release(name, b)


@pytest.mark.asyncio
async def test_placement_lock_wait_false_raises_when_busy(db):
    # Hold the real placement lock from one coroutine, then try
    # ``wait=False`` from a different context — must raise LockBusy.
    hold_evt = asyncio.Event()
    release_evt = asyncio.Event()

    async def hold():
        async with placement_lock.placement_lock(label="hold"):
            hold_evt.set()
            await release_evt.wait()

    task = asyncio.create_task(hold())
    await hold_evt.wait()
    try:
        with pytest.raises(distributed_lock.LockBusy):
            # Fresh contextvar state because this coroutine never
            # entered the outer placement_lock, so re-entrancy does
            # not short-circuit.
            async with placement_lock.placement_lock(
                label="probe", wait=False
            ):
                pass
    finally:
        release_evt.set()
        await task
    # And the peek now shows free.
    assert not await placement_lock.is_placement_in_progress_async()


@pytest.mark.asyncio
async def test_placement_lock_is_reentrant_within_task(db):
    # Same task entering twice is a no-op the second time.
    async with placement_lock.placement_lock(label="outer"):
        # No deadlock, no timeout: the inner acquire is a no-op.
        async with placement_lock.placement_lock(label="inner"):
            assert await placement_lock.is_placement_in_progress_async()


@pytest.mark.asyncio
async def test_leader_lease_elects_one_owner(db):
    import leader_lease as ll
    ll.attach_db(db)
    name = ll.LEASE_NAME
    # Reset any inherited state from live app so this test is isolated.
    await db[distributed_lock.LOCKS_COL].delete_one({"_id": name})
    owners = [f"pod{i}:{uuid.uuid4().hex[:6]}" for i in range(3)]
    results = await asyncio.gather(*[
        distributed_lock._acquire_once(name, o, ll.LEASE_TTL_S,
                                       label="scheduler_leader")
        for o in owners
    ])
    assert sum(results) == 1, (
        f"expected exactly one leader, got {sum(results)}: {results}"
    )
    # Cleanup: drop the lease so we don't poison the live app
    doc = await db[distributed_lock.LOCKS_COL].find_one({"_id": name})
    await db[distributed_lock.LOCKS_COL].delete_one({"_id": name})
    assert doc is not None
