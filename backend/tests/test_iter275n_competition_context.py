"""Iter 275n — competition-context classifier + form-weight regression."""
from __future__ import annotations


def test_classify_context_recognises_friendlies_and_leagues():
    from competition_context import (
        classify_context, is_competitive, is_friendly,
        LEAGUE, INTERNATIONAL_FRIENDLY, CLUB_FRIENDLY,
        INTERNATIONAL_COMP, CONTINENTAL_CLUB, DOMESTIC_CUP,
    )

    # International friendlies (national teams)
    assert classify_context({"league": {"name": "Friendlies", "country": "World", "type": "Cup"}}) == INTERNATIONAL_FRIENDLY

    # Club friendlies
    assert classify_context({"league": {"name": "Friendlies Clubs", "country": "World"}}) == CLUB_FRIENDLY
    assert classify_context({"league": {"name": "Pre-Season Cup", "country": "Germany"}}) == CLUB_FRIENDLY

    # Domestic league
    assert classify_context({"league": {"name": "Premier League", "country": "England", "type": "League"}}) == LEAGUE

    # Domestic cup
    assert classify_context({"league": {"name": "FA Cup", "country": "England", "type": "Cup"}}) == DOMESTIC_CUP

    # Continental
    assert classify_context({"league": {"name": "UEFA Champions League", "country": "World"}}) == CONTINENTAL_CLUB
    assert classify_context({"league": {"name": "Copa Libertadores", "country": "World"}}) == CONTINENTAL_CLUB

    # International competition
    assert classify_context({"league": {"name": "World Cup - Qualification Europe", "country": "World"}}) == INTERNATIONAL_COMP
    assert classify_context({"league": {"name": "UEFA Nations League", "country": "World"}}) == INTERNATIONAL_COMP

    # Predicates
    assert is_competitive(LEAGUE) is True
    assert is_competitive(INTERNATIONAL_FRIENDLY) is False
    assert is_friendly(INTERNATIONAL_FRIENDLY) is True
    assert is_friendly(LEAGUE) is False


def test_relevance_weight_matrix_matches_design_brief():
    from competition_context import (
        relevance_weight, LEAGUE, INTERNATIONAL_FRIENDLY,
        CLUB_FRIENDLY, INTERNATIONAL_COMP,
    )

    # Upcoming LEAGUE — league history dominates; friendlies down-weighted hard.
    assert relevance_weight(LEAGUE, LEAGUE) == 1.0
    assert relevance_weight(INTERNATIONAL_FRIENDLY, LEAGUE) <= 0.25
    assert relevance_weight(CLUB_FRIENDLY, LEAGUE) <= 0.10

    # Upcoming INTERNATIONAL_FRIENDLY — friendlies FLIP to high relevance.
    assert relevance_weight(INTERNATIONAL_FRIENDLY, INTERNATIONAL_FRIENDLY) == 1.0
    assert relevance_weight(INTERNATIONAL_COMP, INTERNATIONAL_FRIENDLY) >= 0.75
    # League history is far less relevant for national-team friendly predictions.
    assert relevance_weight(LEAGUE, INTERNATIONAL_FRIENDLY) < relevance_weight(INTERNATIONAL_COMP, INTERNATIONAL_FRIENDLY)


def test_filter_relevant_matches_tags_and_drops():
    from competition_context import (
        filter_relevant_matches, LEAGUE, INTERNATIONAL_FRIENDLY,
    )

    matches = [
        {"result": "W", "league": {"name": "Premier League", "country": "England", "type": "League"}},
        {"result": "L", "league": {"name": "Friendlies", "country": "World"}},
        {"result": "D", "league": {"name": "Championship", "country": "England", "type": "League"}},
    ]
    kept = filter_relevant_matches(matches, LEAGUE, min_weight=0.25)
    assert len(kept) == 2  # friendly dropped
    for m in kept:
        assert m.get("_ctx") == LEAGUE
        assert m.get("_form_weight") == 1.0

    # Same input, upcoming is a friendly — the friendly stays, leagues dropped.
    kept_fr = filter_relevant_matches(matches, INTERNATIONAL_FRIENDLY, min_weight=0.5)
    assert len(kept_fr) == 1
    assert kept_fr[0]["_ctx"] == INTERNATIONAL_FRIENDLY


