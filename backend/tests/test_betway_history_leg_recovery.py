"""Placed-bet history: Bet Slip legs recover their match from the slip's selections."""
import asyncio
import sys

sys.path.insert(0, "/app/backend")

from parlay_tracker import enrich_slip, _load_match, _load_outcome  # noqa: E402
from routes.betway_routes import _normalise_slip_legs  # noqa: E402


class _Col:
    def __init__(self, docs):
        self.docs = docs

    async def find_one(self, q, proj=None):
        for d in self.docs:
            if all(d.get(k) == v for k, v in q.items()):
                return dict(d)
        return None


class _DB:
    def __init__(self, matches, results=()):
        self.matches = _Col(list(matches))
        self.prediction_results = _Col(list(results))


def _placed(idx, home, away, market, pick):
    # Real shape written by betway_automation (no match_id / fixture_id).
    return {
        "idx": idx, "home_team": home, "away_team": away, "league": "Premier League",
        "country": "England", "market_label": market, "pick": pick,
        "event_url": "https://www.betway.com/event/x", "clicked_outcome_name": pick,
        "clicked_outcome_position": 0, "clicked_outcome_label": pick,
        "clicked_button_text": f"{pick} -120", "clicked_button_odds": "-120",
    }


def _sel(fid, home, away, market, pick):
    return {"match_id": str(fid), "home_team": home, "away_team": away,
            "market_label": market, "pick": pick, "odds": 1.8}


MATCHES = [
    {"id": "3b0c6a8e-uuid-ft", "fixture_id": 1528026, "status": "FT",
     "goals_home": 2, "goals_away": 0, "ht_home": 1, "ht_away": 0},
    {"id": "9f1d-uuid-lost", "fixture_id": 1528027, "status": "FT",
     "goals_home": 0, "goals_away": 1, "ht_home": 0, "ht_away": 0},
    {"id": "77aa-uuid-live", "fixture_id": 1528028, "status": "2H", "minute": 63,
     "goals_home": 1, "goals_away": 1},
]

SLIP = {
    "selections": [
        _sel(1528026, "Leeds", "Everton", "Match Winner", "Home"),
        _sel(1528027, "Fulham", "Brentford", "Match Winner", "Home"),
        _sel(1528028, "Wolves", "Burnley", "Over/Under 2.5", "Over 2.5"),
    ],
    "placed_selections": [
        _placed(0, "Leeds", "Everton", "Match Winner", "Home"),
        _placed(1, "Fulham", "Brentford", "Match Winner", "Home"),
        _placed(2, "Wolves", "Burnley", "Over/Under 2.5", "Over 2.5"),
    ],
}


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_normaliser_recovers_match_by_idx_and_sets_fixture_id():
    legs = _normalise_slip_legs(SLIP)
    assert [lg["match_id"] for lg in legs] == ["1528026", "1528027", "1528028"]
    assert [lg["fixture_id"] for lg in legs] == [1528026, 1528027, 1528028]
    assert legs[0]["odds"] == "-120"


def test_normaliser_falls_back_to_teams_market_pick_when_idx_points_elsewhere():
    # Pre-flight dropped a leg: idx refers to kept_selections, which is missing here.
    slip = {
        "selections": [
            _sel(1111, "Other", "Team", "Match Winner", "Away"),
            _sel(1528028, "Wolves", "Burnley", "Over/Under 2.5", "Over 2.5"),
        ],
        "placed_selections": [_placed(0, "Wolves", "Burnley", "Over/Under 2.5", "Over 2.5")],
    }
    legs = _normalise_slip_legs(slip)
    assert legs[0]["fixture_id"] == 1528028


def test_normaliser_prefers_kept_selections_for_idx():
    slip = {
        "selections": [_sel(1111, "Other", "Team", "Match Winner", "Away"),
                       _sel(1528027, "Fulham", "Brentford", "Match Winner", "Home")],
        "kept_selections": [_sel(1528027, "Fulham", "Brentford", "Match Winner", "Home")],
        "placed_selections": [_placed(0, "Fulham", "Brentford", "Match Winner", "Home")],
    }
    assert _normalise_slip_legs(slip)[0]["fixture_id"] == 1528027


def test_history_legs_show_won_lost_live_not_unknown():
    db = _DB(MATCHES)
    slip = {"legs": _normalise_slip_legs(SLIP)}
    _run(enrich_slip(db, slip))
    trackers = [lg["tracker"] for lg in slip["legs"]]
    assert trackers == ["hit", "miss", "live"]
    assert slip["legs"][2]["score_home"] == 1 and slip["legs"][2]["minute"] == 63
    assert "unknown" not in trackers and "pending" not in trackers


def test_tracker_numeric_match_id_falls_back_to_fixture_id():
    db = _DB(MATCHES, [{"fixture_id": 1528026, "results": [
        {"market_label": "Match Winner", "prediction": "Home", "outcome": True}]}])
    m = _run(_load_match(db, "1528026", None))
    assert m and m["id"] == "3b0c6a8e-uuid-ft"
    assert _run(_load_outcome(db, "1528026", None, "Match Winner", "Home")) is True
    # A UUID match_id that misses must not be coerced.
    assert _run(_load_match(db, "no-such-uuid", None)) is None


def test_old_slip_without_selections_still_unknown_shape():
    legs = _normalise_slip_legs({"placed_selections": [_placed(0, "A", "B", "Match Winner", "Home")]})
    assert legs[0]["match_id"] is None and legs[0]["fixture_id"] is None
