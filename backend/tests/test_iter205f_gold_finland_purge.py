"""Iter 205f — verify that finished Finnish matches drop off Gold Finland
immediately (and stale rows whose match disappeared from both provider
live lists fall off too).

Pure-logic test: simulates a poll cycle by populating the cache and
calling the purge helper that the poller invokes.  We don't exercise
the full async poller (that needs a real API key + httpx fixtures);
instead we lift the deletion query out and prove it removes the
expected rows.
"""
import asyncio
import pytest


def _run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class FakeCollection:
    def __init__(self):
        self.docs = []

    def find(self, *_a, **_kw):
        cursor = self

        class FakeCursor:
            def __init__(self, parent):
                self._parent = parent

            def sort(self, *_a, **_kw):
                return self

            async def to_list(self, length=None):
                return [dict(d) for d in self._parent.docs]

        return FakeCursor(cursor)

    async def delete_many(self, query):
        ids = query.get("fixture_id", {}).get("$in", [])
        before = len(self.docs)
        self.docs = [d for d in self.docs if d.get("fixture_id") not in ids]
        return type("R", (), {"deleted_count": before - len(self.docs)})()


class FakeDB:
    def __init__(self):
        self.collections = {"live_next_goal_last": FakeCollection()}

    def __getitem__(self, name):
        return self.collections[name]


@pytest.fixture
def db():
    fake = FakeDB()
    cache = fake.collections["live_next_goal_last"]
    cache.docs = [
        # Finished Finnish match — must be purged.
        {"fixture_id": 1, "league": {"name": "Veikkausliiga", "country": "Finland"},
         "status": "2H", "home_team": "HJK", "away_team": "KuPS"},
        # Live Finnish match still in this cycle's seen set — kept.
        {"fixture_id": 2, "league": {"name": "Kolmonen", "country": "Finland"},
         "status": "1H", "home_team": "Kumu", "away_team": "KoPa"},
        # Stale Finnish match (provider stopped reporting it) — must be purged.
        {"fixture_id": 3, "league": {"name": "Ykkönen", "country": "Finland"},
         "status": "2H", "home_team": "JIPPO", "away_team": "KäPa"},
        # Non-Finland row — must NOT be touched by the purge.
        {"fixture_id": 4, "league": {"name": "Premier League", "country": "England"},
         "status": "2H", "home_team": "Arsenal", "away_team": "Chelsea"},
    ]
    return fake


async def _simulate_purge(db, *, seen_finland_ids: set, finished_ids: set):
    """Inline equivalent of the purge block in _poll_once — kept here so
    the assertion is hermetic (no real DB / API calls)."""
    from gold_finland_engine import is_finland_fixture
    fin_rows = await db["live_next_goal_last"].find().to_list(length=None)
    stale_ids = list(finished_ids)
    for r in fin_rows:
        if not is_finland_fixture(r):
            continue
        fid = r.get("fixture_id")
        if fid is None or fid in seen_finland_ids:
            continue
        stale_ids.append(fid)
    if stale_ids:
        await db["live_next_goal_last"].delete_many(
            {"fixture_id": {"$in": stale_ids}}
        )
    return stale_ids


def test_finished_finnish_matches_purged(db):
    # Cycle saw fixture 2 live; fixture 1 ended (FT) so it's flagged
    # explicitly; fixture 3 didn't appear at all (stale); fixture 4
    # is non-Finland and outside this purge's scope.
    purged = _run(_simulate_purge(
        db, seen_finland_ids={2}, finished_ids={1},
    ))
    assert set(purged) == {1, 3}
    remaining_ids = [d["fixture_id"] for d in db["live_next_goal_last"].docs]
    assert 1 not in remaining_ids   # FT'd Veikkausliiga gone
    assert 3 not in remaining_ids   # stale Ykkönen gone
    assert 2 in remaining_ids       # still-live Kolmonen kept
    assert 4 in remaining_ids       # non-Finland row untouched


def test_no_purge_when_all_finland_seen(db):
    purged = _run(_simulate_purge(
        db, seen_finland_ids={1, 2, 3}, finished_ids=set(),
    ))
    assert purged == []
    assert len(db["live_next_goal_last"].docs) == 4


def test_explicit_finished_set_purges_even_when_seen(db):
    """If the poller observes status=FT/AET/PEN, the row must die
    regardless of being in the seen set (the seen-set only protects
    rows still actively in-play)."""
    purged = _run(_simulate_purge(
        db, seen_finland_ids={1, 2, 3}, finished_ids={1},
    ))
    assert 1 in purged
    remaining_ids = [d["fixture_id"] for d in db["live_next_goal_last"].docs]
    assert 1 not in remaining_ids
