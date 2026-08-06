"""Tests for the Betway Coach engine — market-mapping math + slip eval."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from betway_coach_engine import (
    market_probability_remaining, evaluate_leg, evaluate_slip,
    find_safer_alternative, leg_evaluation_to_dict, slip_evaluation_to_dict,
)


def _pred(score_h=0, score_a=0, p_home=40, p_draw=30, p_away=30,
          p_any_more=70, exp_remaining=1.4, minute=45):
    return {
        "minute": minute,
        "score": {"home": score_h, "away": score_a},
        "probabilities": {
            "home_next_goal_pct": 25, "away_next_goal_pct": 25, "no_goal_15min_pct": 50,
        },
        "ft_score_prediction": {
            "most_likely": f"{score_h+1}-{score_a}",
            "most_likely_pct": 28,
            "alternatives": [
                {"score": "2-1", "probability": 20},
                {"score": "1-1", "probability": 15},
            ],
            "outcome_probabilities": {
                "home_win_pct": p_home, "draw_pct": p_draw, "away_win_pct": p_away,
            },
            "any_more_goals": {
                "p_at_least_one_more_pct": p_any_more,
                "p_no_more_goals_pct": 100 - p_any_more,
                "expected_remaining_goals": exp_remaining,
            },
        },
        "next_goal_breakdown": {
            "parameters": {
                "pressure_pds": {"label": "Pressure (PDS)", "home_value": 2.0,
                                  "away_value": 0.8, "advantage": "home", "weight_pct": 18}
            },
            "summary": {"home_advantage_count": 1, "balanced_count": 0,
                         "away_advantage_count": 0, "total_parameters": 1},
        },
    }


# ── Market mappings ─────────────────────────────────────────────────────

def test_1x2_home_win_uses_home_win_bucket():
    pred = _pred(p_home=58)
    p = market_probability_remaining(
        {"market": "1X2", "selection": "Home"}, pred
    )
    assert abs(p - 0.58) < 1e-6


def test_btts_yes_already_landed_when_both_scored():
    pred = _pred(score_h=1, score_a=1)
    p = market_probability_remaining(
        {"market": "BTTS", "selection": "Yes"}, pred
    )
    assert p == 1.0


def test_btts_no_one_scored_still_live():
    pred = _pred(score_h=1, score_a=0, p_any_more=60)
    p_yes = market_probability_remaining({"market": "BTTS", "selection": "Yes"}, pred)
    assert 0.30 <= p_yes <= 0.50      # roughly 0.60 × 0.60


def test_over_2_5_passes_when_already_three_goals():
    pred = _pred(score_h=2, score_a=1, exp_remaining=0.5)
    p = market_probability_remaining(
        {"market": "Over 2.5", "selection": "Over"}, pred
    )
    assert p == 1.0


def test_under_2_5_with_two_goals_high_when_low_remaining():
    pred = _pred(score_h=1, score_a=1, exp_remaining=0.3, minute=85)
    p = market_probability_remaining(
        {"market": "Under 2.5", "selection": "Under"}, pred
    )
    # P(0 more goals) with λ=0.3 ≈ 0.74.  Need fewer than 1 more goal.
    assert p > 0.65


def test_first_half_under_line_extracted_from_selection():
    """Iter 203d regression — Betway market '1st Half - Total Goals' has
    a leading '1st' that the simple regex would mis-extract as line=1.0.
    The selection 'Under +1.5' carries the true line and must take
    precedence over the market string."""
    pred = _pred(score_h=0, score_a=0, p_any_more=80, exp_remaining=1.6)
    p = market_probability_remaining(
        {"market": "1st Half - Total Goals", "selection": "Under +1.5"}, pred
    )
    assert p is not None
    # With λ=1.6, P(0 or 1 more goal before line 1.5) = e^-1.6·(1+1.6) ≈ 0.525.
    assert 0.48 < p < 0.58, f"got {p}"


# ── 1st-half markets settle definitively from the HT score ──────────────

def test_first_half_btts_no_settles_won_when_ht_was_one_nil():
    """Iter 203e regression — Germany U23 W vs Denmark U23 W at 60'/1-1
    but HT was 0-0 ⇒ '1st Half BTTS No' WON.  The engine must NOT use
    the current score (1-1) which would mark the leg as lost."""
    pred = _pred(score_h=1, score_a=1, minute=60)
    pred["ht_score"] = {"home": 0, "away": 0}
    leg = {"home_team": "Germany U23 W", "away_team": "Denmark U23 W",
           "market": "1st Half Both Teams To Score", "selection": "No"}
    p = market_probability_remaining(leg, pred)
    assert p == 1.0


def test_first_half_btts_yes_settles_lost_when_ht_one_nil():
    pred = _pred(score_h=2, score_a=0, minute=70)
    pred["ht_score"] = {"home": 1, "away": 0}
    leg = {"home_team": "Team A", "away_team": "Team B",
           "market": "1st Half - Both Teams To Score", "selection": "Yes"}
    p = market_probability_remaining(leg, pred)
    assert p == 0.0


def test_first_half_under_15_settles_from_ht_total():
    pred = _pred(score_h=3, score_a=1, minute=80)
    pred["ht_score"] = {"home": 1, "away": 0}   # HT total = 1, line 1.5 ⇒ Under WINS
    leg = {"home_team": "Team A", "away_team": "Team B",
           "market": "1st Half - Total Goals", "selection": "Under +1.5"}
    p = market_probability_remaining(leg, pred)
    assert p == 1.0


def test_first_half_over_05_settles_from_ht_total():
    pred = _pred(score_h=2, score_a=2, minute=70)
    pred["ht_score"] = {"home": 0, "away": 0}   # HT total = 0, line 0.5 ⇒ Over LOSES
    leg = {"home_team": "Team A", "away_team": "Team B",
           "market": "1st Half - Total Goals", "selection": "Over +0.5"}
    p = market_probability_remaining(leg, pred)
    assert p == 0.0


def test_first_half_1x2_home_settles_from_ht():
    pred = _pred(score_h=1, score_a=2, minute=85)
    pred["ht_score"] = {"home": 1, "away": 0}
    leg = {"home_team": "Team A", "away_team": "Team B",
           "market": "1st Half Match Result", "selection": "Team A"}
    p = market_probability_remaining(leg, pred)
    assert p == 1.0


def test_full_match_btts_unaffected_by_ht_logic():
    """The 1st-half settlement guard must NOT short-circuit full-match
    BTTS markets even when an HT score is present."""
    pred = _pred(score_h=1, score_a=1, minute=60)
    pred["ht_score"] = {"home": 0, "away": 0}
    leg = {"home_team": "A", "away_team": "B",
           "market": "Both Teams To Score", "selection": "Yes"}
    p = market_probability_remaining(leg, pred)
    # Full-match BTTS Yes is already locked in at 1-1 ⇒ 1.0
    assert p == 1.0


def test_evaluate_leg_settled_at_ht_produces_won_verdict():
    pred = _pred(score_h=1, score_a=1, minute=60)
    pred["ht_score"] = {"home": 0, "away": 0}
    leg = {"home_team": "Germany U23 W", "away_team": "Denmark U23 W",
           "market": "1st Half Both Teams To Score", "selection": "No",
           "odds": 1.60}
    ev = evaluate_leg(leg, pred)
    assert ev.traffic_light == "green"
    assert "Won" in ev.verdict
    assert ev.current_probability == 1.0



def test_correct_score_2_1_pulled_from_alternatives():
    pred = _pred(score_h=2, score_a=1)
    p = market_probability_remaining(
        {"market": "Correct Score", "selection": "2-1"}, pred
    )
    assert abs(p - 0.20) < 1e-6


def test_double_chance_1x():
    pred = _pred(p_home=45, p_draw=25, p_away=30)
    p = market_probability_remaining(
        {"market": "Double Chance", "selection": "1X"}, pred
    )
    assert abs(p - 0.70) < 1e-6


def test_double_chance_team_name_form_home_or_draw():
    """Iter 203b regression — Betway writes Double Chance picks as
    '{Home} or Draw' rather than '1X'.  The mapper must resolve
    team-name selections against the leg's home/away names."""
    pred = _pred(p_home=45, p_draw=25, p_away=30)
    leg = {
        "home_team": "FUS Rabat", "away_team": "Difaa El Jadidi",
        "market": "Double Chance", "selection": "FUS Rabat or Draw",
    }
    p = market_probability_remaining(leg, pred)
    assert p is not None, "Mapper must recognise '{Home} or Draw' as 1X"
    assert abs(p - 0.70) < 1e-6


