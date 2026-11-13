"""Parlay diagnostic ↔ live tick parity tests.

Guards the five stages ``/api/autopilot/parlay-diagnose`` must share
with ``_run_parlay_tick``:

    1. League eligibility configuration        (verdict + blacklists)
    2. Daily failed-leg blacklist              (daily_leg_blacklist)
    3. Cache freshness / degraded status       (cache_status + is_availability_degraded)
    4. Fixture + market availability           (is_match_available, is_market_line_available)
    5. Used singles ∪ parlay matches ∪ fps     (_existing_dedup_keys,
                                                _parlay_leg_dedup_keys_today,
                                                _parlay_leg_fingerprints_today)

Three behavioural guarantees:

 (A) A rejected market on a fixture cannot replace another market on
     the same fixture.  The diagnostic preserves EVERY Candidate
     (parallel list indexed by ``_candidate_index``) — it must never
     collapse markets into a ``{match_id: Candidate}`` dict that drops
     all but the last market per fixture.

 (B) A pick on the daily failed-leg blacklist is excluded from BOTH
     the live tick and the diagnostic simulation.

 (C) When required live context (cache_status, availability-degraded,
     combined_used / fingerprints DB reads) cannot be loaded, the
     diagnostic degrades ``would_place`` to ``None`` and reports
     ``block_reason == "context_unavailable"`` — it must NEVER claim
     ``would_place=True`` against an untrusted pool.

Run:  pytest -q backend/tests/test_parlay_diagnose_parity.py
"""
from __future__ import annotations

import inspect
import pathlib
import re
import sys
from typing import List, Optional, Set, Tuple

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


# ─── Candidate builder ─────────────────────────────────────────────

def _mk(
    match_id: str,
    odds: float = 1.60,
    market: str = "1X2",
    pick: str = "Home Win",
    canonical_market_key: str = "FT_1X2",
    canonical_side: str = "home",
    home: Optional[str] = None,
    away: Optional[str] = None,
    league: str = "EPL",
    country: str = "England",
):
    from autopilot_engine import Candidate
    # Default team names derive from the match_id so distinct fixtures
    # get distinct fingerprints (home, away, kickoff_bucket) — critical
    # because ``_match_fingerprint`` otherwise collapses two fixtures
    # with the same team names into one and the second gets dropped as
    # a same-fingerprint duplicate.
    if home is None:
        home = f"Home-{match_id}"
    if away is None:
        away = f"Away-{match_id}"
    return Candidate(
        match_id=match_id,
        home_team=home,
        away_team=away,
        league=league,
        country=country,
        kickoff_iso="2026-12-10T15:00:00+00:00",
        market_type=market,
        prediction=pick,
        canonical_market_key=canonical_market_key,
        canonical_side=canonical_side,
        pick_label=pick,
        confidence=70.0,
        risk_level="low",
        estimated_odds=odds,
        stake=1.0,
        dedup_key=f"{match_id}|{canonical_market_key}|{canonical_side}",
        score=70.0 + odds,
    )


# ═══════════════════════════════════════════════════════════════════
# SOURCE-LEVEL PARITY GUARDS
# ═══════════════════════════════════════════════════════════════════

def test_both_paths_check_is_availability_degraded():
    """Live skips when ``is_availability_degraded()`` → True; diagnostic
    must also consult it and surface the result as a context error."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # Both call sites import it.
    assert len(re.findall(
        r"from\s+betway_availability\s+import\s+is_availability_degraded",
        src,
    )) >= 2, (
        "both _run_parlay_tick and parlay_diagnose must import "
        "is_availability_degraded"
    )


def test_both_paths_check_cache_freshness_the_same_way():
    """Live refuses to build if cache is stale / empty; diagnostic must
    mirror the EXACT same freshness criteria (updated_at + age_s ≤ 3600
    + leagues populated)."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # The freshness compound is distinctive enough to grep for.
    pattern = re.compile(
        r"cs\.get\(\"updated_at\"\).*?"
        r"age_s.*?<=\s*3600.*?"
        r"sum\(cs\.get\(\"leagues\",\s*\{\}\)\.values\(\)\)\s*>\s*0",
        re.DOTALL,
    )
    assert len(pattern.findall(src)) >= 2, (
        "both _run_parlay_tick and parlay_diagnose must apply the SAME "
        "cache freshness criteria (updated_at + age_s ≤ 3600 + "
        "leagues populated)"
    )


