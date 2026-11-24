"""Ticket 314737 — Autopilot parlay: odds band at selection + readable rejections.

Prod evidence (ndakubet, 2026-11-20): 58 consecutive Autopilot slips were
rejected, all with the single leg reason "Leg odds 1.07 below min_odds 1.10"
(Bayern Home @1.07 ranked first every tick).  The picker never applied
``AutoBetConfig.min_odds`` and the stored message was the bare word
"rejected" because leg reasons never reach ``ParlayVerdict.reasons``.

No DB / network.  Run:  pytest -n 0 -q tests/test_ticket314737_autopilot_odds_band.py
"""
from __future__ import annotations

import inspect
import os
import pathlib
import sys

for _k in ("MONGO_URL", "DB_NAME"):
    os.environ.pop(_k, None)
ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auto_bet_engine import AutoBetConfig  # noqa: E402
from parlay_engine import ParlayConfig, ParlayLeg, ParlayRequest, evaluate_parlay  # noqa: E402
from routes import autopilot_routes as ar  # noqa: E402


def _leg(mid, home, away, market, pick, odds):
    return ParlayLeg(mid, home, away, "L", market, pick, odds, 80.0, 0.95)


def _screenshot_legs():
    return [
        _leg("m1", "Bayern Munchen", "1. FC Koln", "1X2 Match Result", "Home", 1.07),
        _leg("m2", "The New Saints", "Trefelin", "Double Chance", "1X", 1.28),
        _leg("m3", "K. Lierse S.K.", "Lokeren-Temse", "Draw No Bet (DNB)", "Away", 2.70),
    ]


def _gate(legs, min_odds=1.10, max_odds=5.0):
    ab = AutoBetConfig.from_dict({"min_odds": min_odds, "max_odds": max_odds})
    pc = ParlayConfig(
        enabled=True, min_legs=len(legs), max_legs=len(legs),
        min_combined_odds=1.0001, max_combined_odds=100000.0,
        min_leg_confidence=70.0, min_slip_confidence=0.0,
        max_stake_per_slip=20.0, daily_slip_loss_stop=1e9,
        duplicate_window_hours=24, allow_same_fixture_legs=False,
    )
    return evaluate_parlay(ParlayRequest(legs=legs, stake=20.0), pc, ab,
                           daily_slip_loss=0.0, duplicate_slip_exists=False)


class TestVerdictMessage:
    def test_old_join_was_the_bare_word_rejected(self):
        v = _gate(_screenshot_legs())
        assert v.ok is False
        assert v.reasons == []                     # slip-level list is empty
        assert ("; ".join(v.reasons) or "rejected") == "rejected"   # old behaviour

    def test_new_message_names_the_failing_leg(self):
        msg = ar._parlay_verdict_message(_gate(_screenshot_legs()))
        assert msg != "rejected"
        assert "leg 1: Leg odds 1.07 below min_odds 1.10" in msg
        assert "leg 2" not in msg and "leg 3" not in msg   # 1.28 / 2.70 pass

    def test_slip_level_and_leg_reasons_are_both_kept(self):
        legs = _screenshot_legs()
        legs[1] = _leg("m1", "Dup", "Fixture", "Double Chance", "1X", 1.28)  # same match_id
        msg = ar._parlay_verdict_message(_gate(legs))
        assert "Duplicate fixture in slip" in msg
        assert "leg 1: Leg odds 1.07 below min_odds 1.10" in msg

    def test_fallback_when_nothing_to_say(self):
        class _V:
            reasons = []
            leg_verdicts = []
        assert ar._parlay_verdict_message(_V()) == "rejected"


class TestOddsBand:
    def test_bounds_are_inclusive(self):
        assert ar._odds_in_band(1.10, 1.10, 5.0)
        assert ar._odds_in_band(5.0, 1.10, 5.0)

    def test_outside_band(self):
        assert not ar._odds_in_band(1.07, 1.10, 5.0)
        assert not ar._odds_in_band(5.01, 1.10, 5.0)

    def test_missing_or_garbage_odds_are_out_of_band(self):
        assert not ar._odds_in_band(None, 1.10, 5.0)
        assert not ar._odds_in_band(0, 1.10, 5.0)
        assert not ar._odds_in_band("abc", 1.10, 5.0)


class TestSelectionMatchesGate:
    def test_unfiltered_picker_builds_a_slip_the_gate_rejects(self):
        assert _gate(_screenshot_legs()).ok is False

    def test_band_filtered_candidates_pass_the_gate(self):
        pool = _screenshot_legs() + [
            _leg("m4", "A", "B", "1X2 Match Result", "Home", 1.50),
            _leg("m5", "C", "D", "Double Chance", "1X", 1.20),
        ]
        kept = [l for l in pool if ar._odds_in_band(l.odds, 1.10, 5.0)]
        assert [l.match_id for l in kept] == ["m2", "m3", "m4", "m5"]   # Bayern 1.07 dropped
        v = _gate(kept[:3])
        assert v.ok is True, ar._parlay_verdict_message(v)

    def test_live_builder_and_diagnose_both_use_the_band_helper(self):
        src = inspect.getsource(ar)
        assert src.count("_odds_in_band(") >= 3        # def + live builder + diagnose sim
        assert "dropped_odds_band" in inspect.getsource(ar._run_parlay_tick)
        assert "_parlay_verdict_message(verdict)" in inspect.getsource(ar._run_parlay_tick)