def test_double_chance_team_name_form_draw_or_away():
    pred = _pred(p_home=30, p_draw=25, p_away=45)
    leg = {
        "home_team": "FUS Rabat", "away_team": "Difaa El Jadidi",
        "market": "Double Chance", "selection": "Draw or Difaa El Jadidi",
    }
    p = market_probability_remaining(leg, pred)
    assert p is not None
    assert abs(p - 0.70) < 1e-6


def test_1x2_team_name_selection():
    """Same regression for 1X2 / Win-Draw-Win — Betway labels picks with
    the team name instead of 'Home' / 'Away'."""
    pred = _pred(p_home=58, p_draw=25, p_away=17)
    leg = {
        "home_team": "France", "away_team": "Northern Ireland",
        "market": "Win/Draw/Win", "selection": "France",
    }
    p = market_probability_remaining(leg, pred)
    assert p is not None, "Mapper must recognise the home team name as a 1X2 pick"
    assert abs(p - 0.58) < 1e-6


def test_dnb_home():
    pred = _pred(p_home=50, p_draw=20, p_away=30)
    p = market_probability_remaining(
        {"market": "DNB", "selection": "Home"}, pred
    )
    # 0.50 / (0.50 + 0.30) = 0.625
    assert abs(p - 0.625) < 1e-3