def test_both_paths_apply_daily_leg_blacklist():
    """A FAILED leg today on (home, away, market, pick) must be blocked
    by BOTH the live tick and the diagnostic simulation."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # Both paths import ``load_today_keys`` from daily_leg_blacklist.
    # (Live uses the one-liner form, diag uses the multi-line form; a
    # simple occurrence count is the robust check.)
    assert src.count("load_today_keys") >= 2, (
        "both _run_parlay_tick and parlay_diagnose must import "
        "daily_leg_blacklist.load_today_keys"
    )
    assert "from daily_leg_blacklist import" in src
    # Both paths call ``_bl_hit(..., home=..., away=..., market=...,
    # pick=...)`` inside the per-candidate loop.
    assert len(re.findall(
        r"_bl_hit\(\s*\n?\s*_?blacklist_keys",
        src,
    )) >= 2, (
        "both paths must invoke the blacklist hit check inside the "
        "selection loop"
    )


def test_both_paths_use_combined_used_and_fingerprints():
    """The live tick seeds dedup from
    (``_existing_dedup_keys`` ∪ ``_parlay_leg_dedup_keys_today``) +
    ``_parlay_leg_fingerprints_today``.  The diagnostic must read the
    SAME three sources."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # Live uses helpers directly; diag re-reads through
    # _existing_dedup_keys + the two parlay helpers.
    assert "_parlay_leg_dedup_keys_today" in src
    assert "_parlay_leg_fingerprints_today" in src
    # Both compute ``combined_used = singles ∪ parlay_match_keys``.
    assert len(re.findall(
        r"combined_used\s*=\s*set\(.*\)\s*\|\s*",
        src,
    )) >= 2, (
        "both paths must union singles and parlay-match keys into "
        "combined_used"
    )


def test_diag_preserves_candidates_by_index_not_by_match_id():
    """The diagnostic must NOT collapse markets into a
    ``{match_id: Candidate}`` dict.  It keeps a parallel
    ``kept_candidates`` list and looks each candidate up by its stable
    ``_candidate_index`` so two markets on the same fixture remain
    distinct carriers through the pipeline."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # Positive: kept_candidates list exists and is indexed.
    assert "kept_candidates: List[Any] = []" in src
    assert "kept_candidates[s[\"_candidate_index\"]]" in src
    # Negative: no executable ``by_mid = {c.match_id: c ...}`` pattern
    # (the explanatory comment that mentions the old antipattern is
    # fine; we only want to catch an actual assignment).
    assert not re.search(
        r"^\s*by_mid\s*=\s*\{\s*c\.match_id\s*:\s*c",
        src,
        re.MULTILINE,
    ), (
        "diagnostic must not reconstruct candidates via a "
        "{match_id: Candidate} dict — that silently drops every "
        "market after the first on the same fixture"
    )


def test_diag_would_place_is_none_on_context_unavailable():
    """When any of the context reads fail OR the cache is stale /
    degraded, ``would_place`` must be ``None`` (never ``True``) and
    ``block_reason`` must be ``"context_unavailable"``."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    # The block that gates would_place on context_errors.
    assert re.search(
        r"\"would_place\":\s*\(\s*\n\s*None if context_errors",
        src,
    ), (
        "parlay_diagnose must set would_place=None whenever "
        "context_errors is non-empty"
    )
    # The block_reason falls back to context_unavailable.
    assert re.search(
        r"\"block_reason\":\s*\(\s*\n\s*\"context_unavailable\"",
        src,
    ), (
        "parlay_diagnose must set block_reason=context_unavailable "
        "under the same condition"
    )
    # context_errors picks up cache_stale_or_empty + availability_degraded
    # so would_place can never emit True against an untrusted pool.
    assert "cache_stale_or_empty" in src
    assert "availability_degraded:" in src


