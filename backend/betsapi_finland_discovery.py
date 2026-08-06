"""
Iter 205d — BetsAPI parallel live-fixture discovery for Gold Finland.

API-Sports' ``/fixtures?live=all`` does not enumerate every active
Finnish fixture (it commonly omits Kolmonen, lower-tier Kakkonen groups
and the Finland U21 league).  BetsAPI's ``/v3/events/inplay?sport_id=1``
DOES enumerate them, so this module pulls that list, filters Finland
events, and builds the same ``MatchSnapshot`` shape the rest of the
pipeline expects.

The two providers' fixture id-spaces don't collide in practice, but to
guarantee uniqueness we offset BetsAPI ids by ``BETS_FIXTURE_OFFSET``
(1 billion) before persisting.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from live_next_goal_engine import MatchSnapshot

logger = logging.getLogger(__name__)

BETS_FIXTURE_OFFSET = 1_000_000_000


def _name_norm(name: str) -> str:
    from team_name_matching import name_norm
    return name_norm(name)


def _is_finland_event(ev: Dict[str, Any]) -> bool:
    league = ev.get("league") or {}
    name = (league.get("name") or "").lower()
    cc = (ev.get("cc") or "").lower()
    if cc == "fi":
        return True
    if name.startswith("finland ") or " finland " in name or name.endswith(" finland"):
        return True
    # BetsAPI tier markers — same set as the engine's name fallback.
    for marker in (
        "veikkausliiga",
        "ykkösliiga", "ykkonen", "ykkönen", "ykkosliiga",
        "kakkonen", "kolmonen", "nelonen", "vitonen",
        "suomen cup", "suomi cup", "finnish league cup",
        "kansallinen liiga", "naisten liiga", "naisten ykkönen", "naisten ykkonen",
        "sm-sarja", "u17 sm", "u19 sm", "u20 sm",
        "finland u17", "finland u19", "finland u20", "finland u21",
    ):
        if marker in name:
            return True
    return False


def _normalise_team_stats(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Match the same shape the API-Sports normaliser produces, so
    `live_next_goal_engine.predict()` and the Gold Finland engine see a
    consistent stat block."""
    def g(*keys, default=0):
        for k in keys:
            if k in raw and raw[k] is not None:
                return raw[k]
        return default
    return {
        "dangerous_attacks":  g("dangerous_attacks", default=0),
        "attacks":            g("attacks", default=0),
        "shots_on_target":    g("shots_on_target", default=0),
        "shots_off_target":   g("shots_off_target", default=0),
        "blocked_shots":      g("blocked_shots", default=0),
        "total_shots":        g("total_shots", default=0),
        "big_chances":        g("big_chances", default=0),
        "xg":                 float(g("expected_goals", "xg", default=0) or 0),
        "xg_recent":          0.0,
        "possession":         g("ball_possession", "possession", default=0),
        "passing_accuracy":   g("passing_accuracy", default=80),
        "corners":            g("corners", default=0),
        "free_kicks_attacking": g("free_kicks", default=0),
        "red_cards":          g("red_cards", default=0),
        "yellow_cards":       g("yellow_cards", default=0),
        "attacking_subs":     0, "defensive_subs": 0, "formation_changes": 0,
        "recent_form":        50,
        "goals_scored_last10":   0,
        "goals_conceded_last10": 0,
        "h2h_scoring_rate":   0.5,
    }


