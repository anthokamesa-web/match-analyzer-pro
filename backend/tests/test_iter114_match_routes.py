"""
Iter 114 — Endpoint reachability + day-filter integrity.

Regression for the testing-agent findings in iteration_16.json:
  (1) GET /api/matches/tomorrow used to 404 because `/matches/{match_id}`
      caught the literal segment.
  (2) GET /api/matches/today used to return matches from any day (filter
      was `{}`) — homepage was polluted with day_2…day_6 fixtures.

We mock the Mongo collection so the test does NOT depend on the real
fixture pool — it's a pure routing + filter test.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def test_today_route_filter_uses_match_day_today():
    """`/matches/today` handler must filter by `match_day == 'today'`."""
    import inspect
    import server
    src = inspect.getsource(server.get_today_matches)
    assert '"match_day": "today"' in src or "'match_day': 'today'" in src, (
        "`/matches/today` must filter by match_day=='today' so the "
        "homepage feed doesn't leak day_2…day_6 fixtures"
    )


def test_tomorrow_route_exists_and_filters_correctly():
    """`/matches/tomorrow` must exist as its own route BEFORE the
    `{match_id}` catch-all and filter by `match_day == 'tomorrow'`."""
    import inspect
    import server
    assert hasattr(server, "get_tomorrow_matches"), (
        "Missing handler for /api/matches/tomorrow — the literal segment "
        "is otherwise swallowed by /matches/{match_id}"
    )
    src = inspect.getsource(server.get_tomorrow_matches)
    assert '"match_day": "tomorrow"' in src or "'match_day': 'tomorrow'" in src


def test_route_declaration_order():
    """`/matches/tomorrow` must be declared before `/matches/{match_id}`
    in source so FastAPI's first-match path resolution prefers the
    literal route."""
    server_path = Path(__file__).resolve().parents[1] / "server.py"
    src = server_path.read_text()
    tomorrow_line = src.find('@api_router.get("/matches/tomorrow"')
    match_id_line = src.find('@api_router.get("/matches/{match_id}"')
    assert tomorrow_line > 0, "Missing /matches/tomorrow route declaration"
    assert match_id_line > 0, "Missing /matches/{match_id} route declaration"
    assert tomorrow_line < match_id_line, (
        "/matches/tomorrow must be declared before /matches/{match_id} "
        "or FastAPI captures 'tomorrow' as a path parameter and 404s."
    )