def test_unknown_market_returns_none():
    pred = _pred()
    p = market_probability_remaining(
        {"market": "First to score corners 5+", "selection": "Yes"}, pred
    )
    assert p is None


# ── Leg evaluation ──────────────────────────────────────────────────────

def test_evaluate_leg_green_when_strong():
    pred = _pred(p_home=80)
    ev = evaluate_leg({"home_team": "A", "away_team": "B", "market": "1X2",
                       "selection": "Home", "odds": 1.50}, pred)
    assert ev.traffic_light == "green"
    assert ev.current_probability > 0.7


def test_evaluate_leg_red_when_weak():
    pred = _pred(p_home=15)
    ev = evaluate_leg({"home_team": "A", "away_team": "B", "market": "1X2",
                       "selection": "Home", "odds": 2.40}, pred)
    assert ev.traffic_light == "red"


def test_evaluate_leg_unknown_when_no_prediction():
    ev = evaluate_leg({"home_team": "A", "away_team": "B", "market": "1X2",
                       "selection": "Home", "odds": 1.80}, None)
    assert ev.traffic_light == "unknown"


# ── Slip-level math ─────────────────────────────────────────────────────

def test_slip_combined_probability_is_product():
    pred_a = _pred(p_home=80)
    pred_b = _pred(p_home=70)
    slip = {
        "id": "s1",
        "potential_payout": 100,
        "legs": [
            {"home_team": "A", "away_team": "B", "market": "1X2", "selection": "Home", "odds": 1.50},
            {"home_team": "C", "away_team": "D", "market": "1X2", "selection": "Home", "odds": 1.80},
        ],
    }
    se = evaluate_slip(slip, [pred_a, pred_b])
    # 0.80 × 0.70 = 0.56
    assert abs(se.combined_probability - 0.56) < 1e-3