def test_recency_weighted_form_score_honours_form_weight():
    from precision_engine import recency_weighted_form_score

    # Two identical W streaks: one with normal weight, one with tiny weight.
    full = [{"result": "W", "_form_weight": 1.0} for _ in range(5)]
    friendly = [{"result": "W", "_form_weight": 0.15} for _ in range(5)]

    # A tagged-normal streak should score 1.0.
    assert recency_weighted_form_score(full) == 1.0
    # A friendly-tagged streak still normalises to 1.0 because both num
    # and den scale by ctx_w (they still WON their friendlies) — the
    # RECENCY math is unchanged, but a MIX of tagged wins vs losses
    # correctly weights competitive results higher.
    assert recency_weighted_form_score(friendly) == 1.0

    # Now the interesting case: friendly loss + competitive win.
    mixed = [
        {"result": "L", "_form_weight": 0.15},  # friendly loss (low weight)
        {"result": "W", "_form_weight": 1.00},  # competitive win  (full weight)
    ]
    # Without the ctx weighting, this would land near 0.5 (1 W + 1 L).
    # With ctx weighting, the competitive win dominates.
    assert recency_weighted_form_score(mixed) > 0.75



def test_classify_context_catches_singular_club_friendly_variant():
    """Iter 54 defensive fix — 'Club Friendly' (singular) must also
    classify as CLUB_FRIENDLY, not fall through to LEAGUE."""
    from competition_context import classify_context, CLUB_FRIENDLY
    assert classify_context({"league": {"name": "Club Friendly", "country": "World"}}) == CLUB_FRIENDLY
    assert classify_context({"league": {"name": "Some Club Friendly Tournament", "country": "Spain"}}) == CLUB_FRIENDLY


def test_recency_form_auto_tags_when_upcoming_ctx_provided():
    """Iter 54 defensive fix — if caller bypasses filter_relevant_matches
    and matches lack `_form_weight`, precision_engine must auto-classify
    when `upcoming_ctx` is supplied, so friendlies don't silently count
    as full-weight."""
    from precision_engine import recency_weighted_form_score

    # 5 club-friendly wins with NO pre-tagged _form_weight.
    matches = [
        {"result": "W", "league": {"name": "Friendlies Clubs", "country": "World"}}
        for _ in range(5)
    ]
    # Without upcoming_ctx: legacy behaviour — friendlies count full weight.
    legacy = recency_weighted_form_score(matches)
    assert legacy == 1.0

    # With upcoming_ctx="LEAGUE": auto-weighted → effective ctx_w=0.05,
    # score STILL 1.0 because they all won (num & den scale together).
    # The critical assertion: no crash, no exception, weight was applied.
    with_ctx = recency_weighted_form_score(matches, upcoming_ctx="LEAGUE")
    assert with_ctx == 1.0  # all wins scale identically

    # Real signal test: mixed friendly-L + no upcoming vs. friendly-L
    # + upcoming=LEAGUE alongside one competitive W.
    mixed = [
        {"result": "L", "league": {"name": "Friendlies Clubs", "country": "World"}},
        {"result": "W", "league": {"name": "Premier League", "country": "England", "type": "League"}},
    ]
    without = recency_weighted_form_score(mixed)                       # legacy: ~0.5 (1W+1L)
    with_league = recency_weighted_form_score(mixed, upcoming_ctx="LEAGUE")
    # Auto-tagging must down-weight the friendly loss, pushing form higher.
    assert with_league > without
    assert with_league > 0.75