def discover_finland_events(
    *, exclude_team_pairs: Set[Tuple[str, str]],
) -> List[Dict[str, Any]]:
    """Return the raw BetsAPI events for Finnish live fixtures that are
    NOT already covered by ``exclude_team_pairs`` (set of normalised
    ``(home, away)`` tuples already processed via API-Sports).

    Uses fuzzy team-name matching (via ``team_name_matching.name_match``)
    so "FC Ilves vs TPS" (BetsAPI) is correctly recognised as the same
    fixture as "Ilves vs Turku PS" (API-Sports).
    """
    try:
        from betsapi_live_stats import _fetch_inplay
        events = _fetch_inplay()
    except Exception as e:
        logger.warning(f"BetsAPI Finland discovery: inplay fetch failed: {e}")
        return []

    try:
        from team_name_matching import name_match
    except Exception:
        name_match = lambda a, b: _name_norm(a) == _name_norm(b)  # noqa: E731

    # Convert exclude into a list of (h_norm, a_norm, meta) tuples so we
    # can run fuzzy matching against each candidate.  The optional
    # `meta` tuple (score_h, score_a, minute) lets us catch acronym
    # pairs the name matcher misses ("TPS" ↔ "Turku PS").
    exclude_pairs_list = list(exclude_team_pairs)

    def _ev_score_minute(ev: Dict[str, Any]) -> Tuple[int, int, int]:
        ss = ev.get("ss") or ""
        try:
            if "-" in ss:
                sh, sa = ss.split("-", 1)
                sh, sa = int(sh.strip()), int(sa.strip())
            else:
                sh, sa = 0, 0
        except Exception:
            sh, sa = 0, 0
        try:
            mn = int((ev.get("timer") or {}).get("tm") or 0)
        except Exception:
            mn = 0
        return sh, sa, mn

    def _already_covered(h: str, a: str, ev_meta=None) -> bool:
        for entry in exclude_pairs_list:
            if len(entry) == 2:
                eh, ea = entry
                meta = None
            else:
                eh, ea, meta = entry[0], entry[1], entry[2]
            name_hit = (
                (name_match(h, eh) and name_match(a, ea)) or
                (name_match(h, ea) and name_match(a, eh))
            )
            if name_hit:
                return True
            # Soft fallback: at least one side fuzz-matches AND score
            # matches AND minute within ±2.  Filters out random
            # cross-league coincidences.
            if meta is not None and ev_meta is not None:
                one_side = (
                    name_match(h, eh) or name_match(h, ea) or
                    name_match(a, eh) or name_match(a, ea)
                )
                if one_side and meta[0] == ev_meta[0] and meta[1] == ev_meta[1] \
                        and abs(meta[2] - ev_meta[2]) <= 2:
                    return True
        return False

    out: List[Dict[str, Any]] = []
    for ev in events:
        if not _is_finland_event(ev):
            continue
        h_name = ((ev.get("home") or {}).get("name") or "").strip()
        a_name = ((ev.get("away") or {}).get("name") or "").strip()
        if not h_name or not a_name:
            continue
        if _already_covered(h_name, a_name, _ev_score_minute(ev)):
            continue  # already covered by API-Sports
        out.append(ev)
    return out


def build_snapshot_from_event(ev: Dict[str, Any]) -> Optional[MatchSnapshot]:
    """Build a ``MatchSnapshot`` directly from a BetsAPI inplay event.

    Pulls full /v1/event/view stats lazily for richer per-side numbers
    (SOT, dangerous attacks, etc.); falls back to an empty stat block
    when BetsAPI hasn't started shipping stats yet (e.g. minute 0 / 1).
    """
    try:
        from betsapi_live_stats import (
            _fetch_event_stats, _normalise_stats_block,
            _extract_minute, _extract_score, _extract_ht_score, _extract_status,
        )
        bets_id = ev.get("id")
        if not bets_id:
            return None
        try:
            bets_id_int = int(bets_id)
        except (TypeError, ValueError):
            return None
        h = (ev.get("home") or {})
        a = (ev.get("away") or {})
        h_name = (h.get("name") or "").strip()
        a_name = (a.get("name") or "").strip()
        if not h_name or not a_name:
            return None

        minute = _extract_minute(ev)
        score = _extract_score(ev)
        status = _extract_status(ev)
        ht_score = _extract_ht_score(ev)

        raw_stats = _fetch_event_stats(bets_id) or {}
        block = _normalise_stats_block(raw_stats) if raw_stats else {0: {}, 1: {}}
        home_stats = _normalise_team_stats(block.get(0, {}) or {})
        away_stats = _normalise_team_stats(block.get(1, {}) or {})

        league = ev.get("league") or {}
        league_block = {
            "id": league.get("id"),
            # Strip the "Finland " prefix BetsAPI uses so the league name
            # reads naturally in the UI ("Kolmonen - Group A" not
            # "Finland Kolmonen - Group A").
            "name": (league.get("name") or "").replace("Finland ", "", 1) or league.get("name"),
            "country": "Finland",
            "logo": None,
            "flag": None,
        }

        snap = MatchSnapshot(
            fixture_id=BETS_FIXTURE_OFFSET + bets_id_int,
            minute=int(minute or 0),
            status=status or "1H",
            home_team=h_name,
            away_team=a_name,
            score_home=int(score.get("home") or 0),
            score_away=int(score.get("away") or 0),
            home=home_stats,
            away=away_stats,
        )
        snap.data_source = "betsapi"  # type: ignore[attr-defined]
        snap.ht_score = ht_score      # type: ignore[attr-defined]
        snap.league = league_block    # type: ignore[attr-defined]
        snap.home_logo = h.get("image_id")  # type: ignore[attr-defined]
        snap.away_logo = a.get("image_id")  # type: ignore[attr-defined]
        return snap
    except Exception as e:
        logger.warning(f"BetsAPI snapshot build failed for ev {ev.get('id')}: {e}")
        return None
