"""Park a league URL only after 2 consecutive 'Page not found' hits."""
import asyncio
import time

import betway_availability as ba


class _FakePage:
    def __init__(self, not_found: bool):
        self.not_found = not_found

    async def goto(self, *a, **k):
        return None

    async def evaluate(self, js, *a):
        if "Page not found" in js:
            return self.not_found
        return None

    async def _noop(self, *a, **k):
        return None


async def _run(page, path="/sports/grp/soccer/x/y"):
    # short-circuit everything after the not-found check
    async def _scrub(_p):
        raise RuntimeError("stop")
    orig = ba._scrub_overlays
    ba._scrub_overlays = _scrub
    orig_sleep = ba.asyncio.sleep
    async def _fast(*a, **k):
        return None
    ba.asyncio.sleep = _fast
    try:
        try:
            return await ba._scrape_one_league(page, "x league", path)
        except RuntimeError:
            return "passed-not-found-check"
    finally:
        ba._scrub_overlays = orig
        ba.asyncio.sleep = orig_sleep


def _reset(path):
    ba._CACHE.setdefault("nf_counts", {}).pop(path, None)
    ba._CACHE.setdefault("dead_paths", {}).pop(path, None)


def test_single_not_found_does_not_park():
    p = "/sports/grp/soccer/x/y"
    _reset(p)
    assert asyncio.run(_run(_FakePage(True), p)) == []
    assert ba._CACHE["nf_counts"][p] == 1
    assert p not in ba._CACHE["dead_paths"]


def test_second_consecutive_not_found_parks():
    p = "/sports/grp/soccer/x/y"
    _reset(p)
    asyncio.run(_run(_FakePage(True), p))
    asyncio.run(_run(_FakePage(True), p))
    assert p in ba._CACHE["dead_paths"]
    assert time.time() - ba._CACHE["dead_paths"][p] < 5


def test_real_page_resets_strikes():
    p = "/sports/grp/soccer/x/y"
    _reset(p)
    asyncio.run(_run(_FakePage(True), p))
    assert asyncio.run(_run(_FakePage(False), p)) == "passed-not-found-check"
    assert p not in ba._CACHE["nf_counts"]
