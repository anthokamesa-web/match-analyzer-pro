"""
Iter 110 — In-memory WebSocket broker for real-time live-match events.

Replaces (augments, really — the 60-second push cron stays for the
"tab closed" path) the polling cadence of `LivePushNotifier` with a
sub-second pub/sub channel.

Design:
- A single `ws_broker` instance holds the set of connected clients.
- `_process_live_match` (web_push.py) calls `await ws_broker.broadcast(event)`
  for every detected goal / kickoff / HT / FT / red-card event.
- Clients subscribe via `/api/ws/live-events` and receive each event as
  a JSON envelope.  They are responsible for filtering (followed teams,
  current match-detail page, goals-wall ticker, etc.).
- No persistence — if a client is disconnected during a goal, it simply
  catches up on the next poll loop.  The event store-of-truth remains
  `db.live_match_state`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Set

from fastapi import WebSocket

logger = logging.getLogger("ndakubet.ws_broker")


class LiveEventsBroker:
    """Lightweight pub/sub broker.  One instance per process."""

    def __init__(self) -> None:
        self._clients: Set[WebSocket] = set()
        # Single asyncio.Lock guards mutations to `_clients`.  Not
        # required for the actual send (per-client) but the membership
        # set must be modified atomically.
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)
        logger.info(f"ws-broker: client connected ({len(self._clients)} total)")

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)
        logger.info(f"ws-broker: client disconnected ({len(self._clients)} total)")

    async def broadcast(self, event: Dict[str, Any]) -> int:
        """Fan out `event` to every connected client.

        Returns the number of successful deliveries.  Failed sends are
        silently dropped from the client set so the next broadcast
        iteration is clean.
        """
        if not self._clients:
            return 0

        text = json.dumps(event, default=str)

        # Snapshot the client set so we can iterate without holding the
        # lock during async sends.
        async with self._lock:
            snapshot = list(self._clients)

        dead: list = []
        sent = 0
        for client in snapshot:
            try:
                await client.send_text(text)
                sent += 1
            except Exception as e:
                logger.debug(f"ws-broker: send failed, marking dead: {e}")
                dead.append(client)

        if dead:
            async with self._lock:
                for d in dead:
                    self._clients.discard(d)

        return sent

    @property
    def client_count(self) -> int:
        return len(self._clients)


# Module-level singleton — imported by both the WS endpoint and the
# web-push goal-detection loop.
ws_broker = LiveEventsBroker()
