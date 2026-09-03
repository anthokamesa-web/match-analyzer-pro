"""Iter 79 — Weekly TOP 20 Master Picks selector.

The Master engine is a purpose-built candidate builder for the approved
European majors.  Unlike Elite, it:

  * Only considers fixtures from the APPROVED_LEAGUES set.
  * Requires a real profile (`n >= 30`, `n >= 40` for HT markets).
  * Trusts the algo's confidence when it clears 78% + no red risk.
  * Applies MAX_PER_LEAGUE = 6 in the diversifier so no single league
    can dominate the weekly slate.
  * Refuses to fill to 20 with weak picks — returns fewer if warranted.
"""
import top20_master as tm
from top20_elite import HT_MARKETS


def test_is_approved_hits_and_misses():
    assert tm._is_approved("La Liga", "Spain") is True
    assert tm._is_approved("Premier League", "England") is True
    assert tm._is_approved("Serie A", "Italy") is True
    assert tm._is_approved("Jupiler Pro League", "Belgium") is True
    assert tm._is_approved("Super League", "Switzerland") is True
    # Ambiguous "Super League" must be gated by country hint
    assert tm._is_approved("Super League", "Malawi") is False
    assert tm._is_approved("Super League", "Kenya") is False
    # Non-European league — outright rejected
    assert tm._is_approved("MLS Next Pro", "USA") is False
    assert tm._is_approved("Primera C", "Argentina") is False
    # Missing name
    assert tm._is_approved("", "Spain") is False


def test_week_bounds_is_seven_days_from_monday():
    lo, hi = tm._week_bounds("2026-08-31")           # 2026-08-31 is Monday
    assert lo.startswith("2026-08-31")
    assert hi.startswith("2026-09-07")


def _base_market(overrides=None):
    m = {
        "match_id": "f1", "fixture_id": 1000, "league_id": 39,
        "league_name": "Premier League", "league_country": "England",
        "home": "A", "away": "B", "kickoff_iso": "2026-09-01T14:00:00+00:00",
        "market_type": "Double Chance", "prediction": "Home Win or Draw",
        "confidence": 88, "risk_level": "Low",
        "outcome": None, "rationale": "", "betway_eligible": True,
    }
    if overrides:
        m.update(overrides)
    return m


def _profile(n=500, wins=350, r20_wins=17, r20_n=20, r10_wins=8, r10_n=10):
    return {
        "n": n, "wins": wins,
        "accuracy": wins / n if n else 0,
        "shrunk_acc": (wins + 0.60 * 15) / (n + 15),
        "recent_20_wins": r20_wins, "recent_20_n": r20_n,
        "recent_10_wins": r10_wins, "recent_10_n": r10_n,
        "recent_20_acc": (r20_wins / r20_n) if r20_n else None,
        "recent_10_acc": (r10_wins / r10_n) if r10_n else None,
        "consistency_score": 0.85, "volatility": 0.05,
    }


def test_score_master_candidate_admits_strong_dc():
    """A 88%-confidence DC pick with a 500-sample 70% profile + strong
    recent form should be admitted at Tier A/B quality."""
    cand = tm._score_master_candidate(_base_market(), _profile())
    assert cand is not None
    assert cand["quality_score"] > 80
    assert cand["sample_size"] == 500
    assert cand["tier_label"] in ("A+", "A", "B")


def test_score_master_candidate_rejects_thin_profile():
    """Under MASTER_MIN_SAMPLE (30) — reject even with 90% conf."""
    cand = tm._score_master_candidate(_base_market({"confidence": 90}),
                                       _profile(n=20, wins=15))
    assert cand is None


def test_score_master_candidate_rejects_low_confidence():
    """Confidence < 78 → reject."""
    cand = tm._score_master_candidate(_base_market({"confidence": 60}), _profile())
    assert cand is None


def test_score_master_candidate_rejects_high_risk():
    cand = tm._score_master_candidate(_base_market({"risk_level": "High"}), _profile())
    assert cand is None


