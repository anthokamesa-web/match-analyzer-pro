"""Iter 274 — Full-coverage GOLD Accuracy Tracker.

Locks in:
  1. market_category() mapping for the 6 tracker tabs.
  2. _grade_row() grading of the new market types.
  3. gold_accuracy_overview() merging gold_fixture_grades (primary) with
     legacy gold_daily_picks (fallback) without double counting.
"""
import pytest

from tests.test_gold_accuracy_iter273 import _memory_db


def test_market_category_mapping():
    from gold_fixture_grades import market_category
    assert market_category("1X2") == "main"
    assert market_category("DNB") == "main"
    assert market_category("Double Chance") == "double_chance"
    assert market_category("BTTS") == "btts"
    assert market_category("HT BTTS") == "halftime"
    assert market_category("HT Result") == "halftime"
    assert market_category("HT Over/Under 0.5") == "halftime"
    assert market_category("HT Correct Score") == "halftime"
    assert market_category("Over/Under 2.5") == "goals"
    assert market_category("Team Goals") == "goals"
    assert market_category("Clean Sheet") == "goals"
    assert market_category("HT/FT") == "specials"
    assert market_category("Correct Score") == "specials"
    assert market_category("Corners") == "specials"
    assert market_category("Cards") == "specials"
    assert market_category("First Team to Score") == "specials"
    assert market_category("Next Goal") == "specials"
    assert market_category("Goal Timing") == "specials"


def test_grade_row_new_markets():
    from gold_fixture_grades import _grade_row
    doc = {"home_id": 10, "away_id": 20, "kickoff": "2026-01-01T12:00:00+00:00"}
    m = {"status": "FT", "goals_home": 2, "goals_away": 1,
         "ht_home": 1, "ht_away": 0, "first_goal_minute": 17}

    assert _grade_row({"market_type": "HT/FT", "prediction": "Home / Home"},
                      doc, m, None, None) == "hit"
    assert _grade_row({"market_type": "Team Goals", "prediction": "Home Over 1.5"},
                      doc, m, None, None) == "hit"
    assert _grade_row({"market_type": "Clean Sheet", "prediction": "Home clean sheet"},
                      doc, m, None, None) == "miss"
    assert _grade_row({"market_type": "HT Correct Score", "prediction": "1-0"},
                      doc, m, None, None) == "hit"
    assert _grade_row({"market_type": "Goal Timing", "prediction": "1st goal 16-30'"},
                      doc, m, None, None) == "hit"
    assert _grade_row({"market_type": "First Team to Score", "prediction": "Home"},
                      doc, m, None, [{"minute": 17, "team_id": 10}]) == "hit"
    assert _grade_row({"market_type": "Next Goal", "prediction": "Away scores first"},
                      doc, m, None, [{"minute": 17, "team_id": 10}]) == "miss"
    # Stats markets stay pending until stats arrive, then grade
    assert _grade_row({"market_type": "Corners", "prediction": "Over 9.5"},
                      doc, m, None, None) == "pending"
    assert _grade_row({"market_type": "Corners", "prediction": "Over 9.5 (μ 10.2)"},
                      doc, m, {"corners": 11, "total_cards": 2}, None) == "hit"
    # No-goal Next Goal settles from score alone
    assert _grade_row({"market_type": "Next Goal", "prediction": "No goal"},
                      doc, {"status": "FT", "goals_home": 0, "goals_away": 0},
                      None, None) == "hit"


@pytest.mark.asyncio
async def test_overview_merges_grades_and_legacy_without_double_count():
    from datetime import datetime, timezone, timedelta
    from gold_daily_picks import gold_accuracy_overview, COLLECTION
    from gold_fixture_grades import COLLECTION as GRADES_COLL

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    old_day = (datetime.now(timezone.utc) - timedelta(days=3)).strftime("%Y-%m-%d")
    db = _memory_db()

    # Full-coverage grades exist for today (pipeline $group output shape)
    db[GRADES_COLL]._agg_rows = [
        {"_id": {"date": today, "league": "EPL", "country": "England",
                 "league_id": 39, "market": "1X2"},
         "hits": 3, "misses": 1, "voids": 0, "cancelled": 0, "postponed": 0, "pending": 2},
        {"_id": {"date": today, "league": "EPL", "country": "England",
                 "league_id": 39, "market": "Over/Under 2.5"},
         "hits": 2, "misses": 2, "voids": 0, "cancelled": 0, "postponed": 0, "pending": 0},
        {"_id": {"date": today, "league": "EPL", "country": "England",
                 "league_id": 39, "market": "Corners"},
         "hits": 1, "misses": 0, "voids": 1, "cancelled": 0, "postponed": 0, "pending": 0},
    ]
    # Legacy slates: one doc for today (must be IGNORED — full coverage wins)
    # and one for an older date (must be counted).
    db[COLLECTION].insert_many([
        {"date": today,
         "main_picks": [{"league_name": "EPL", "market_type": "1X2", "outcome": "hit"}],
         "halftime_picks": [], "double_chance_picks": [],
         "btts_picks": [], "halftime_btts_picks": []},
        {"date": old_day,
         "main_picks": [{"league_name": "La Liga", "country": "Spain",
                         "league_id": 140, "market_type": "1X2", "outcome": "miss"}],
         "halftime_picks": [], "double_chance_picks": [],
         "btts_picks": [], "halftime_btts_picks": []},
    ])

    out = await gold_accuracy_overview(db, days=30)

    # today's legacy doc skipped: EPL 1X2 = 4 graded (3+1), not 5
    epl = next(L for L in out["by_league"] if L["league_name"] == "EPL")
    assert epl["by_market"]["1X2"]["graded"] == 4
    assert epl["by_market"]["1X2"]["hits"] == 3
    # old legacy date still merged
    assert any(L["league_name"] == "La Liga" for L in out["by_league"])
    assert out["global"]["graded"] == 4 + 4 + 1 + 1  # 1X2 + O/U + Corners + legacy
    assert out["full_coverage_dates"] == 1

    # New category buckets
    cats = out["by_category"]
    assert set(cats) == {"main", "halftime", "double_chance", "btts", "goals", "specials"}
    assert cats["main"]["graded"] == 5      # EPL 1X2 (4) + La Liga legacy (1)
    assert cats["goals"]["graded"] == 4     # Over/Under 2.5
    assert cats["specials"]["graded"] == 1  # Corners
    assert cats["specials"]["voids"] == 1

    # Category filter operates on derived categories
    goals_only = await gold_accuracy_overview(db, days=30, category="goals")
    assert goals_only["global"]["graded"] == 4
    assert [m["market_type"] for m in goals_only["by_market"]] == ["Over/Under 2.5"]
