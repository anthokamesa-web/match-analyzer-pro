"""
Iter 110 — WebSocket broker + live-events fan-out tests.

Repo doesn't install pytest-asyncio, so each test wraps its async logic
in `asyncio.run()`.
"""

import asyncio
import json
import pytest


class FakeWebSocket:
    """Minimal stand-in for a Starlette WebSocket — enough for broker tests."""

    def __init__(self, *, fail_after=None):
        self.accepted = False
        self.sent = []
        self._fail_after = fail_after

    async def accept(self):
        self.accepted = True

    async def send_text(self, text):
        if self._fail_after is not None and len(self.sent) >= self._fail_after:
            raise RuntimeError("simulated send failure")
        self.sent.append(text)


def test_broker_connect_disconnect_tracks_clients():
    from ws_broker import LiveEventsBroker

    async def _run():
        b = LiveEventsBroker()
        assert b.client_count == 0
        a, c = FakeWebSocket(), FakeWebSocket()
        await b.connect(a)
        await b.connect(c)
        assert b.client_count == 2
        assert a.accepted and c.accepted
        await b.disconnect(a)
        assert b.client_count == 1
        await b.disconnect(c)
        assert b.client_count == 0

    asyncio.run(_run())


def test_broker_broadcast_to_multiple_clients():
    from ws_broker import LiveEventsBroker

    async def _run():
        b = LiveEventsBroker()
        clients = [FakeWebSocket() for _ in range(3)]
        for c in clients:
            await b.connect(c)
        delivered = await b.broadcast({"type": "goal", "fid": 1})
        assert delivered == 3
        for c in clients:
            assert len(c.sent) == 1
            assert "goal" in c.sent[0]

    asyncio.run(_run())


def test_broker_prunes_dead_clients():
    from ws_broker import LiveEventsBroker

    async def _run():
        b = LiveEventsBroker()
        healthy = FakeWebSocket()
        broken = FakeWebSocket(fail_after=0)
        await b.connect(healthy)
        await b.connect(broken)
        assert b.client_count == 2
        delivered = await b.broadcast({"type": "kickoff"})
        assert delivered == 1
        assert b.client_count == 1

    asyncio.run(_run())


def test_broker_broadcast_with_no_clients_is_noop():
    from ws_broker import LiveEventsBroker

    async def _run():
        b = LiveEventsBroker()
        delivered = await b.broadcast({"type": "goal"})
        assert delivered == 0

    asyncio.run(_run())


def test_event_detection_fires_goal_with_zero_followers(monkeypatch):
    """Goal-detection runs even when no users follow either team — the
    WS broadcast still goes out so the public ticker / match-page can
    react in real-time."""
    import ws_broker
    from ws_broker import LiveEventsBroker

    async def _run():
        test_broker = LiveEventsBroker()
        monkeypatch.setattr(ws_broker, "ws_broker", test_broker)

        fake_client = FakeWebSocket()
        await test_broker.connect(fake_client)

        class FakeColl:
            def __init__(self):
                self._data = {}

            async def find_one(self, q, _proj=None):
                return self._data.get(q.get("fixture_id"))

            async def update_one(self, q, upd, upsert=False):
                self._data[q.get("fixture_id")] = upd.get("$set", {})

        class FakeDB:
            live_match_state = FakeColl()
            push_subscriptions = FakeColl()

        db = FakeDB()
        await db.live_match_state.update_one(
            {"fixture_id": 999},
            {"$set": {"fixture_id": 999, "score": {"home": 0, "away": 0},
                      "status": "1H", "kickoff_alerted": True}},
            upsert=True,
        )

        match = {
            "fixture_id": 999,
            "home_team": {"id": 11, "name": "Aston Villa", "logo": ""},
            "away_team": {"id": 22, "name": "Forest", "logo": ""},
            "league": {"name": "Premier League", "country": "England"},
            "status": "1H", "minute": 32,
            "score": {"home": 1, "away": 0},
            "red_cards": {"home": 0, "away": 0},
        }

        from web_push import _process_live_match
        await _process_live_match(db, match, followers_by_team={})
        await asyncio.sleep(0)

        assert fake_client.sent, f"No ws events delivered"
        goals = [json.loads(s) for s in fake_client.sent if '"goal"' in s]
        assert goals, f"No goal event delivered (got {fake_client.sent})"
        g = goals[0]
        assert g["fixture_id"] == 999
        assert g["scorer_team_name"] == "Aston Villa"
        assert g["scorer_side"] == "home"
        assert g["score"] == {"home": 1, "away": 0}

    asyncio.run(_run())


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