def test_score_master_candidate_rejects_below_acc_floor():
    """DC market with 50% historical acc — below MASTER_REJECT_ACC 55%."""
    cand = tm._score_master_candidate(_base_market(), _profile(n=500, wins=250))
    assert cand is None


def test_ht_market_needs_bigger_sample_and_higher_acc():
    """HT markets: n>=40 AND acc>=65%.  Test that 30-sample HT fails."""
    ht_market = _base_market({"market_type": "HT BTTS", "prediction": "No"})
    # n=30 fails the HT-specific sample floor (40)
    assert tm._score_master_candidate(ht_market, _profile(n=30, wins=24)) is None
    # 60% HT accuracy fails the HT-specific reject floor (65)
    weak = _profile(n=60, wins=36)
    assert tm._score_master_candidate(ht_market, weak) is None
    # n=60 and 80% acc — should pass
    strong = _profile(n=60, wins=48, r20_wins=17, r20_n=20)
    cand = tm._score_master_candidate(ht_market, strong)
    assert cand is not None
    assert cand["quality_score"] > 80


def test_score_master_candidate_rejects_cold_recent_form():
    """A 500-sample 70% profile with recent_20 = 30% signals a cold
    streak — Master rejects (recent_20 must be >= acc - 10pp)."""
    p = _profile(n=500, wins=350, r20_wins=6, r20_n=20)  # r20 = 30%
    cand = tm._score_master_candidate(_base_market(), p)
    assert cand is None


def test_league_cap_applied_in_diversifier():
    """MAX_PER_LEAGUE (6) prevents any single league from dominating."""
    # 12 fake candidates all in Premier League (id=39)
    candidates = []
    for i in range(12):
        candidates.append({
            "match_id": f"fid{i}", "league_id": 39, "league_name": "Premier League",
            "market_type": "Double Chance", "prediction": "Home Win or Draw",
            "quality_score": 95 - i * 0.1, "confidence": 88, "tier_label": "A+",
        })
    picked = tm._apply_league_cap(candidates, target=20)
    assert len(picked) == 6
    assert all(p["league_name"] == "Premier League" for p in picked)


def test_league_cap_diversifies_across_leagues():
    """When multiple leagues are available, no league exceeds the cap."""
    candidates = []
    for lg_id, lg_name in [(39, "Premier League"), (140, "La Liga"), (61, "Ligue 1"), (78, "Bundesliga")]:
        for i in range(8):
            candidates.append({
                "match_id": f"{lg_name}-{i}", "league_id": lg_id, "league_name": lg_name,
                "market_type": "Double Chance", "prediction": "Home Win or Draw",
                "quality_score": 95 - i * 0.05, "confidence": 88, "tier_label": "A+",
            })
    picked = tm._apply_league_cap(candidates, target=20)
    from collections import Counter
    counts = Counter(p["league_name"] for p in picked)
    assert len(picked) == 20
    for lg, n in counts.items():
        assert n <= 6, f"{lg} exceeded cap: {n}"


def test_ht_max_share_of_target_still_applies():
    """HT_MAX_SHARE_OF_TARGET (30%) still capped in Master."""
    # 20 strong HT BTTS candidates + 20 DC — HT should be limited to 6
    candidates = []
    for i in range(20):
        candidates.append({
            "match_id": f"ht{i}", "league_id": 39 + i, "league_name": f"L{i}",
            "market_type": "HT BTTS", "prediction": "No",
            "quality_score": 95 - i * 0.01, "confidence": 90, "tier_label": "A+",
        })
    for i in range(20):
        candidates.append({
            "match_id": f"dc{i}", "league_id": 200 + i, "league_name": f"L{i+100}",
            "market_type": "Double Chance", "prediction": "Home Win or Draw",
            "quality_score": 92 - i * 0.01, "confidence": 88, "tier_label": "A",
        })
    candidates.sort(key=lambda c: -c["quality_score"])
    picked = tm._apply_league_cap(candidates, target=20)
    ht_ct = sum(1 for p in picked if p["market_type"] in HT_MARKETS)
    assert ht_ct <= 6, f"HT count {ht_ct} exceeded 30% cap"