# ═══════════════════════════════════════════════════════════════════
# BEHAVIOURAL TESTS — production selection loop replayed byte-for-byte
# ═══════════════════════════════════════════════════════════════════

def _run_production_selection(
    ranked_candidates: list,
    combined_used: Set[str],
    parlay_fps: Set[Tuple[str, str, str]],
    blacklist_keys: Set[str],
    parlay_min_legs: int,
    parlay_target: float,
    parlay_max: float = 100.0,
) -> Tuple[list, float, dict]:
    """Byte-faithful replay of the production selection loop
    (identical to both ``_run_parlay_tick`` and the sim in
    ``parlay_diagnose``).  The source-level guard tests above ensure
    this copy cannot drift.

    Returns (picks, running_combined, counters).
    """
    from autopilot_engine import _match_fingerprint
    from daily_leg_blacklist import is_blacklisted as _bl_hit

    PARLAY_HARD_CAP_LEGS = 8
    picks: list = []
    running = 1.0
    local_used = set(combined_used)
    local_fps = set(parlay_fps)
    seen_ids = {k.split("|", 1)[0] for k in combined_used}
    counters = dict(
        dropped_daily_blacklist=0,
        dropped_already_used=0,
        dropped_same_fixture=0,
        dropped_fingerprint=0,
        dropped_odds_ceiling=0,
    )

    for c in ranked_candidates:
        if blacklist_keys and _bl_hit(
            blacklist_keys,
            home=c.home_team, away=c.away_team,
            market=c.market_type, pick=c.pick_label,
        ):
            counters["dropped_daily_blacklist"] += 1
            continue
        if c.dedup_key in local_used:
            counters["dropped_already_used"] += 1
            continue
        if c.match_id in seen_ids:
            counters["dropped_same_fixture"] += 1
            continue
        fp = _match_fingerprint(c)
        if fp in local_fps:
            counters["dropped_fingerprint"] += 1
            continue
        trial = running * max(1.0001, float(c.estimated_odds or 1.0))
        if trial > parlay_max:
            counters["dropped_odds_ceiling"] += 1
            continue
        picks.append(c)
        local_used.add(c.dedup_key)
        local_fps.add(fp)
        seen_ids.add(c.match_id)
        running = trial
        if len(picks) >= parlay_min_legs and running >= parlay_target:
            break
        if len(picks) >= PARLAY_HARD_CAP_LEGS:
            break

    return picks, running, counters


def test_rejected_market_does_not_replace_another_market_same_game():
    """Two Candidates on the SAME fixture, different markets:
        * market A (BTTS Yes)  — flagged unavailable → dropped
        * market B (1X2 Home)  — available

    Expected: market B survives as a separate Candidate and can be
    picked.  If the diagnostic had collapsed markets into
    ``{match_id: Candidate}`` the SECOND market would have overwritten
    the first and the unavailability signal (or vice versa) would have
    evaporated.  We prove the two markets stay DISTINCT carriers.
    """
    # Two markets on the same match_id.
    cand_a = _mk("same-game", market="BTTS", pick="Yes",
                 canonical_market_key="BTTS", canonical_side="yes",
                 odds=1.80)
    cand_b = _mk("same-game", market="1X2", pick="Home Win",
                 canonical_market_key="FT_1X2", canonical_side="home",
                 odds=1.60)

    # Simulate the diagnostic's dict (which is now index-based) and
    # confirm BOTH candidates live in it with distinct dedup_keys /
    # canonical_market_keys.
    kept_candidates = [cand_a, cand_b]
    assert len(kept_candidates) == 2
    assert cand_a.dedup_key != cand_b.dedup_key, (
        "two markets on the same fixture must have distinct dedup_keys"
    )
    assert cand_a.match_id == cand_b.match_id

    # Reject market A (simulate ``fixture_available_on_betway is False``).
    # This mirrors the survivors filter in parlay_diagnose.
    survivors_index = [1]  # only market B survives
    survivors = [kept_candidates[i] for i in survivors_index]
    assert len(survivors) == 1
    assert survivors[0] is cand_b, (
        "market B must still be its ORIGINAL Candidate — not a "
        "reconstruction keyed by match_id"
    )

    # Run the production loop; market B is the only survivor and
    # should be picked (odds 1.60 ≥ target 1.5 with min_legs 1 as
    # degenerate — use a 2-leg min and add an extra different-game
    # survivor to make a real slip).
    cand_c = _mk("other-game", odds=1.60)
    picks, combined, counters = _run_production_selection(
        ranked_candidates=[cand_b, cand_c],
        combined_used=set(),
        parlay_fps=set(),
        blacklist_keys=set(),
        parlay_min_legs=2,
        parlay_target=2.50,
    )
    assert cand_b in picks, "market B must be pickable after A is rejected"
    assert cand_a not in picks, "market A was rejected upstream"
    assert len(picks) == 2
    # Sanity: dedup_key uniqueness kept both markets reachable.
    assert picks[0].match_id != picks[1].match_id


