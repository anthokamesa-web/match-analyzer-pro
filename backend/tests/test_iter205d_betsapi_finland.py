"""Iter 205d — BetsAPI Finland discovery tests.

Validates:
* `_is_finland_event` recognises BetsAPI's "Finland *" league names + cc=fi
* `discover_finland_events` excludes events already covered by API-Sports
* `build_snapshot_from_event` produces a usable MatchSnapshot with the
  fixture_id offset and proper league.country tag so downstream Finland
  detection in `is_finland_fixture` keeps working.
"""
from unittest.mock import patch

from betsapi_finland_discovery import (
    BETS_FIXTURE_OFFSET,
    _is_finland_event,
    build_snapshot_from_event,
    discover_finland_events,
)
from gold_finland_engine import is_finland_fixture


def _event(eid, league_name, home, away, *, cc=None, minute=33, score="1-0",
           tt="1"):
    return {
        "id": str(eid),
        "cc": cc,
        "league": {"id": 1, "name": league_name},
        "home": {"id": "100", "name": home},
        "away": {"id": "200", "name": away},
        "timer": {"tm": minute, "tt": tt},
        "ss": score,
        "scores": {},
        "time_status": "2",
    }


class TestIsFinlandEvent:
    def test_country_code_fi(self):
        assert _is_finland_event(_event(1, "X League", "A", "B", cc="fi"))

    def test_finland_prefix(self):
        assert _is_finland_event(_event(1, "Finland Kolmonen", "Kumu", "KoPa"))
        assert _is_finland_event(_event(1, "Finland U21 League", "x", "y"))
        assert _is_finland_event(_event(1, "Finland Kakkonen Group A", "x", "y"))

    def test_marker_in_name(self):
        assert _is_finland_event(_event(1, "Veikkausliiga", "x", "y"))
        assert _is_finland_event(_event(1, "Ykkosliiga", "x", "y"))

    def test_rejects_non_finland(self):
        assert not _is_finland_event(_event(1, "Premier League", "x", "y", cc="en"))
        assert not _is_finland_event(_event(1, "Allsvenskan", "x", "y", cc="se"))


class TestDiscoverFinlandEvents:
    def test_dedup_against_api_sports(self):
        events = [
            _event(11614667, "Finland Kolmonen", "Kumu", "KoPa"),
            _event(11172081, "Finland Veikkausliiga", "FC Ilves", "TPS"),
            _event(11172082, "Premier League", "Arsenal", "Chelsea"),  # excluded
        ]
        with patch(
            "betsapi_live_stats._fetch_inplay",
            return_value=events,
        ):
            # The pair "FC Ilves vs TPS" is already in API-Sports.
            extras = discover_finland_events(
                exclude_team_pairs={("fc ilves", "tps")},
            )
        names = [(ev["home"]["name"], ev["away"]["name"]) for ev in extras]
        assert ("Kumu", "KoPa") in names
        assert ("FC Ilves", "TPS") not in names
        assert ("Arsenal", "Chelsea") not in names

    def test_reversed_home_away_also_dedupes(self):
        events = [
            _event(11614667, "Finland Kolmonen", "Kumu", "KoPa"),
        ]
        with patch(
            "betsapi_live_stats._fetch_inplay",
            return_value=events,
        ):
            # API-Sports listed them reversed.
            extras = discover_finland_events(
                exclude_team_pairs={("kopa", "kumu")},
            )
        assert extras == []


class TestBuildSnapshot:
    def test_builds_with_offset_and_finland_tag(self):
        ev = _event(11614667, "Finland Kolmonen", "Kumu", "KoPa",
                    minute=74, score="0-2", tt="2")
        # Force the BetsAPI stats lookup to return empty (no extra HTTP)
        with patch(
            "betsapi_live_stats._fetch_event_stats",
            return_value={},
        ):
            snap = build_snapshot_from_event(ev)
        assert snap is not None
        assert snap.fixture_id == BETS_FIXTURE_OFFSET + 11614667
        assert snap.home_team == "Kumu" and snap.away_team == "KoPa"
        assert snap.score_home == 0 and snap.score_away == 2
        assert snap.minute == 74
        assert snap.status == "2H"
        # League stamped with country=Finland so downstream classifier works.
        assert getattr(snap, "league", {})["country"] == "Finland"
        # `is_finland_fixture` recognises the synthetic row.
        assert is_finland_fixture({"league": snap.league})  # type: ignore[attr-defined]
        assert snap.data_source == "betsapi"  # type: ignore[attr-defined]

    def test_rejects_event_without_id(self):
        ev = _event("", "Finland Kolmonen", "Kumu", "KoPa")
        ev["id"] = None
        snap = build_snapshot_from_event(ev)
        assert snap is None
