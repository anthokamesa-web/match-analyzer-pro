"""Double Chance legs grade hit/miss (never void) in the leg tracker and the accuracy grader."""
import asyncio
import sys

import pytest

sys.path.insert(0, "/app/backend")

from accuracy_tracker import _evaluate_prediction  # noqa: E402
from double_chance import classify_double_chance  # noqa: E402
from parlay_tracker import _judge_from_score, _match_result_row  # noqa: E402

SCORES = [(2, 1), (1, 1), (0, 2)]
# pick -> expected result at 2-1, 1-1, 0-2
CASES = {
    "Home Win or Draw": (True, True, False),
    "Away Win or Draw": (False, True, True),
    "1X": (True, True, False),
    "X2": (False, True, True),
    "12": (True, False, True),
    "Chelsea or Draw": (True, True, False),
    "Draw or Arsenal": (False, True, True),
    "Chelsea or Arsenal": (True, False, True),
}


@pytest.mark.parametrize("pick,expected", CASES.items())
def test_leg_tracker_double_chance(pick, expected):
    for (hg, ag), want in zip(SCORES, expected):
        got = _judge_from_score(hg, ag, "Double Chance", pick, home_team="Chelsea", away_team="Arsenal")
        assert got is want, f"{pick} @ {hg}-{ag}: {got}"


@pytest.mark.parametrize("pick,expected", CASES.items())
def test_accuracy_grader_double_chance(pick, expected):
    for (hg, ag), want in zip(SCORES, expected):
        got = _evaluate_prediction({"market_type": "Double Chance", "prediction": pick}, hg, ag,
                                   home_team="Chelsea", away_team="Arsenal")
        assert got is want, f"{pick} @ {hg}-{ag}: {got}"


@pytest.mark.parametrize("pick,code", [
    ("Home or Draw", "1X"), ("Draw or Home", "1X"), ("Home/Draw", "1X"), ("Home Win or Draw (1X)", "1X"),
    ("Draw or Away", "X2"), ("Away/Draw", "X2"), ("Home or Away", "12"), ("Home or Away (12)", "12"),
    ("1/X", "1X"), ("X/2", "X2"), ("No Draw", "12"),
])
def test_classifier_variants(pick, code):
    assert classify_double_chance(pick) == code


def test_draw_no_bet_is_the_only_draw_void():
    assert _judge_from_score(1, 1, "Draw No Bet", "Home") is None
    assert _judge_from_score(1, 1, "Double Chance", "Home Win or Draw") is True
    assert _judge_from_score(1, 1, "1X2", "Home") is False


def test_result_row_matches_on_market_type():
    rows = [{"market_type": "HT Over/Under 2.5", "prediction": "Over 2.5", "outcome": False},
            {"market_type": "Double Chance", "prediction": "Home or Draw (1X)", "outcome": True},
            {"market_type": "Over/Under 2.5", "prediction": "Over 2.5", "outcome": True}]
    assert _match_result_row(rows, "Double Chance", "Home or Draw (1X)")["outcome"] is True
    assert _match_result_row(rows, "Double Chance", "1X")["outcome"] is True
    assert _match_result_row(rows, "Over/Under 2.5", "Over 2.5")["outcome"] is True


class _Col:
    def __init__(self, docs):
        self.docs = docs

    async def find_one(self, q, proj=None):
        for d in self.docs:
            if all(d.get(k) == v for k, v in q.items()):
                return d
        return None

    def find(self, q, proj=None):
        docs = [d for d in self.docs if any(
            lg.get("outcome") == "void" and "double chance" in lg.get("market_label", "").lower()
            for lg in d.get("legs", []))]

        async def gen():
            for d in docs:
                yield d
        return gen()

    async def update_one(self, q, upd):
        d = await self.find_one(q)
        for path in (upd.get("$unset") or {}):
            _, idx, f = path.split(".")
            d["legs"][int(idx)].pop(f, None)
        for path, v in (upd.get("$set") or {}).items():
            parts = path.split(".")
            if parts[0] == "legs":
                d["legs"][int(parts[1])][parts[2]] = v
            else:
                d[path] = v


class _DB:
    def __init__(self, slips, matches):
        self.auto_parlay_slips = _Col(slips)
        self.matches = _Col(matches)
        self.prediction_results = _Col([])


def test_resettle_void_double_chance_legs():
    from autopilot_leg_settler import resettle_void_double_chance
    slip = {"id": "s1", "state": "settled", "placed_at": "2026-12-30", "legs": [
        {"match_id": "1528026", "home_team": "Leeds", "away_team": "Everton",
         "market_label": "Double Chance", "pick": "Home Win or Draw", "outcome": "void", "tracker": "void"},
        {"match_id": "1528027", "market_label": "Draw No Bet", "pick": "Home", "outcome": "void"},
    ]}
    matches = [{"id": "u1", "fixture_id": 1528026, "status": "FT", "goals_home": 1, "goals_away": 1},
               {"id": "u2", "fixture_id": 1528027, "status": "FT", "goals_home": 0, "goals_away": 0}]
    db = _DB([slip], matches)
    res = asyncio.new_event_loop().run_until_complete(resettle_void_double_chance(db))
    assert res == {"legs_reset": 1, "legs_resettled": 1}
    assert slip["legs"][0]["outcome"] == "win" and slip["legs"][0]["tracker"] == "hit"
    assert slip["legs"][1]["outcome"] == "void"  # DNB stays void
    assert slip["slip_tracker"] != "pending"
