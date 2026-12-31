"""
Accuracy Tracker.

Periodically pulls finished matches from API-Sports for matches we have
predictions for, then compares the actual result against our stored
prediction (per market) and aggregates accuracy.

Stores results in:
    db.prediction_results  — per-prediction outcome (one doc per match per market)
    db.accuracy_summary    — rolled-up stats by market and risk_level
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, List, Optional, Any
from hidden_picks import is_hidden, refresh as refresh_hidden

import requests

logger = logging.getLogger(__name__)

API_BASE_URL = "https://v3.football.api-sports.io"


# Iter 76 — Direction-aware market labels for the Accuracy dashboard.
# BTTS and HT BTTS are binary markets whose Yes and No sides can have
# very different hit rates (see Iter 75 post-mortem: BTTS Yes hit 56.4%
# while the legacy flipped No bucket hit 43.1%).  Grouping them under a
# single "Both Teams to Score (BTTS)" line hides that gap.  This helper
# emits four separate keys for the dashboard while leaving the raw
# `market_type` unchanged everywhere else.
#
# Iter 84 — Extended to every binary-side market the user requested for
# the Quantum dashboard: HT O/U 0.5, Over/Under 1.5, Over/Under 2.5,
# Over/Under 3.5, and Goal Before 15'.  Same rule: real hit rates for
# the Over side and the Under side of the same market differ enough
# that collapsing them into one row hides the truth.
_DIRECTION_AWARE_MARKETS = {
    # (yes/over label, no/under label)
    "Both Teams to Score (BTTS)": ("BTTS Yes", "BTTS No"),
    "HT BTTS":                     ("HT BTTS Yes", "HT BTTS No"),
    "Goal Before 15'":             ("Goal Before 15' Yes", "Goal Before 15' No"),
    "HT O/U 0.5":                  ("HT Over 0.5 Goals", "HT Under 0.5 Goals"),
    "HT O/U 1.5":                  ("HT Over 1.5 Goals", "HT Under 1.5 Goals"),
    # Iter 85b — labels made explicit ("Goals") so they can't be
    # confused with the Cards / Corners Over-Under rows on the
    # accuracy dashboard.
    "Over/Under 1.5":              ("Over 1.5 Goals", "Under 1.5 Goals"),
    "Over/Under 2.5":              ("Over 2.5 Goals", "Under 2.5 Goals"),
    "Over/Under 3.5":              ("Over 3.5 Goals", "Under 3.5 Goals"),
}


def _display_market_key(market_type: str, prediction: Optional[str]) -> str:
    """Return the market key used by the Accuracy dashboard.

    For every binary-side market in `_DIRECTION_AWARE_MARKETS`, split
    by prediction direction (Yes/No or Over/Under) so each side gets
    its own accuracy row.  All other market types pass through
    unchanged.
    """
    split = _DIRECTION_AWARE_MARKETS.get(market_type)
    if not split:
        return market_type
    pos_label, neg_label = split
    p = (prediction or "").strip().lower()
    if p.startswith("yes"):
        return pos_label
    if p.startswith("no"):
        return neg_label
    if p.startswith("over"):
        return pos_label
    if p.startswith("under"):
        return neg_label
    return market_type  # unknown direction — keep the generic key


def _fetch_fixture_result(api_key: str, fixture_id: int) -> Optional[Dict]:
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures",
            headers={"x-apisports-key": api_key},
            params={"id": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        resp = data.get("response", [])
        return resp[0] if resp else None
    except Exception as e:
        logger.error(f"Result fetch failed for fixture {fixture_id}: {e}")
        return None


def _fetch_fixture_stats(api_key: str, fixture_id: int) -> Optional[Dict[str, int]]:
    """Fetch corner / card totals from API-Sports `/fixtures/statistics`.

    Returns `{corners, yellow_cards, red_cards, total_cards}` or None on
    failure.  Cheap (~1 request per fixture; only called when we have a
    Corners or Cards market on that fixture).
    """
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/statistics",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        resp = data.get("response") or []
        if not resp:
            return None
        corners = 0
        yellow = 0
        red = 0
        for team_block in resp:
            for s in team_block.get("statistics") or []:
                t = (s.get("type") or "").lower()
                v = s.get("value")
                # API-Sports returns int or None or "0%" for some types.
                try:
                    n = int(v) if isinstance(v, (int, float)) else int(str(v).strip().rstrip("%") or 0)
                except Exception:
                    n = 0
                if t == "corner kicks":
                    corners += n
                elif t == "yellow cards":
                    yellow += n
                elif t == "red cards":
                    red += n
        return {
            "corners": corners,
            "yellow_cards": yellow,
            "red_cards": red,
            "total_cards": yellow + red,
        }
    except Exception as e:
        logger.debug(f"Stats fetch failed for fixture {fixture_id}: {e}")
        return None


def _fetch_fixture_events(api_key: str, fixture_id: int) -> Optional[list]:
    """Fetch goal events from API-Sports ``/fixtures/events``.

    Iter 209d — required to grade Quantum's ``Goal Before 15'`` and
    ``Goal Before 30'`` markets.  Returns a list of normalised goal events
    sorted by minute, e.g. ``[{"minute": 23, "type": "Goal"}, ...]`` or
    None if the call fails.  Only called when at least one
    ``Goal Before`` market is on the fixture.
    """
    if not api_key:
        return None
    try:
        r = requests.get(
            f"{API_BASE_URL}/fixtures/events",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return None
        data = r.json()
        resp = data.get("response") or []
        goals = []
        for ev in resp:
            t = (ev.get("type") or "").lower()
            if t != "goal":
                continue
            time_block = ev.get("time") or {}
            try:
                minute = int(time_block.get("elapsed") or 0)
                # `extra` time (e.g. 45+2) — fold into the half it belongs to.
                extra = time_block.get("extra")
                if extra is not None:
                    try:
                        minute = minute + int(extra)
                    except Exception:
                        pass
            except Exception:
                continue
            goals.append({"minute": minute})
        goals.sort(key=lambda g: g["minute"])
        return goals
    except Exception as e:
        logger.debug(f"Events fetch failed for fixture {fixture_id}: {e}")
        return None


def _parse_over_under_line(text: str, default: float = 0.0) -> Optional[float]:
    """Extract a numeric line (e.g. 9.5, 11.5, 5.5) from market_type or
    prediction string.  Tolerant of 'Over 9.5', '9.5 Goals', '9.5 corners'."""
    if not text:
        return None
    import re
    m = re.search(r"(\d+\.\d+|\d+)", str(text))
    if m:
        try:
            return float(m.group(1))
        except Exception:
            return None
    return default


def _evaluate_prediction(
    market: Dict,
    home_goals: int,
    away_goals: int,
    ht_home: Optional[int] = None,
    ht_away: Optional[int] = None,
    stats: Optional[Dict[str, int]] = None,
    events: Optional[list] = None,
) -> Optional[bool]:
    mt = market.get("market_type", "")
    pred = (market.get("prediction") or "").lower()

    total = home_goals + away_goals

    # Iter 209d — Goal Before 15' / 30' markets need first-goal minute.
    # We check BEFORE the halftime branch because ``Goal Before 30'`` has
    # no "HT " prefix but the engine still groups it as a timing market.
    if mt.startswith("Goal Before"):
        # Extract the minute threshold from the market_type.
        import re as _re
        m = _re.search(r"(\d+)", mt)
        if not m:
            return None
        threshold = int(m.group(1))
        if events is None:
            return None  # no events data → ungradable, return None (void)
        first_goal = events[0]["minute"] if events else None
        scored_before = first_goal is not None and first_goal <= threshold
        if "yes" in pred:
            return scored_before
        if "no" in pred:
            return not scored_before
        return None

    # ---- Halftime markets --------------------------------------------------
    # Require first-half score from the fixture; if missing, we can't grade.
    is_ht = (
        mt.startswith("HT ")
        or "halftime" in mt.lower()
        or "half time" in mt.lower()
        or "1st half" in mt.lower()
        or "first half" in mt.lower()
    )
    if is_ht:
        if ht_home is None or ht_away is None:
            return None
        ht_total = ht_home + ht_away
        # Halftime 1X2 / Result
        if "1x2" in mt.lower() or "result" in mt.lower() or mt.lower() in ("ht", "ht result"):
            if "home" in pred or pred == "1":
                return ht_home > ht_away
            if "away" in pred or pred == "2":
                return ht_away > ht_home
            if "draw" in pred or pred == "x":
                return ht_home == ht_away
        # Halftime Over/Under  (default line 0.5 goals)
        if "over" in mt.lower() or "over" in pred or "under" in pred:
            line = 0.5
            for cand in (0.5, 1.5, 2.5):
                if str(cand) in mt or str(cand) in pred:
                    line = cand
                    break
            if "over" in pred:
                return ht_total > line
            if "under" in pred:
                return ht_total < line
        # Halftime BTTS
        if "btts" in mt.lower() or "both teams" in mt.lower():
            ht_btts = ht_home > 0 and ht_away > 0
            if "yes" in pred:
                return ht_btts
            if "no" in pred:
                return not ht_btts
        # Halftime Correct Score (Iter 274)
        if "correct score" in mt.lower():
            try:
                opts = [p.strip() for p in pred.replace(":", "-").split(" or ")]
                for opt in opts:
                    if "-" not in opt:
                        continue
                    h, a = opt.split("-", 1)
                    if int(h.strip()) == ht_home and int(a.strip()) == ht_away:
                        return True
                return False
            except Exception:
                return None
        return None

    if "1X2" in mt:
        if "home win" in pred or pred == "1":
            return home_goals > away_goals
        if "away win" in pred or pred == "2":
            return away_goals > home_goals
        if "draw" in pred or pred == "x":
            return home_goals == away_goals
    elif "DNB" in mt or "Draw No Bet" in mt:
        if home_goals == away_goals:
            return None  # void
        if "home" in pred:
            return home_goals > away_goals
        if "away" in pred:
            return away_goals > home_goals
    elif "Double Chance" in mt:
        # Long form: "home win or draw" / "away win or draw" / "home or away"
        # Quantum shorthand: "(1X)" / "(12)" / "(X2)" appended.
        is_1x = ("home win or draw" in pred or "1x" in pred or "(1x)" in pred)
        is_12 = ("home or away" in pred or " 12 " in f" {pred} " or "(12)" in pred)
        is_x2 = ("away win or draw" in pred or "draw or away" in pred or "x2" in pred or "(x2)" in pred)
        if is_12:
            return home_goals != away_goals
        if is_1x:
            return home_goals >= away_goals
        if is_x2:
            return away_goals >= home_goals
    elif "BTTS" in mt or "Both Teams to Score" in mt:
        btts = home_goals > 0 and away_goals > 0
        if "yes" in pred:
            return btts
        if "no" in pred:
            return not btts
    elif "Team Goals" in mt:
        # Iter 274 — pred like "Home Over 1.5" / "Away Under 0.5"
        line = _parse_over_under_line(pred)
        if line is None:
            return None
        goals = home_goals if "home" in pred else away_goals if "away" in pred else None
        if goals is None:
            return None
        if "over" in pred:
            return goals > line
        if "under" in pred:
            return goals < line
        return None
    elif "Clean Sheet" in mt:
        # Iter 274 — pred like "Home clean sheet"
        if "home" in pred:
            return away_goals == 0
        if "away" in pred:
            return home_goals == 0
        return None
    elif "HT/FT" in mt:
        # Iter 274 — pred like "Home / Draw"; needs both HT and FT scores.
        if ht_home is None or ht_away is None:
            return None
        def _side(h, a):
            return "home" if h > a else "away" if a > h else "draw"
        try:
            ht_part, ft_part = [p.strip() for p in pred.split("/")]
        except (ValueError, AttributeError):
            return None
        return (ht_part == _side(ht_home, ht_away)
                and ft_part == _side(home_goals, away_goals))
    elif "Over/Under" in mt or "Over 2.5" in pred or "Under 2.5" in pred:
        # Iter 209d — extract the line from BOTH the market type and the
        # prediction so we correctly grade O/U 1.5, 2.5, 3.5 (Quantum
        # generates all three).  Falls back to 2.5 only if nothing is found.
        line = _parse_over_under_line(mt) or _parse_over_under_line(pred) or 2.5
        if "over" in pred:
            return total > line
        if "under" in pred:
            return total < line
    elif "Asian Handicap" in mt:
        # Iter 209d — full AH grading.  Predictions look like:
        #   "Home -0.5", "Away +1.5", "Home -0.25", "Away +0.75"
        # Logic:
        #   adjusted_diff = (picked-team-goals - opp-goals) + line
        #   adjusted > 0  -> win
        #   adjusted < 0  -> loss
        #   adjusted == 0 -> push (void → return None)
        #   quarter lines (.25/.75) split stakes — graded as half-win/half-loss
        #     which we collapse to True/False based on whether the integer
        #     portion is favorable (conservative: half-loss → False).
        is_home = "home" in pred
        is_away = "away" in pred
        if not (is_home or is_away):
            return None
        line = _parse_over_under_line(pred) or _parse_over_under_line(mt)
        if line is None:
            return None
        # Sign of the line: the parser strips the sign — recover it from text.
        if "-" in pred or "-" in mt:
            line = -abs(line)
        else:
            line = abs(line)
        diff = (home_goals - away_goals) if is_home else (away_goals - home_goals)
        # When line is reported on the home side, applies straight to home;
        # when on the away side, the sign flips relative to the diff.
        # We already chose the picked-team perspective for `diff`, so the
        # `line` value just adds.
        adjusted = diff + line
        # Quarter line handling: tighten the rule slightly.
        if abs(line * 4 - round(line * 4)) < 1e-9 and abs(line * 2 - round(line * 2)) > 1e-9:
            # .25 / .75 lines — push at the midpoint is impossible; grade
            # the full result against the nearest integer line on the
            # picked-team's favorable side.
            if adjusted > 0.5:
                return True
            if adjusted < -0.5:
                return False
            # half-win/half-loss boundary → conservative: False
            return None
        if adjusted > 0:
            return True
        if adjusted < 0:
            return False
        return None  # push / void
    elif "Correct Score" in mt:
        # Iter 209d — predictions can be a single "1-1" or an OR-list like
        # "5-0 or 4-0 or 5-1".  Grade True if ANY listed score matches.
        try:
            opts = [p.strip() for p in pred.replace(":", "-").split(" or ")]
            for opt in opts:
                if "-" not in opt:
                    continue
                h, a = opt.split("-", 1)
                if int(h.strip()) == home_goals and int(a.strip()) == away_goals:
                    return True
            return False
        except Exception:
            return None
    elif "Corners" in mt or "Cards" in mt:
        if not stats:
            return None
        actual = stats.get("corners") if "Corners" in mt else stats.get("total_cards")
        if actual is None:
            return None
        # Line lives in either market_type ("Corners Over 11.5") or prediction
        # ("Over 11.5 Corners" / "Over 5.5").
        line = _parse_over_under_line(pred) or _parse_over_under_line(mt)
        if line is None:
            return None
        if "over" in pred:
            return actual > line
        if "under" in pred:
            return actual < line
        return None

    return None


async def update_results_for_finished_matches(
    db,
    api_key: str,
    lookback_hours: int = 48,
    target_fixture_ids: Optional[list] = None,
    full_backlog: bool = False,
) -> Dict:
    """
    Walk through fixtures that kicked off within `lookback_hours` that we have
    predictions for, and whose result hasn't been graded yet. For each:
    fetch the final score, mark per-market outcomes, and write a
    `prediction_results` doc.

    Earlier versions of this query keyed on `predictions.generated_at`, which
    missed any prediction generated more than `lookback_hours` before kickoff
    (common for picks built a day or two in advance). This version keys on
    the match kickoff timestamp, so every predicted match in the window is
    considered.

    Iter 145bc — `target_fixture_ids` lets the auto-settle supervisor pass
    a *pre-filtered* list (only the actual settlement gap).  When provided
    we skip the broad candidate scan + the 500-row cap entirely — no
    wasted slots on already-settled fixtures.

    Iter 209e — `full_backlog=True` switches the candidate scan from a
    sliding ``[lookback_hours, 90 min ago]`` window to an *idempotent
    backlog scan* over `db.matches` where `status ∈ {FT,AET,PEN,AWD}`
    and no `prediction_results` row exists yet.  This is the only mode
    that survives missed cron ticks — any fixture older than the window
    used to fall out forever.  Set on every cron run.
    """
    now = datetime.now(timezone.utc)
    cutoff_old = now - timedelta(hours=lookback_hours)
    cutoff_recent = now - timedelta(minutes=90)

    # Iter 86b — `hist-<fid>` ids come from the historical-seasons backfill
    # (see historical_seasons_backfill.py).  They're already graded in
    # that pipeline and MUST NOT be re-settled via the live API — the
    # old `int(fid)` call blew up with `invalid literal for int() with
    # base 10: 'hist-1208021'` and crashed the whole run.  Coerce
    # safely instead and skip anything that isn't a plain numeric id.
    def _coerce_fid(x) -> Optional[int]:
        if x is None:
            return None
        try:
            return int(x)
        except (TypeError, ValueError):
            return None

    fixture_ids: list = []

    if target_fixture_ids:
        # Targeted mode: trust the caller's filtering.
        for fid in target_fixture_ids:
            coerced = _coerce_fid(fid)
            if coerced is not None:
                fixture_ids.append(coerced)
    elif full_backlog:
        # Iter 209e — idempotent backlog scan.  Find every fixture in
        # `db.matches` with a terminal status that we have a prediction
        # for and no `prediction_results` row yet, regardless of age.
        # Limit to 500/batch so we don't blow the API quota — subsequent
        # cron ticks naturally chip away at the rest.
        #
        # Iter 209f — ALSO include fixtures where prediction_results
        # *exists* but has fewer markets than the archive snapshot.
        # Those rows show as "pending" forever in the archive UI even
        # though the match is finished.
        seen: set = set()
        settled_count: dict = {}
        settled_set: set = set()
        async for r in db.prediction_results.find(
            {}, {"_id": 0, "fixture_id": 1, "results": 1}
        ):
            rid = _coerce_fid(r.get("fixture_id"))
            if rid is not None:
                settled_set.add(rid)
                settled_count[rid] = len(r.get("results") or [])
        pred_set: set = set()
        pred_market_count: dict = {}
        async for p in db.predictions.find(
            {}, {"_id": 0, "fixture_id": 1, "markets": 1}
        ):
            pid = _coerce_fid(p.get("fixture_id"))
            if pid is not None:
                pred_set.add(pid)
                pred_market_count[pid] = len(p.get("markets") or [])
        # Iter 209f — also walk daily_archive for fixtures whose archived
        # market count exceeds the settled row count.
        archive_market_count: dict = {}
        async for arch in db.daily_archive.find(
            {}, {"_id": 0, "predictions.fixture_id": 1, "predictions.markets": 1}
        ):
            for p in arch.get("predictions") or []:
                fid_a = _coerce_fid(p.get("fixture_id"))
                if fid_a is None:
                    continue
                cnt = len(p.get("markets") or [])
                if cnt > archive_market_count.get(fid_a, 0):
                    archive_market_count[fid_a] = cnt
        # Two cohorts:
        #   (a) classic backlog — predicted/archived but no results doc
        #   (b) under-graded — results doc has FEWER rows than the
        #       archive snapshot contains, meaning the UI shows pending
        all_known_fids = pred_set | set(archive_market_count.keys())
        cohort_a = all_known_fids - settled_set
        cohort_b = set()
        for fid_a, arc_cnt in archive_market_count.items():
            if fid_a in settled_set and settled_count.get(fid_a, 0) < arc_cnt:
                cohort_b.add(fid_a)
        candidate_pool = list(cohort_a | cohort_b)
        # Mongo $in tops out around 16MB; chunk.
        for i in range(0, len(candidate_pool), 5000):
            chunk = candidate_pool[i:i + 5000]
            async for m in db.matches.find(
                {"fixture_id": {"$in": chunk},
                 "status": {"$in": ["FT", "AET", "PEN", "AWD"]}},
                {"_id": 0, "fixture_id": 1},
            ):
                fid = _coerce_fid(m.get("fixture_id"))
                if fid is not None and fid not in seen:
                    fixture_ids.append(fid)
                    seen.add(fid)
        fixture_ids = fixture_ids[:500]
    else:
        # Broad-scan mode (legacy default).
        seen: set = set()
        async for m in db.matches.find(
            {}, {"_id": 0, "fixture_id": 1, "date": 1, "status": 1}
        ).limit(4000):
            fid = _coerce_fid(m.get("fixture_id"))
            if fid is None or fid in seen:
                continue
            d = m.get("date")
            if not d:
                continue
            try:
                ko = datetime.fromisoformat(str(d).replace("Z", "+00:00"))
            except Exception:
                continue
            if cutoff_old <= ko <= cutoff_recent:
                fixture_ids.append(fid)
                seen.add(fid)
        # Also union any fixtures in the daily_archive so recently-compiled picks
        # whose raw `matches` row may have drifted are still graded.
        async for arc in db.daily_archive.find({}, {"_id": 0, "predictions.fixture_id": 1}):
            for p in arc.get("predictions", []) or []:
                fid = _coerce_fid(p.get("fixture_id"))
                if fid is not None and fid not in seen:
                    fixture_ids.append(fid)
                    seen.add(fid)
        # Iter 145bc — apply the cap AFTER stripping already-settled
        # fixtures so we don't burn 200+ slots on no-ops every tick.
        if fixture_ids:
            settled_set: set = set()
            async for r in db.prediction_results.find(
                {"fixture_id": {"$in": fixture_ids}}, {"_id": 0, "fixture_id": 1}
            ):
                rid = _coerce_fid(r.get("fixture_id"))
                if rid is not None:
                    settled_set.add(rid)
            fixture_ids = [fid for fid in fixture_ids if _coerce_fid(fid) not in settled_set]
        # Safety cap (only after de-duping settled).
        fixture_ids = fixture_ids[:500]

    processed = 0
    settled = 0
    correct = 0
    total_markets = 0
    api_errors = 0
    not_finished = 0
    no_prediction = 0

    for fid in fixture_ids:
        # Skip if already recorded — UNLESS the existing doc has fewer
        # market rows than the predictions/archive union (Iter 209f
        # under-graded cohort).  In that case we re-process to add the
        # missing markets so the Prediction Archive UI stops showing
        # them stuck as "pending".
        existing = await db.prediction_results.find_one({"fixture_id": fid})
        if existing:
            existing_n = len(existing.get("results") or [])
            # Quick discovery: how many distinct (mt, pred) keys could we
            # have stored?  Pull predictions + archive, dedupe.
            keys: set = set()
            _p = await db.predictions.find_one({"fixture_id": fid}, {"_id": 0, "markets": 1})
            for mk in ((_p or {}).get("markets") or []):
                k = (mk.get("market_type"), mk.get("prediction"))
                if all(k):
                    keys.add(k)
            _a = await db.daily_archive.find_one(
                {"predictions.fixture_id": fid},
                {"_id": 0, "predictions.$": 1},
            )
            if _a and _a.get("predictions"):
                for mk in (_a["predictions"][0] or {}).get("markets") or []:
                    k = (mk.get("market_type"), mk.get("prediction"))
                    if all(k):
                        keys.add(k)
            if existing_n >= len(keys) or not keys:
                continue
            # else: fall through to re-process

        # Iter 209e — PREFER local db.matches when we already have the
        # final score cached.  This eliminates the API call for the
        # 4,000+ historical fixtures already populated by the daily
        # fixtures sync, slashing settle time + API quota usage.
        m_local = await db.matches.find_one({"fixture_id": fid}, {"_id": 0}) or {}
        m_status = (m_local.get("status") or "").upper()
        m_gh = m_local.get("goals_home")
        m_ga = m_local.get("goals_away")
        fx = None
        if m_status in ("FT", "AET", "PEN", "AWD") and m_gh is not None and m_ga is not None:
            lg_local = m_local.get("league") or {}
            home_local = m_local.get("home_team") or {}
            away_local = m_local.get("away_team") or {}
            fx = {
                "fixture": {
                    "status": {"short": m_status if m_status != "AWD" else "FT"},
                    "date": m_local.get("date"),
                },
                "goals": {"home": m_gh, "away": m_ga},
                "score": {
                    "halftime": {
                        "home": m_local.get("ht_home"),
                        "away": m_local.get("ht_away"),
                    }
                },
                "league": {
                    "name": lg_local.get("name") or "Unknown",
                    "id": lg_local.get("id"),
                    "country": lg_local.get("country") or "",
                },
                "teams": {
                    "home": {"id": home_local.get("id"), "name": home_local.get("name")},
                    "away": {"id": away_local.get("id"), "name": away_local.get("name")},
                },
                "source": "db_matches_cache",
            }

        if fx is None:
            fx = _fetch_fixture_result(api_key, fid)
        # BetsAPI fallback: if API-Sports can't give us the result, try B365.
        if not fx:
            try:
                from betsapi_provider import find_ended_match
                pred_doc = await db.predictions.find_one({"fixture_id": fid}, {"_id": 0})
                if pred_doc:
                    m = await db.matches.find_one({"fixture_id": fid}, {"_id": 0}) or {}
                    home = m.get("home_team", {}).get("name") or pred_doc.get("home_team")
                    away = m.get("away_team", {}).get("name") or pred_doc.get("away_team")
                    when = datetime.now(timezone.utc)
                    alt = find_ended_match(home, away, when) if home and away else None
                    if alt and alt.get("score"):
                        fx = {
                            "fixture": {"status": {"short": "FT"}, "date": when.isoformat()},
                            "goals": alt["score"],
                            "league": {"name": alt.get("league") or m.get("league", {}).get("name") or "Unknown",
                                       "id": m.get("league", {}).get("id"),
                                       "country": m.get("league", {}).get("country", "")},
                            "source": "betsapi",
                        }
                        logger.info(f"BetsAPI fallback settled fid={fid} ({home} vs {away}: {alt['score']})")
            except Exception as e:
                logger.debug(f"BetsAPI fallback failed for fid={fid}: {e}")
        if not fx:
            api_errors += 1
            continue

        status = fx.get("fixture", {}).get("status", {}).get("short", "")
        if status not in ("FT", "AET", "PEN"):
            not_finished += 1
            continue

        home_goals = (fx.get("goals") or {}).get("home")
        away_goals = (fx.get("goals") or {}).get("away")
        if home_goals is None or away_goals is None:
            not_finished += 1
            continue
        # Extract halftime score (available on both API-Sports and BetsAPI payloads)
        score_block = fx.get("score") or {}
        ht_block = score_block.get("halftime") or fx.get("ht_score") or {}
        ht_home = ht_block.get("home") if isinstance(ht_block, dict) else None
        ht_away = ht_block.get("away") if isinstance(ht_block, dict) else None

        # Capture league + team context so we can build per-league and per-team calibration tables.
        lg = fx.get("league") or {}
        league_name = lg.get("name") or "Unknown"
        league_id = lg.get("id")
        country = lg.get("country") or ""
        home_id = ((fx.get("teams") or {}).get("home") or {}).get("id")
        away_id = ((fx.get("teams") or {}).get("away") or {}).get("id")
        home_name = ((fx.get("teams") or {}).get("home") or {}).get("name")
        away_name = ((fx.get("teams") or {}).get("away") or {}).get("name")

        # Find our stored prediction (prefer `predictions`, fall back to
        # `daily_archive` so picks older than the predictions-collection's
        # retention window can still be graded).
        #
        # Iter 209f — also UNION any archived markets the predictions doc
        # is missing.  Schedule-page recompiles and slimmer prediction
        # rewrites used to overwrite `db.predictions` with a subset of the
        # markets the homepage compile had archived, leaving the
        # extra markets stuck as "pending" in the Prediction Archive UI
        # forever.  We now always merge in any extra markets the archive
        # snapshot contains.
        pred = await db.predictions.find_one({"fixture_id": fid}, {"_id": 0})
        arc = await db.daily_archive.find_one(
            {"predictions.fixture_id": fid},
            {"_id": 0, "predictions.$": 1},
        )
        arc_markets = []
        if arc and arc.get("predictions"):
            arc_markets = (arc["predictions"][0] or {}).get("markets") or []

        if not pred:
            if arc_markets:
                pred = {
                    "fixture_id": fid,
                    "match_id": (arc["predictions"][0] or {}).get("match_id"),
                    "markets": list(arc_markets),
                }
        elif arc_markets:
            existing_keys = {
                (m.get("market_type"), m.get("prediction"))
                for m in (pred.get("markets") or [])
            }
            for am in arc_markets:
                key = (am.get("market_type"), am.get("prediction"))
                if key in existing_keys or not key[0] or not key[1]:
                    continue
                pred.setdefault("markets", []).append(am)
                existing_keys.add(key)
        if not pred:
            no_prediction += 1
            continue

        # Merge HT markets from db.halftime_predictions (stored separately).
        # This lets accuracy_tracker grade HT picks AND feeds them back into
        # the self-learning calibration loop.
        try:
            ht_doc = await db.halftime_predictions.find_one(
                {"$or": [{"fixture_id": fid}, {"match_id": pred.get("match_id")}]},
                {"_id": 0},
            )
            if ht_doc:
                existing_market_keys = {
                    (m.get("market_type"), (m.get("prediction") or "").lower())
                    for m in (pred.get("markets") or [])
                }
                for key in ("ht_result", "ht_over_under", "ht_btts"):
                    mk = ht_doc.get(key)
                    if isinstance(mk, dict) and mk.get("market_type"):
                        k = (mk.get("market_type"), (mk.get("prediction") or "").lower())
                        if k not in existing_market_keys:
                            pred.setdefault("markets", []).append(mk)
                            existing_market_keys.add(k)
        except Exception as e:
            logger.debug(f"HT merge skipped for fid={fid}: {e}")

        # Fetch corner/card stats only if at least one market needs them.
        markets_list = pred.get("markets", []) or []
        needs_stats = any(
            ("Corners" in (m.get("market_type") or "")) or ("Cards" in (m.get("market_type") or ""))
            for m in markets_list
        )
        stats = _fetch_fixture_stats(api_key, fid) if needs_stats else None

        # Iter 209d — fetch goal events only if at least one Goal Before
        # market is present (avoids a wasted API call on most fixtures).
        needs_events = any(
            (m.get("market_type") or "").startswith("Goal Before")
            for m in markets_list
        )
        events = _fetch_fixture_events(api_key, fid) if needs_events else None

        market_results = []
        # Iter 134d — regex to parse nudge tag from rationale as a fallback
        # when the explicit confidence_nudge_pp field isn't present (older
        # cached predictions written before the field was added).
        import re as _re_nudge
        _NUDGE_PAT = _re_nudge.compile(r"\[([↑↓])(\d+\.?\d*)pp ctx-nudge")

        for market in markets_list:
            outcome = _evaluate_prediction(market, home_goals, away_goals, ht_home, ht_away, stats=stats, events=events)

            # Resolve nudge metadata (explicit fields preferred, regex fallback).
            nudge_pp = market.get("confidence_nudge_pp")
            conf_base = market.get("confidence_base")
            if nudge_pp is None:
                m = _NUDGE_PAT.search(market.get("rationale") or "")
                if m:
                    sign = 1 if m.group(1) == "↑" else -1
                    try:
                        nudge_pp = sign * float(m.group(2))
                    except Exception:
                        nudge_pp = None
            if nudge_pp is not None and conf_base is None:
                try:
                    conf_base = round(float(market.get("confidence") or 0) - float(nudge_pp), 1)
                except Exception:
                    conf_base = None

            market_results.append({
                "market_type": market.get("market_type"),
                "prediction": market.get("prediction"),
                "confidence": market.get("confidence"),
                "risk_level": market.get("risk_level"),
                "outcome": outcome,
                "league_name": league_name,
                "league_id": league_id,
                "country": country,
                "home_team_id": home_id,
                "away_team_id": away_id,
                "home_team_name": home_name,
                "away_team_name": away_name,
                # Iter 134d — nudge A/B tracking
                "confidence_base": conf_base,
                "confidence_nudge_pp": nudge_pp,
            })
            if outcome is True:
                correct += 1
            if outcome is not None:
                total_markets += 1

        await db.prediction_results.update_one(
            {"fixture_id": fid},
            {
                "$set": {
                    "fixture_id": fid,
                    "match_id": pred.get("match_id"),
                    "league_name": league_name,
                    "league_id": league_id,
                    "country": country,
                    "home_team_id": home_id,
                    "away_team_id": away_id,
                    "actual_score": {"home": home_goals, "away": away_goals},
                    "actual_ht_score": (
                        {"home": ht_home, "away": ht_away}
                        if ht_home is not None and ht_away is not None else None
                    ),
                    "results": market_results,
                    "settled_at": datetime.now(timezone.utc).isoformat(),
                }
            },
            upsert=True,
        )
        processed += 1
        settled += sum(1 for r in market_results if r["outcome"] is not None)

        # ─────────────────────────────────────────────────────────
        # Iter 249 · Phase A — Apply ELO update + adaptive weight
        # observation for this settled fixture.  Fire-and-forget: any
        # failure here must NOT poison the accuracy-tracking write.
        # ─────────────────────────────────────────────────────────
        try:
            from dynamic_ratings import TeamRatingStore
            from league_weights import LeagueWeights
            _rs = TeamRatingStore(db)
            _lw = LeagueWeights(db)
            if home_id is not None and away_id is not None:
                await _rs.apply_result(
                    home_team_id=int(home_id),
                    home_team_name=home_name or "?",
                    away_team_id=int(away_id),
                    away_team_name=away_name or "?",
                    home_goals=int(home_goals),
                    away_goals=int(away_goals),
                    league_id=int(league_id) if league_id else None,
                    fixture_id=int(fid),
                )
                # 2026-11 — also upsert the Quantum-engine Elo table
                # so `quantum_elo_ratings` stays current without
                # waiting for a nightly reseed.  Separate from
                # TeamRatingStore (different scale + K-factor).
                try:
                    from quantum_elo_persistence import update_ratings_after_match
                    await update_ratings_after_match(
                        db,
                        home_team_id=int(home_id),
                        away_team_id=int(away_id),
                        home_goals=int(home_goals),
                        away_goals=int(away_goals),
                        league_id=int(league_id) if league_id else None,
                        home_team_name=home_name or "",
                        away_team_name=away_name or "",
                        match_date_iso=fx.get("fixture", {}).get("date"),
                    )
                except Exception as _elo_err:
                    logger.debug(f"quantum_elo update skipped fid={fid}: {_elo_err}")
            # Observe outcome per market — feed the adaptive weights
            if league_id is not None:
                _outcome_1x2 = 1 if home_goals > away_goals else 0  # binary: home wins?
                _outcome_btts = 1 if (home_goals >= 1 and away_goals >= 1) else 0
                _outcome_ou25 = 1 if (home_goals + away_goals) > 2.5 else 0
                # Best-effort — grab cached ensemble sub-probs if written earlier
                stored = (pred or {}).get("ensemble_sub_probs") or {}
                for mkey, outc, subs in [
                    ("1X2", _outcome_1x2, stored.get("1X2")),
                    ("BTTS", _outcome_btts, stored.get("BTTS")),
                    ("OU_2_5", _outcome_ou25, stored.get("OU_2_5")),
                ]:
                    if subs and isinstance(subs, dict):
                        active = {k: v for k, v in subs.items() if isinstance(v, (int, float))}
                        if active:
                            ens_prob = sum(active.values()) / len(active)  # crude — server improves
                            await _lw.observe(
                                league_id=int(league_id),
                                market=mkey,
                                submodel_probs=active,
                                ensemble_prob=ens_prob,
                                outcome=outc,
                            )
        except Exception as _elo_err:
            logger.warning(f"[iter249] ELO/weights update skipped for {fid}: {_elo_err}")

    # Refresh summary
    summary = await rebuild_accuracy_summary(db)

    # Iter 145av — Mirror Halftime-Betslip + Daily-Double picks for the
    # last 2 days so calibration + accuracy-by-league learn from EVERY
    # prediction surface on the platform, not just db.predictions.
    mirror_summary: Dict = {}
    try:
        from accuracy_mirror import mirror_all_for_date
        for offset in (0, 1):
            d = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            mirror_summary[d] = await mirror_all_for_date(db, d)
    except Exception as e:
        logger.warning(f"HT/Double mirror to prediction_results failed: {e}")

    # Auto-learning: refresh per-market calibration table for future predictions
    try:
        from calibration import rebuild_calibration_table
        cal = await rebuild_calibration_table(db)
        logger.info(f"Calibration rebuilt: {cal}")
    except Exception as e:
        logger.warning(f"Calibration rebuild failed: {e}")

    # Persist a settle-history record so the UI can show "Yesterday: X markets settled".
    history_doc = {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "lookback_hours": lookback_hours,
        "fixture_ids_in_window": len(fixture_ids),
        "fixtures_processed": processed,
        "markets_settled_this_run": settled,
        "api_errors": api_errors,
        "not_finished_yet": not_finished,
        "no_prediction_record": no_prediction,
        "ht_double_mirror": mirror_summary,
    }
    try:
        await db.settle_history.insert_one({**history_doc})
    except Exception as e:
        logger.warning(f"settle_history insert failed: {e}")

    return {
        **history_doc,
        "summary": summary,
    }


async def backfill_corners_cards(db, api_key: str, max_fixtures: int = 200) -> Dict:
    """
    Re-grade Corners + Cards markets on existing `prediction_results` rows
    where `outcome=None`.  These were skipped before stats fetching was
    wired in; this back-fills them in batches.
    """
    if not api_key:
        return {"skipped": "no_api_key"}
    candidates: List[int] = []
    cur = db.prediction_results.find(
        {"results": {"$elemMatch": {
            "market_type": {"$in": ["Corners", "Cards"]},
            "outcome": None,
        }}},
        {"_id": 0, "fixture_id": 1},
    ).sort("settled_at", -1).limit(max_fixtures)
    async for r in cur:
        fid = r.get("fixture_id")
        if fid is not None:
            candidates.append(int(fid))
    graded = 0
    fetch_errors = 0
    for fid in candidates:
        stats = _fetch_fixture_stats(api_key, fid)
        if not stats:
            fetch_errors += 1
            continue
        # Re-evaluate each Corners/Cards market on this fixture.
        doc = await db.prediction_results.find_one({"fixture_id": fid}, {"_id": 0})
        if not doc:
            continue
        results = doc.get("results") or []
        changed = False
        for o in results:
            mt = o.get("market_type") or ""
            if mt not in ("Corners", "Cards") or o.get("outcome") is not None:
                continue
            outcome = _evaluate_prediction(
                {"market_type": mt, "prediction": o.get("prediction") or ""},
                home_goals=0, away_goals=0,  # unused for corners/cards
                stats=stats,
            )
            if outcome is not None:
                o["outcome"] = outcome
                changed = True
                graded += 1
        if changed:
            await db.prediction_results.update_one(
                {"fixture_id": fid},
                {"$set": {"results": results, "stats": stats, "stats_fetched_at": datetime.now(timezone.utc).isoformat()}},
            )
    # Refresh accuracy + calibration so the new outcomes flow through.
    summary = await rebuild_accuracy_summary(db)
    try:
        from calibration import rebuild_calibration_table
        await rebuild_calibration_table(db)
    except Exception as e:
        logger.warning(f"Calibration rebuild after corners backfill failed: {e}")
    return {
        "fixtures_considered": len(candidates),
        "markets_graded": graded,
        "fetch_errors": fetch_errors,
        "summary": summary,
    }


def _aggregate_accuracy_sync(
    docs: List[Dict],
    disabled: set,
) -> Dict[str, Any]:
    """CPU-heavy accuracy aggregation extracted off the main loop.

    2026-11 reliability — same offload pattern as
    ``_aggregate_calibration_sync``: this used to run inline inside an
    ``async for`` on the main event loop, blocking ``/health`` and
    every other request for the duration of the summary rebuild.
    """
    by_market: Dict[str, Dict[str, int]] = {}
    by_risk: Dict[str, Dict[str, int]] = {}
    total = 0
    correct = 0
    for doc in docs:
        for r in doc.get("results", []) or []:
            outcome = r.get("outcome")
            if outcome is None:
                continue
            raw_mt = r.get("market_type") or "Unknown"
            if raw_mt in disabled or is_hidden(raw_mt, r.get("prediction")):
                continue
            mt = _display_market_key(raw_mt, r.get("prediction"))
            risk = r.get("risk_level") or "Medium"
            by_market.setdefault(mt, {"total": 0, "correct": 0})
            by_risk.setdefault(risk, {"total": 0, "correct": 0})
            by_market[mt]["total"] += 1
            by_risk[risk]["total"] += 1
            if outcome:
                by_market[mt]["correct"] += 1
                by_risk[risk]["correct"] += 1
                correct += 1
            total += 1
    for mt, stats in by_market.items():
        stats["accuracy"] = round((stats["correct"] / stats["total"]) * 100, 1) if stats["total"] else 0
    for risk, stats in by_risk.items():
        stats["accuracy"] = round((stats["correct"] / stats["total"]) * 100, 1) if stats["total"] else 0
    return {
        "total": total,
        "correct": correct,
        "by_market": by_market,
        "by_risk": by_risk,
    }


FETCH_YIELD_EVERY = 500


async def rebuild_accuracy_summary(db) -> Dict:
    """Aggregate db.prediction_results into a flat summary doc.

    2026-11 reliability — the CPU-heavy Python aggregation runs in
    ``asyncio.to_thread`` so the main event loop stays responsive to
    ``/health`` and other requests.  Also emits BEGIN/END timestamp
    lines so operators can tell when a freeze lines up with this job.
    """
    import asyncio
    import time as _time
    from market_settings import get_disabled_markets

    t0 = _time.time()
    logger.info(
        f"[acc-rebuild] BEGIN at {datetime.now(timezone.utc).isoformat()} "
        f"— offloading aggregation to worker thread"
    )

    disabled = await get_disabled_markets(db, "classic")
    await refresh_hidden(db)

    # Phase 1 — fetch docs. Motor yields on each network round-trip,
    # but a tight ``async for`` with no await between appends can still
    # starve ``/health`` and the companion socket across ~80k+ docs, so
    # yield explicitly every FETCH_YIELD_EVERY docs too.
    docs: List[Dict] = []
    async for doc in db.prediction_results.find(
        {"origin": {"$ne": "historical_backfill"}},
        {"_id": 0, "results": 1},
    ):
        docs.append(doc)
        if len(docs) % FETCH_YIELD_EVERY == 0:
            await asyncio.sleep(0)
    fetch_ms = int((_time.time() - t0) * 1000)
    logger.info(
        f"[acc-rebuild] fetched {len(docs)} docs in {fetch_ms} ms — "
        f"starting sync aggregation via asyncio.to_thread"
    )

    # Phase 2 — sync aggregation in a worker thread.
    agg_t0 = _time.time()
    out = await asyncio.to_thread(_aggregate_accuracy_sync, docs, set(disabled))
    agg_ms = int((_time.time() - agg_t0) * 1000)
    total = out["total"]
    correct = out["correct"]
    by_market = out["by_market"]
    by_risk = out["by_risk"]
    logger.info(
        f"[acc-rebuild] aggregation finished in {agg_ms} ms — "
        f"writing {len(by_market)} market rows"
    )

    summary = {
        "total_predictions": total,
        "correct_predictions": correct,
        "accuracy_rate": round((correct / total) * 100, 1) if total else 0,
        "by_market": by_market,
        "by_risk_level": by_risk,
        "disabled_markets": sorted(disabled),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.accuracy_summary.update_one(
        {"_kind": "global"},
        {"$set": {"_kind": "global", **summary}},
        upsert=True,
    )

    total_ms = int((_time.time() - t0) * 1000)
    logger.info(
        f"[acc-rebuild] END at {datetime.now(timezone.utc).isoformat()} "
        f"— total {total_ms} ms (fetch {fetch_ms} ms, "
        f"aggregate-off-loop {agg_ms} ms)"
    )
    return summary


async def get_accuracy_summary(db) -> Dict:
    """Iter 209d — always inject the LIVE disabled_markets list so the
    UI sees the current admin state even between calibration rebuilds.
    """
    from market_settings import get_disabled_markets
    disabled = sorted(await get_disabled_markets(db, "classic"))
    doc = await db.accuracy_summary.find_one({"_kind": "global"}, {"_id": 0, "_kind": 0})
    if doc:
        doc["disabled_markets"] = disabled
        return doc
    return {
        "total_predictions": 0,
        "correct_predictions": 0,
        "accuracy_rate": 0,
        "by_market": {},
        "by_risk_level": {},
        "disabled_markets": disabled,
        "updated_at": None,
    }


async def get_track_record(db, days: int = 30) -> Dict:
    """
    Rolling N-day public track record. Walks db.prediction_results,
    groups by market_type, computes win/loss/void + ROI assuming 1u flat stake at fair odds.

    Iter 209d — Markets disabled in `market_settings` (Classic engine)
    are excluded from the public track record.

    Iter 74 — Also excludes `origin: "historical_backfill"` docs.  The
    historical seasons backfill writes both sides of every market per
    fixture (Home/Draw/Away for 1X2, Yes/No for BTTS, Over/Under for
    O/U, etc.) so the profile aggregator can learn league base rates.
    Counting those in the public track record would collapse every
    market to its natural base rate (1X2 → 33%, BTTS → 50%, DC → 67%)
    and mask the algorithm's actual hit rate.
    """
    from market_settings import get_disabled_markets
    disabled = await get_disabled_markets(db, "classic")
    await refresh_hidden(db)

    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()

    cursor = db.prediction_results.find(
        {
            "settled_at": {"$gte": cutoff},
            "origin": {"$ne": "historical_backfill"},
        },
        {"_id": 0, "results": 1, "settled_at": 1},
    )

    total = 0
    won = 0
    lost = 0
    void = 0
    by_market: Dict[str, Dict] = {}
    timeline: Dict[str, Dict[str, int]] = {}  # date -> {settled, won}

    async for doc in cursor:
        date_key = (doc.get("settled_at") or "")[:10]
        timeline.setdefault(date_key, {"settled": 0, "won": 0})

        for r in doc.get("results", []) or []:
            outcome = r.get("outcome")
            if outcome is None:
                void += 1
                continue
            raw_mt = r.get("market_type") or "Unknown"
            if raw_mt in disabled or is_hidden(raw_mt, r.get("prediction")):
                continue
            # Iter 76 — split BTTS + HT BTTS by direction so the
            # dashboard shows Yes and No as independent rows.
            mt = _display_market_key(raw_mt, r.get("prediction"))
            by_market.setdefault(mt, {"settled": 0, "won": 0})
            by_market[mt]["settled"] += 1
            timeline[date_key]["settled"] += 1
            total += 1
            if outcome:
                won += 1
                by_market[mt]["won"] += 1
                timeline[date_key]["won"] += 1
            else:
                lost += 1

    for mt, s in by_market.items():
        s["win_rate"] = round((s["won"] / s["settled"]) * 100, 1) if s["settled"] else 0

    timeline_list = [
        {"date": date, **stats, "win_rate": round((stats["won"] / stats["settled"]) * 100, 1) if stats["settled"] else 0}
        for date, stats in sorted(timeline.items())
    ]

    return {
        "window_days": days,
        "total_settled": total,
        "won": won,
        "lost": lost,
        "void": void,
        "win_rate": round((won / total) * 100, 1) if total else 0,
        "by_market": by_market,
        "timeline": timeline_list,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