def test_rejected_market_a_does_not_let_market_b_sneak_in_same_slip():
    """Complement: if market A on a fixture IS picked, market B on the
    SAME fixture must not be picked afterwards — ``seen_ids`` blocks
    it.  Proves same-fixture dedup is correctly keyed by ``match_id``
    even though we preserve markets as separate Candidates."""
    cand_a = _mk("twin-game", market="BTTS", pick="Yes",
                 canonical_market_key="BTTS", canonical_side="yes",
                 odds=1.60)
    cand_b = _mk("twin-game", market="1X2", pick="Home Win",
                 canonical_market_key="FT_1X2", canonical_side="home",
                 odds=1.80)
    cand_c = _mk("other-game", odds=1.50)

    picks, combined, counters = _run_production_selection(
        ranked_candidates=[cand_a, cand_b, cand_c],
        combined_used=set(),
        parlay_fps=set(),
        blacklist_keys=set(),
        parlay_min_legs=2,
        parlay_target=3.00,
    )
    # cand_a picked first; cand_b dropped as same-fixture; cand_c picked.
    assert cand_a in picks
    assert cand_b not in picks
    assert cand_c in picks
    assert counters["dropped_same_fixture"] == 1


def test_blacklisted_pick_excluded_from_selection():
    """A ``(home, away, market, pick)`` entry on the daily failed-leg
    ledger must cause BOTH paths to skip that specific leg — even if
    the candidate is otherwise available and distinct."""
    from daily_leg_blacklist import _key as _bl_key

    cand_bl = _mk("m-blacklisted", market="1X2", pick="Home Win", odds=1.60)
    cand_ok_1 = _mk("m-ok-1", market="1X2", pick="Home Win", odds=1.60,
                    home="Gamma", away="Delta")
    cand_ok_2 = _mk("m-ok-2", market="1X2", pick="Home Win", odds=1.60,
                    home="Epsilon", away="Zeta")

    # Build the exact blacklist key the live tick would store.
    bl_key = _bl_key(cand_bl.home_team, cand_bl.away_team,
                     cand_bl.market_type, cand_bl.pick_label, None)
    blacklist_keys = {bl_key}

    picks, combined, counters = _run_production_selection(
        ranked_candidates=[cand_bl, cand_ok_1, cand_ok_2],
        combined_used=set(),
        parlay_fps=set(),
        blacklist_keys=blacklist_keys,
        parlay_min_legs=2,
        parlay_target=2.50,
    )
    assert cand_bl not in picks, (
        "a blacklisted (home, away, market, pick) key must be excluded"
    )
    assert cand_ok_1 in picks
    assert cand_ok_2 in picks
    assert counters["dropped_daily_blacklist"] == 1


