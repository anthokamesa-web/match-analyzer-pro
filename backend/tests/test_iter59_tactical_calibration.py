"""Iter 59 — Tactical Matchup + Calibration Analytics unit tests."""
from __future__ import annotations

import asyncio


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── Tactical matchup engine ────────────────────────────────────────
def test_tactical_matchup_neutral_when_missing_formation():
    from tactical_matchup import evaluate_tactical_matchup
    r = _run(evaluate_tactical_matchup(
        db=None, home_team_id=1, away_team_id=2,
        home_formation=None, away_formation="4-3-3",
    ))
    assert r["applied"] is False
    assert r["home_xg_delta"] == 0.0
    assert r["p_home_delta"] == 0.0


def test_tactical_matchup_high_press_vs_low_block():
    from tactical_matchup import evaluate_tactical_matchup
    r = _run(evaluate_tactical_matchup(
        db=None, home_team_id=1, away_team_id=2,
        home_formation="4-3-3", away_formation="5-4-1",
    ))
    assert r["applied"] is True
    assert r["clash_type"] == "high_press_vs_low_block"
    assert r["home_xg_delta"] > 0
    assert r["away_xg_delta"] < 0
    assert abs(r["home_xg_delta"]) <= 0.15
    assert abs(r["p_home_delta"]) <= 0.02


def test_tactical_matchup_high_line_exposed_to_counter():
    from tactical_matchup import evaluate_tactical_matchup
    r = _run(evaluate_tactical_matchup(
        db=None, home_team_id=1, away_team_id=2,
        home_formation="3-4-3", away_formation="5-3-2",
    ))
    assert r["applied"] is True
    assert r["clash_type"] == "high_line_exposed_to_counter"
    assert r["away_xg_delta"] > 0
    assert r["p_away_delta"] > 0
    assert r["btts_delta"] > 0


def test_tactical_matchup_unclassifiable_returns_neutral():
    from tactical_matchup import evaluate_tactical_matchup
    r = _run(evaluate_tactical_matchup(
        db=None, home_team_id=1, away_team_id=2,
        home_formation="9-9-9", away_formation="7-7-7",
    ))
    assert r["applied"] is False
    assert r["home_xg_delta"] == 0.0


def test_tactical_matchup_balanced_matchup_is_neutral():
    from tactical_matchup import evaluate_tactical_matchup
    r = _run(evaluate_tactical_matchup(
        db=None, home_team_id=1, away_team_id=2,
        home_formation="4-2-3-1", away_formation="4-2-3-1",
    ))
    assert r["applied"] is True
    assert r["clash_type"] == "balanced_matchup"
    assert r["home_xg_delta"] == 0.0
    assert r["p_home_delta"] == 0.0


# ── Calibration analytics ──────────────────────────────────────────
class _FakeCursor:
    def __init__(self, rows):
        self._rows = rows
    async def to_list(self, length):
        return list(self._rows)


class _FakeCollection:
    def __init__(self, rows): self._rows = rows
    def find(self, *a, **k): return _FakeCursor(self._rows)


class _FakeDB:
    def __init__(self, rows): self._rows = rows
    def __getitem__(self, name): return _FakeCollection(self._rows)


def test_calibration_empty_when_no_picks():
    from calibration_analytics import compute_calibration
    db = _FakeDB([])
    r = _run(compute_calibration(db, days=30))
    assert r["sample"] == 0
    assert r["brier_score"] is None
    assert r["log_loss"] is None
    assert "no graded picks" in r["audit"][0]


def test_calibration_well_calibrated_bucket():
    from calibration_analytics import compute_calibration
    rows = ([{"confidence": 70, "outcome": "hit"}] * 70
            + [{"confidence": 70, "outcome": "miss"}] * 30)
    db = _FakeDB(rows)
    r = _run(compute_calibration(db, days=30))
    assert r["sample"] == 100
    b70 = next((b for b in r["buckets"] if b["range"] == "70-75%"), None)
    assert b70 is not None
    assert b70["n"] == 100
    assert abs(b70["actual"] - 0.70) < 1e-6
    assert abs(b70["gap_pp"]) < 1.0
    assert abs(r["brier_score"] - 0.21) < 0.01


def test_calibration_flags_overconfident_bucket():
    from calibration_analytics import compute_calibration
    rows = ([{"confidence": 82, "outcome": "won"}] * 12
            + [{"confidence": 82, "outcome": "lost"}] * 8)
    db = _FakeDB(rows)
    r = _run(compute_calibration(db, days=30))
    b80 = next((b for b in r["buckets"] if b["range"] == "80-85%"), None)
    assert b80 is not None
    assert b80["n"] == 20
    assert b80["actual"] < b80["expected"]
    assert b80["gap_pp"] < 0
