"""
Iter 110 — `/api/elite-leagues/week` budget contract.

Production was returning 502s on this endpoint when the prediction
cache was cold: inline-generating 10+ predictions in series/parallel
exceeded nginx's 60s gateway timeout.  The fix caps inline generation
at MAX_INLINE=2 with a 12s per-call budget; the rest are deferred to
a background asyncio task.

These tests pin the contract by inspecting the source of the endpoint
so future refactors can't silently regress.
"""

import re


def test_elite_week_caps_inline_generation_to_two():
    with open("/app/backend/server.py", "r", encoding="utf-8") as f:
        src = f.read()
    # Find the elite-week endpoint block
    start = src.find("@api_router.get(\"/elite-leagues/week\")")
    assert start != -1
    end = src.find("@api_router.get", start + 1)
    block = src[start:end]
    m = re.search(r"MAX_INLINE\s*=\s*(\d+)", block)
    assert m, "MAX_INLINE not declared in elite-week handler"
    val = int(m.group(1))
    assert val <= 3, (
        f"MAX_INLINE={val} is too high — inline generations risk "
        "blowing past nginx's 60s gateway timeout on cold cache."
    )


def test_elite_week_has_per_call_budget():
    with open("/app/backend/server.py", "r", encoding="utf-8") as f:
        src = f.read()
    start = src.find("@api_router.get(\"/elite-leagues/week\")")
    end = src.find("@api_router.get", start + 1)
    block = src[start:end]

    assert "asyncio.wait_for" in block, (
        "Inline gen no longer uses asyncio.wait_for — a single stuck "
        "API call can blow up the whole response."
    )
    m = re.search(r"PER_CALL_BUDGET\s*=\s*([\d.]+)", block)
    assert m, "PER_CALL_BUDGET constant missing"
    budget = float(m.group(1))
    assert budget <= 15.0, f"Per-call budget too generous: {budget}s"


def test_elite_week_defers_overflow_to_background_task():
    with open("/app/backend/server.py", "r", encoding="utf-8") as f:
        src = f.read()
    start = src.find("@api_router.get(\"/elite-leagues/week\")")
    end = src.find("@api_router.get", start + 1)
    block = src[start:end]

    assert "background_targets" in block, "background_targets list missing"
    assert "asyncio.create_task(_bg_gen())" in block, (
        "Background generation task is no longer scheduled — overflow "
        "predictions will never be filled in."
    )


if __name__ == "__main__":
    import pytest
    pytest.main([__file__, "-v"])
