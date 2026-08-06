"""Iter 98 — pytest for engagement endpoints (acca + followed teams + tournaments + why)."""
import pytest
import os
from pathlib import Path

# Load env before motor imports
try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent.parent / ".env")
except Exception:
    pass

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from engagement import TOURNAMENT_LEAGUES


def test_tournament_leagues_have_required_fields():
    """All 9 tracked tournaments must have id, name, type, flag."""
    assert len(TOURNAMENT_LEAGUES) == 9
    for slug, meta in TOURNAMENT_LEAGUES.items():
        assert "id" in meta and isinstance(meta["id"], int)
        assert "name" in meta
        assert meta["type"] in ("club", "national")
        assert "flag" in meta


def test_uefa_competitions_present():
    """The 4 UEFA tournaments the user explicitly called out must be tracked."""
    slugs = set(TOURNAMENT_LEAGUES)
    assert {"champions-league", "europa-league", "conference-league", "nations-league"}.issubset(slugs)


def test_internationals_present():
    """World Cup, AFCON, Euro, Copa America, Club World Cup must be tracked."""
    slugs = set(TOURNAMENT_LEAGUES)
    assert {"world-cup", "afcon", "euro", "copa-america", "club-world-cup"}.issubset(slugs)


def test_tournament_ids_are_unique():
    """No two tournaments may share an API-Football league id."""
    ids = [m["id"] for m in TOURNAMENT_LEAGUES.values()]
    assert len(ids) == len(set(ids))


def test_classify_competition_types():
    club = [s for s, m in TOURNAMENT_LEAGUES.items() if m["type"] == "club"]
    national = [s for s, m in TOURNAMENT_LEAGUES.items() if m["type"] == "national"]
    assert "champions-league" in club
    assert "europa-league" in club
    assert "world-cup" in national
    assert "afcon" in national
