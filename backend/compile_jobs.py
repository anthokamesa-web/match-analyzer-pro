"""
MongoDB-backed compile job tracker.

Replaces the in-memory _COMPILE_JOBS dict so jobs survive restarts and
can be inspected from any process.
"""

import uuid
from datetime import datetime, timezone
from typing import Dict, Optional


COLLECTION_NAME = "compile_jobs"


async def create_job(db) -> Dict:
    try:
        await db[COLLECTION_NAME].create_index(
            "queued_at_dt",
            expireAfterSeconds=7 * 24 * 3600,  # 7 days
        )
    except Exception:
        pass

    job = {
        "job_id": str(uuid.uuid4()),
        "status": "queued",
        "queued_at": datetime.now(timezone.utc).isoformat(),
        "queued_at_dt": datetime.now(timezone.utc),
    }
    await db[COLLECTION_NAME].insert_one(job)
    job.pop("_id", None)
    job.pop("queued_at_dt", None)
    return job


async def update_job(db, job_id: str, **fields) -> None:
    await db[COLLECTION_NAME].update_one(
        {"job_id": job_id},
        {"$set": fields},
    )


async def get_job(db, job_id: str) -> Optional[Dict]:
    doc = await db[COLLECTION_NAME].find_one({"job_id": job_id}, {"_id": 0, "queued_at_dt": 0})
    return doc


async def list_recent_jobs(db, limit: int = 20):
    cursor = db[COLLECTION_NAME].find({}, {"_id": 0, "queued_at_dt": 0}).sort("queued_at", -1).limit(limit)
    return [doc async for doc in cursor]