def test_slip_cashout_take_when_offer_above_fair_value():
    pred = _pred(p_home=50)
    slip = {
        "id": "s2",
        "potential_payout": 100.0,
        "cashout_offered": 70.0,                       # fair = 50 → +40% EV
        "legs": [
            {"home_team": "A", "away_team": "B", "market": "1X2", "selection": "Home", "odds": 2.0}
        ],
    }
    se = evaluate_slip(slip, [pred])
    assert se.cashout_ev_pct > 5
    assert se.recommendation == "CASH OUT"


def test_slip_cashout_hold_when_offer_underprices():
    pred = _pred(p_home=70)
    slip = {
        "id": "s3",
        "potential_payout": 100.0,
        "cashout_offered": 55.0,                       # fair = 70 → -21% EV
        "legs": [
            {"home_team": "A", "away_team": "B", "market": "1X2", "selection": "Home", "odds": 2.0}
        ],
    }
    se = evaluate_slip(slip, [pred])
    assert se.cashout_ev_pct < -8
    assert se.recommendation == "HOLD"


# ── Safer-parlay swap ───────────────────────────────────────────────────

def test_find_safer_alternative_prefers_high_confidence():
    from betway_coach_engine import LegEvaluation
    red = LegEvaluation(
        leg_index=0, home_team="A", away_team="B", market="1X2",
        selection="Home", odds=2.20, current_probability=0.30,
        implied_probability=0.45, edge=-0.15, traffic_light="red",
        verdict="Drop", reasoning=[],
    )
    candidates = [
        {"home_team": "C", "away_team": "D", "market": "1X2", "selection": "Home",
         "odds": 1.65, "confidence_pct": 78, "kickoff_at": None},
        {"home_team": "E", "away_team": "F", "market": "BTTS", "selection": "Yes",
         "odds": 4.50, "confidence_pct": 90, "kickoff_at": None},  # too high odds
        {"home_team": "G", "away_team": "H", "market": "1X2", "selection": "Away",
         "odds": 2.10, "confidence_pct": 71, "kickoff_at": None},
    ]
    swap = find_safer_alternative(red, candidates)
    assert swap is not None
    # First candidate (78% confidence, 1.65 odds) should win — high conf, low odds.
    assert swap["swap_in"]["home_team"] == "C"


def test_serialisers_produce_dicts():
    pred = _pred(p_home=60)
    slip = {"id": "s4", "potential_payout": 100, "legs": [
        {"home_team": "A", "away_team": "B", "market": "1X2", "selection": "Home", "odds": 1.80}
    ]}
    se = evaluate_slip(slip, [pred])
    out = slip_evaluation_to_dict(se)
    assert "legs" in out and len(out["legs"]) == 1
    assert "traffic_light" in out["legs"][0]
    assert "recommendation" in out



# ── Iter 203h — HT/FT, Odd/Even, Clean Sheet new market handlers ───────

def _settled_pred(ft_h, ft_a, ht_h=None, ht_a=None):
    """A prediction blob produced by the settled-fixture finder."""
    pred = {
        "minute": 90, "status": "FT", "settled": True,
        "score": {"home": ft_h, "away": ft_a},
        "ft_score_prediction": {
            "most_likely": f"{ft_h}-{ft_a}", "most_likely_pct": 100,
            "outcome_probabilities": {
                "home_win_pct": 100 if ft_h > ft_a else 0,
                "draw_pct": 100 if ft_h == ft_a else 0,
                "away_win_pct": 100 if ft_a > ft_h else 0,
            },
            "any_more_goals": {"p_at_least_one_more_pct": 0,
                                "p_no_more_goals_pct": 100,
                                "expected_remaining_goals": 0.0},
            "alternatives": [],
        },
    }
    if ht_h is not None and ht_a is not None:
        pred["ht_score"] = {"home": ht_h, "away": ht_a}
    return pred


def test_htft_home_home_settles_won_when_home_leads_at_ht_and_ft():
    pred = _settled_pred(ft_h=2, ft_a=0, ht_h=1, ht_a=0)
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "HT/FT", "selection": "Home/Home"}, pred)
    assert p == 1.0


def test_htft_draw_home_settles_lost_when_home_leads_at_ht():
    pred = _settled_pred(ft_h=2, ft_a=1, ht_h=1, ht_a=0)
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Halftime/Fulltime", "selection": "X/1"}, pred)
    assert p == 0.0


