"""Iter 209 — verify the BetsAPI Asian Handicap fallback in
`odds_fetcher.fetch_ah_lines_betsapi`.

We mock both the BetsAPI client (`get_b365_client` → `find_event_by_teams`)
and the raw HTTP call to `/v3/event/odds_summary` and assert the parser
emits the canonical ``{line: {home_odds, away_odds}}`` shape across the
multiple shapes BetsAPI actually ships.
"""
from __future__ import annotations

import os
import sys
import pathlib
from unittest.mock import MagicMock, patch

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class _Resp:
    def __init__(self, status_code: int, payload: dict):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _patched_client():
    """Return a fake B365APIClient that always matches the requested teams."""
    fake = MagicMock()
    fake.find_event_by_teams.return_value = {"id": "9999999"}
    return fake


def test_betsapi_ah_parses_bet365_main_lines_shape():
    """Bet365 ships AH under market id ``1_2`` with a ``main_lines`` array."""
    from odds_fetcher import fetch_ah_lines_betsapi

    payload = {
        "success": 1,
        "results": {
            "Bet365": {
                "odds": {
                    "1_2": {
                        "main_lines": [
                            {"handicap": "-0.5", "home_od": "2.10", "away_od": "1.80"},
                            {"handicap": "0", "home_od": "1.95", "away_od": "1.95"},
                            {"handicap": "0.25", "home_od": "1.80", "away_od": "2.10"},
                        ]
                    }
                }
            }
        },
    }

    with patch.dict(os.environ, {"B365_TOKEN": "test_token"}), \
         patch("b365_api.get_b365_client", return_value=_patched_client()), \
         patch("odds_fetcher.requests.get", return_value=_Resp(200, payload)):
        out = fetch_ah_lines_betsapi("Coritiba", "Bahia")

    assert out is not None, "fetch should have returned a dict"
    assert -0.5 in out and out[-0.5]["home_odds"] == 2.10
    assert 0.0 in out and out[0.0]["home_odds"] == 1.95
    assert 0.25 in out and out[0.25]["away_odds"] == 2.10


def test_betsapi_ah_averages_across_bookmakers():
    """Multiple bookmakers shipping the same line should average."""
    from odds_fetcher import fetch_ah_lines_betsapi

    payload = {
        "success": 1,
        "results": {
            "Bet365": {
                "odds": {
                    "1_2": {"main_lines": [
                        {"handicap": "-0.5", "home_od": "2.00", "away_od": "1.90"}
                    ]}
                }
            },
            "Pinnacle": {
                "odds": {
                    "1_2": {"main_lines": [
                        {"handicap": "-0.5", "home_od": "2.10", "away_od": "1.80"}
                    ]}
                }
            },
        },
    }
    with patch.dict(os.environ, {"B365_TOKEN": "tk"}), \
         patch("b365_api.get_b365_client", return_value=_patched_client()), \
         patch("odds_fetcher.requests.get", return_value=_Resp(200, payload)):
        out = fetch_ah_lines_betsapi("A", "B")

    assert out is not None
    # (2.00 + 2.10) / 2 = 2.05  /  (1.90 + 1.80) / 2 = 1.85
    assert out[-0.5]["home_odds"] == 2.05
    assert out[-0.5]["away_odds"] == 1.85


def test_betsapi_ah_falls_through_alt_market_keys():
    """Some books expose AH under ``asian_handicap`` or ``ah`` directly."""
    from odds_fetcher import fetch_ah_lines_betsapi

    payload = {
        "success": 1,
        "results": {
            "SomeBook": {
                "odds": {
                    "asian_handicap": {
                        "lines": [
                            {"handicap": "+1.0", "home_od": "1.50", "away_od": "2.60"}
                        ]
                    }
                }
            }
        },
    }
    with patch.dict(os.environ, {"B365_TOKEN": "tk"}), \
         patch("b365_api.get_b365_client", return_value=_patched_client()), \
         patch("odds_fetcher.requests.get", return_value=_Resp(200, payload)):
        out = fetch_ah_lines_betsapi("A", "B")

    assert out is not None
    assert 1.0 in out
    assert out[1.0]["home_odds"] == 1.50


def test_betsapi_ah_returns_none_when_no_token():
    from odds_fetcher import fetch_ah_lines_betsapi
    with patch.dict(os.environ, {"B365_TOKEN": ""}, clear=False):
        os.environ.pop("B365_TOKEN", None)
        assert fetch_ah_lines_betsapi("A", "B") is None


def test_betsapi_ah_returns_none_when_event_not_found():
    from odds_fetcher import fetch_ah_lines_betsapi
    fake = MagicMock()
    fake.find_event_by_teams.return_value = None
    with patch.dict(os.environ, {"B365_TOKEN": "tk"}), \
         patch("b365_api.get_b365_client", return_value=fake):
        assert fetch_ah_lines_betsapi("A", "B") is None


def test_betsapi_ah_returns_none_when_api_returns_error_status():
    from odds_fetcher import fetch_ah_lines_betsapi
    with patch.dict(os.environ, {"B365_TOKEN": "tk"}), \
         patch("b365_api.get_b365_client", return_value=_patched_client()), \
         patch("odds_fetcher.requests.get", return_value=_Resp(500, {})):
        assert fetch_ah_lines_betsapi("A", "B") is None


def test_betsapi_ah_returns_none_when_no_lines_present():
    from odds_fetcher import fetch_ah_lines_betsapi
    payload = {"success": 1, "results": {"Bet365": {"odds": {"1_x2": {}}}}}
    with patch.dict(os.environ, {"B365_TOKEN": "tk"}), \
         patch("b365_api.get_b365_client", return_value=_patched_client()), \
         patch("odds_fetcher.requests.get", return_value=_Resp(200, payload)):
        assert fetch_ah_lines_betsapi("A", "B") is None