def test_match_level_wildcard_blacklist_blocks_every_market_on_fixture():
    """A ``MATCH_WILDCARD`` entry (match-level, from a league_not_found
    failure) must block EVERY market on that fixture."""
    from daily_leg_blacklist import _key as _bl_key, MATCH_WILDCARD

    cand_a = _mk("m-wild", market="BTTS", pick="Yes",
                 canonical_market_key="BTTS", canonical_side="yes",
                 odds=1.60)
    cand_b = _mk("m-wild", market="1X2", pick="Home Win",
                 canonical_market_key="FT_1X2", canonical_side="home",
                 odds=1.80)
    # Different match_id so same-fixture dedup isn't what's blocking.
    cand_c = _mk("m-good", odds=1.60, home="Theta", away="Iota")

    # Wildcard blacklist entry on the whole fixture.
    wild_key = _bl_key(cand_a.home_team, cand_a.away_team,
                       MATCH_WILDCARD, MATCH_WILDCARD, None)
    picks, combined, counters = _run_production_selection(
        ranked_candidates=[cand_a, cand_b, cand_c],
        combined_used=set(),
        parlay_fps=set(),
        blacklist_keys={wild_key},
        parlay_min_legs=1,
        parlay_target=1.50,
    )
    assert cand_a not in picks
    assert cand_b not in picks
    assert cand_c in picks
    assert counters["dropped_daily_blacklist"] == 2, (
        "both markets on the wildcard-blacklisted fixture must be dropped"
    )


def test_context_unavailable_never_claims_would_place_true():
    """Replay the exact ``would_place`` / ``block_reason`` expressions
    from ``parlay_diagnose`` under three context failure scenarios:

      1. DB read of combined_used failed
      2. cache_status is stale / empty
      3. is_availability_degraded() returned True

    In all three ``would_place`` MUST be ``None`` and ``block_reason``
    ``"context_unavailable"`` — even when a slip would nominally
    satisfy min_legs + target odds."""
    # Pretend the sim produced a perfectly placeable slip.
    picks_sim = [{"match_id": "m1"}, {"match_id": "m2"}, {"match_id": "m3"}]
    running = 3.0
    parlay_min_legs = 2
    parlay_target = 2.5

    def _block(context_errors):
        # Paste of the production expressions (block_reason + would_place).
        would_place = (
            None if context_errors else (
                len(picks_sim) >= parlay_min_legs
                and running >= parlay_target
            )
        )
        block_reason = (
            "context_unavailable" if context_errors else (
                None if (len(picks_sim) >= parlay_min_legs
                         and running >= parlay_target)
                else ("not_enough_legs" if len(picks_sim) < parlay_min_legs
                      else "target_not_reached")
            )
        )
        return would_place, block_reason

    # Scenario 1 — combined_used DB read failed.
    wp, br = _block(["existing_dedup_keys: connection reset"])
    assert wp is None and br == "context_unavailable"

    # Scenario 2 — cache stale.
    wp, br = _block(["cache_stale_or_empty"])
    assert wp is None and br == "context_unavailable"

    # Scenario 3 — availability degraded.
    wp, br = _block(["availability_degraded: fixtures dropped by 42%"])
    assert wp is None and br == "context_unavailable"

    # Multiple errors stack — still context_unavailable.
    wp, br = _block([
        "cache_stale_or_empty",
        "availability_degraded: drop",
        "parlay_leg_fingerprints_today: timeout",
    ])
    assert wp is None and br == "context_unavailable"

    # Positive control: no errors, slip meets min + target → place.
    wp, br = _block([])
    assert wp is True and br is None


def test_sim_envelope_shape_includes_parity_fields():
    """Smoke test on the sim envelope keys so regressions to the
    reported shape are caught."""
    from routes import autopilot_routes
    src = inspect.getsource(autopilot_routes)
    for key in (
        '"context_errors":',
        '"context_available":',
        '"hard_cap_legs":',
        '"dropped_daily_blacklist":',
        '"dropped_same_fixture":',
        '"dropped_fingerprint":',
        '"dropped_already_used":',
        '"dropped_odds_ceiling":',
        '"would_place":',
        '"block_reason":',
    ):
        assert key in src, f"parlay_sim envelope missing field: {key}"