def test_htft_with_slash_and_dash_separators():
    pred = _settled_pred(ft_h=1, ft_a=1, ht_h=0, ht_a=1)
    # "Away - Draw" should map to "2/X" — away led at HT, draw at FT.
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "HT-FT", "selection": "Away-Draw"}, pred)
    assert p == 1.0


def test_htft_with_team_names_in_selection():
    pred = _settled_pred(ft_h=2, ft_a=1, ht_h=1, ht_a=0)
    p = market_probability_remaining(
        {"home_team": "Wydad", "away_team": "Olympic Safi",
         "market": "Halftime/Fulltime", "selection": "Wydad/Wydad"}, pred)
    assert p == 1.0


def test_htft_unavailable_when_match_unsettled():
    """HT/FT cannot be settled mid-match — must return None so the slip
    stays Open and the user knows we can't model the joint outcome."""
    pred = _pred(score_h=1, score_a=0, minute=30)
    pred["ht_score"] = {"home": 0, "away": 0}  # only first half visible
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "HT/FT", "selection": "1/1"}, pred)
    assert p is None


def test_odd_total_goals_settles_from_ft_score():
    pred = _settled_pred(ft_h=2, ft_a=1)         # total 3 = odd
    assert market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Total Goals Odd/Even", "selection": "Odd"}, pred) == 1.0
    assert market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Total Goals Odd/Even", "selection": "Even"}, pred) == 0.0


def test_even_total_goals_settles_from_ft_score():
    pred = _settled_pred(ft_h=2, ft_a=2)         # total 4 = even
    assert market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Odd/Even", "selection": "Even"}, pred) == 1.0


def test_odd_even_pre_ft_uses_poisson_parity():
    """Mid-match, parity probability must lie strictly between 0 and 1."""
    pred = _pred(score_h=1, score_a=0, p_any_more=60, exp_remaining=1.2)
    p_odd = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Total Goals Odd/Even", "selection": "Odd"}, pred)
    p_even = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Total Goals Odd/Even", "selection": "Even"}, pred)
    assert p_odd is not None and 0.0 < p_odd < 1.0
    assert p_even is not None and 0.0 < p_even < 1.0
    # Should sum to ≈ 1 (parity is binary).
    assert abs(p_odd + p_even - 1.0) < 1e-6


def test_clean_sheet_home_settled_won_when_away_scored_zero():
    pred = _settled_pred(ft_h=1, ft_a=0)
    p = market_probability_remaining(
        {"home_team": "Wydad", "away_team": "Olympic Safi",
         "market": "Home Clean Sheet", "selection": "Yes"}, pred)
    assert p == 1.0


def test_clean_sheet_away_settled_lost_when_home_scored():
    pred = _settled_pred(ft_h=2, ft_a=1)
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Away Clean Sheet", "selection": "Yes"}, pred)
    assert p == 0.0


def test_clean_sheet_no_settled_won_when_away_scored():
    pred = _settled_pred(ft_h=1, ft_a=1)
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Home Clean Sheet", "selection": "No"}, pred)
    assert p == 1.0


def test_clean_sheet_pre_ft_impossible_if_already_conceded():
    pred = _pred(score_h=1, score_a=1, p_any_more=40, exp_remaining=0.7)
    # Home already conceded a goal ⇒ Home Clean Sheet Yes can never win.
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Home Clean Sheet", "selection": "Yes"}, pred)
    assert p == 0.0


def test_clean_sheet_pre_ft_under_one_at_zero():
    """With no goals yet and low expected remaining, P(home keeps a CS)
    is high but never 1.0."""
    pred = _pred(score_h=0, score_a=0, p_any_more=20, exp_remaining=0.4)
    p = market_probability_remaining(
        {"home_team": "A", "away_team": "B",
         "market": "Home Clean Sheet", "selection": "Yes"}, pred)
    assert p is not None and 0.7 < p < 1.0
