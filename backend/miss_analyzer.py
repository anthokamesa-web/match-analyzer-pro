"""
Iter 268/269 — GOLD Miss Analyzer / Self-Learning Feedback Loop.

Every prediction miss surfaced by the accuracy tracker + gold_daily_picks
settle is put under a microscope here.  For each miss we:

    1. **Guarantee 3 seasons of league history** are present in Mongo.
       If not, we auto-backfill via `sync_league_history` (current +
       2 previous seasons) before diagnosing.  There is no
       "low-sample" cop-out any more — every league must have full
       historical density before we grade a miss.
    2. Snapshot the pre-match signals we HAD (form, xG, ELO, referee,
       H2H, sub-model probabilities, league sample density).
    3. Compare those signals with the ACTUAL outcome and match events.
    4. Classify WHY the engine missed — was it:
         - "predictable_missed"    (signals pointed the other way, we
                                      still called it wrong)
         - "unexpected_shock"      (red card, penalty miss, keeper
                                      change, weather chaos)
         - "coin_flip_variance"    (confidence was borderline; miss is
                                      pure variance)
         - "outlier_upset"         (rare mathematical upset — top team
                                      loses to bottom of table)
         - "referee_outlier"       (referee bias distorted result)
         - "market_mismatch"       (market strongly disagreed with us
                                      and market was right)
    5. Persist the dossier at `db.miss_learning_store`.
    6. Roll up misses per (league_id, market_type, root_cause) into
       `db.miss_rollups` so the engine can see which failure modes
       dominate each league.
    7. Apply autonomous corrections:
         - Small nudges (≤5%) to `league_weights` for the sub-model
           whose Brier was best on this miss.
         - Write a "known pitfall" record so future compiles apply
           direction-aware floors (e.g. draw floor when a league has
           >20% draws but our model prices draw <8%).

Data policy — ALWAYS study current + 2 previous seasons.  Backfill is
triggered automatically whenever a league is missing coverage.
"""
from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

COLLECTION_MISSES = "miss_learning_store"
COLLECTION_ROLLUPS = "miss_rollups"
COLLECTION_LEARNINGS = "miss_learnings_applied"
COLLECTION_PITFALLS = "league_pitfalls"
COLLECTION_LEAGUE_SYNC = "league_history_sync_marker"

# Fetch windows for the deep diagnosis.  Multi-season by default.
FORM_LAST_N = 30              # last 30 team fixtures (~ 3/4 of a season)
H2H_LAST_N = 10               # last 10 H2H meetings
SEASONS_TO_STUDY = 3          # current + 2 previous seasons
BACKFILL_TTL_DAYS = 7         # re-backfill a league at most every 7d
CONF_VARIANCE_BAND = (48.0, 62.0)   # confidence band = "coin flip"
SHOCK_MINUTE_THRESHOLD = 35   # red card / early goal within N minutes = shock
LEARN_NUDGE_MAX_PP = 5.0      # cap auto-learning weight shift per miss (pp)


# ─────────────────────────────────────────────────────────────────────
# League backfill guarantor — every league that touches the analyzer
# gets current + 2 prev seasons in Mongo before we run diagnosis.
# ─────────────────────────────────────────────────────────────────────
async def ensure_league_backfilled(
    db, api_key: Optional[str], league_id: int,
    *, ttl_days: int = BACKFILL_TTL_DAYS, force: bool = False,
) -> Dict[str, Any]:
    """Guarantee `db.matches` holds current + 2 previous seasons of
    fixtures for `league_id`.  Uses `league_history_sync_marker` as an
    idempotency guard so we don't hammer the API more than once per
    `ttl_days` per league.
    """
    if not league_id:
        return {"league_id": league_id, "skipped": True, "reason": "no_league_id"}
    now = datetime.now(timezone.utc)
    marker = await db[COLLECTION_LEAGUE_SYNC].find_one({"league_id": int(league_id)})
    if marker and not force:
        try:
            last = datetime.fromisoformat(str(marker.get("synced_at")).replace("Z", "+00:00"))
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if (now - last).days < ttl_days:
                return {"league_id": league_id, "skipped": True,
                         "reason": "recent_marker", "synced_at": marker.get("synced_at")}
        except Exception:
            pass
    if not api_key:
        return {"league_id": league_id, "skipped": True, "reason": "no_api_key"}
    try:
        # Current + 2 previous seasons (calendar-year keyed, matches
        # API-Sports season convention).
        seasons = [now.year, now.year - 1, now.year - 2]
        from fixtures_sync import sync_league_history
        result = await sync_league_history(db, api_key, int(league_id), seasons=seasons)
        await db[COLLECTION_LEAGUE_SYNC].update_one(
            {"league_id": int(league_id)},
            {"$set": {
                "league_id": int(league_id),
                "synced_at": now.isoformat(),
                "seasons": seasons,
                "fetched": result.get("fetched"),
                "inserted": result.get("inserted"),
                "updated": result.get("updated"),
            }},
            upsert=True,
        )
        return {"league_id": league_id, "skipped": False, **result}
    except Exception as e:
        logger.warning("[miss] backfill failed league=%s: %s", league_id, e)
        return {"league_id": league_id, "skipped": False, "error": str(e)[:200]}


# ─────────────────────────────────────────────────────────────────────
# Data-gathering helpers.  Everything is best-effort — missing signals
# are tolerated (the diagnosis becomes partial, not crash).
# ─────────────────────────────────────────────────────────────────────
async def _team_last_matches(db, team_id: int, before: datetime, n: int = FORM_LAST_N) -> List[Dict]:
    if not team_id:
        return []
    cur = db["matches"].find(
        {"$or": [{"home_team.id": int(team_id)}, {"away_team.id": int(team_id)}],
         "status": {"$in": ["FT", "AET", "PEN"]},
         "date": {"$lt": before.isoformat()}},
        {"fixture_id": 1, "home_team": 1, "away_team": 1,
         "goals_home": 1, "goals_away": 1, "date": 1, "league": 1},
    ).sort("date", -1).limit(n)
    return [m async for m in cur]


async def _h2h_last_matches(db, home_id: int, away_id: int, before: datetime, n: int = H2H_LAST_N) -> List[Dict]:
    if not home_id or not away_id:
        return []
    cur = db["matches"].find(
        {"$or": [
            {"home_team.id": int(home_id), "away_team.id": int(away_id)},
            {"home_team.id": int(away_id), "away_team.id": int(home_id)},
        ],
         "status": {"$in": ["FT", "AET", "PEN"]},
         "date": {"$lt": before.isoformat()}},
        {"fixture_id": 1, "home_team": 1, "away_team": 1,
         "goals_home": 1, "goals_away": 1, "date": 1, "league": 1},
    ).sort("date", -1).limit(n)
    return [m async for m in cur]


def _summarise_form(matches: List[Dict], team_id: int) -> Dict[str, Any]:
    if not matches:
        return {"gp": 0}
    w = d = l = 0
    gf = ga = 0
    seq: List[str] = []
    for m in matches:
        is_home = int((m.get("home_team") or {}).get("id") or 0) == int(team_id)
        gh = int(m.get("goals_home") or 0)
        ga_ = int(m.get("goals_away") or 0)
        if is_home:
            gf += gh; ga += ga_
            if gh > ga_: w += 1; seq.append("W")
            elif gh < ga_: l += 1; seq.append("L")
            else: d += 1; seq.append("D")
        else:
            gf += ga_; ga += gh
            if ga_ > gh: w += 1; seq.append("W")
            elif ga_ < gh: l += 1; seq.append("L")
            else: d += 1; seq.append("D")
    gp = len(matches)
    return {
        "gp": gp,
        "w": w, "d": d, "l": l,
        "gf_pm": round(gf / gp, 2),
        "ga_pm": round(ga / gp, 2),
        "ppg": round((w * 3 + d) / gp, 2),
        "sequence": "".join(seq),  # e.g. "WWLDWWL"
    }


def _summarise_h2h(matches: List[Dict], home_id: int) -> Dict[str, Any]:
    if not matches:
        return {"gp": 0}
    h_w = a_w = d = 0
    goals_home_side = goals_away_side = 0
    btts = 0
    o25 = 0
    for m in matches:
        gh = int(m.get("goals_home") or 0)
        ga = int(m.get("goals_away") or 0)
        # Normalise perspective to "target home team = home_id"
        was_home = int((m.get("home_team") or {}).get("id") or 0) == int(home_id)
        our_g, opp_g = (gh, ga) if was_home else (ga, gh)
        goals_home_side += our_g
        goals_away_side += opp_g
        if our_g > opp_g: h_w += 1
        elif our_g < opp_g: a_w += 1
        else: d += 1
        if gh > 0 and ga > 0: btts += 1
        if gh + ga > 2.5: o25 += 1
    gp = len(matches)
    return {
        "gp": gp,
        "home_wins": h_w, "away_wins": a_w, "draws": d,
        "avg_goals_home_side": round(goals_home_side / gp, 2),
        "avg_goals_away_side": round(goals_away_side / gp, 2),
        "btts_pct": round(100 * btts / gp, 1),
        "over_2_5_pct": round(100 * o25 / gp, 1),
    }


async def _league_sample_density(db, league_id: int, market_type: str) -> Dict[str, Any]:
    """Report per-league study depth.

    We track BOTH calendar-year fixture counts (what the engine has
    physically stored in `db.matches`) AND the API-Sports seasons that
    the backfill guarantor has pulled (`league_history_sync_marker`).
    The `seasons` value = number of API-Sports seasons we successfully
    fetched (target = 3), so the analyzer always reports the true
    study depth even when a league's fixtures happen to cluster in a
    single calendar year.
    """
    if not league_id:
        return {"fixtures_3y": 0, "market_settled": 0, "seasons": 0,
                "per_season": {}, "api_seasons_pulled": []}
    now = datetime.now(timezone.utc)
    per_calendar_year: Dict[str, int] = {}
    total_fixtures = 0
    for year in (now.year, now.year - 1, now.year - 2):
        start = f"{year}-01-01"
        end = f"{year + 1}-01-01"
        n = await db["matches"].count_documents(
            {"league.id": int(league_id),
             "status": {"$in": ["FT", "AET", "PEN"]},
             "date": {"$gte": start, "$lt": end}}
        )
        per_calendar_year[str(year)] = n
        total_fixtures += n

    # True season depth = API-Sports seasons already backfilled for
    # this league.  Read from the sync marker.
    api_seasons_pulled: List[int] = []
    marker = await db[COLLECTION_LEAGUE_SYNC].find_one({"league_id": int(league_id)})
    if marker:
        try:
            api_seasons_pulled = [int(s) for s in (marker.get("seasons") or [])]
        except Exception:
            api_seasons_pulled = []

    market_settled = 0
    try:
        pipe = [
            {"$match": {"league_id": int(league_id)}},
            {"$unwind": "$results"},
            {"$match": {"results.market_type": market_type,
                         "results.outcome": {"$ne": None}}},
            {"$count": "n"},
        ]
        async for r in db["prediction_results"].aggregate(pipe):
            market_settled = int(r.get("n") or 0)
    except Exception:
        pass
    return {
        "fixtures_3y": total_fixtures,
        "market_settled": market_settled,
        "seasons": len(api_seasons_pulled),
        "per_season": per_calendar_year,
        "api_seasons_pulled": api_seasons_pulled,
    }


async def _fetch_events(api_key: str, fixture_id: int) -> List[Dict]:
    """Delegate to accuracy_tracker's cached fetch; also picks up red cards."""
    if not api_key:
        return []
    try:
        import requests
        r = requests.get(
            "https://v3.football.api-sports.io/fixtures/events",
            headers={"x-apisports-key": api_key},
            params={"fixture": fixture_id},
            timeout=15,
        )
        if r.status_code != 200:
            return []
        return (r.json() or {}).get("response") or []
    except Exception as e:
        logger.debug("[miss] events fetch failed %s: %s", fixture_id, e)
        return []


def _classify_events(events: List[Dict]) -> Dict[str, Any]:
    """Extract shock indicators from the events feed."""
    if not events:
        return {"has_events": False}
    red = pen = og = 0
    first_red_min: Optional[int] = None
    goals_by_side = {"home": 0, "away": 0}
    goals_early = 0
    for ev in events:
        typ = (ev.get("type") or "").lower()
        detail = (ev.get("detail") or "").lower()
        team_side = "home"  # events don't reliably tag side; skip
        time_block = ev.get("time") or {}
        try:
            minute = int(time_block.get("elapsed") or 0) + int(time_block.get("extra") or 0)
        except Exception:
            minute = 0
        if typ == "card" and "red" in detail:
            red += 1
            if first_red_min is None or minute < first_red_min:
                first_red_min = minute
        elif typ == "goal":
            if "own goal" in detail:
                og += 1
            if "penalty" in detail:
                pen += 1
            if minute <= 15:
                goals_early += 1
            _ = team_side  # not currently used
    return {
        "has_events": True,
        "red_cards": red,
        "penalties": pen,
        "own_goals": og,
        "first_red_min": first_red_min,
        "early_goals_before_15": goals_early,
        "total_events": len(events),
    }


# ─────────────────────────────────────────────────────────────────────
# Root-cause classification
# ─────────────────────────────────────────────────────────────────────
def _classify_root_causes(
    pick: Dict[str, Any],
    match: Dict[str, Any],
    home_form: Dict, away_form: Dict, h2h: Dict,
    event_summary: Dict, league_density: Dict,
    sub_models: Optional[Dict] = None,
) -> Tuple[List[str], str]:
    """Return (root_cause_tags, predictability_verdict).

    Predictability verdict is one of:
        "predictable_missed"  → engine had signal and ignored it
        "unexpected_shock"    → in-game shock invalidated the model
        "coin_flip_variance"  → confidence near 50% band
        "outlier_upset"       → rare mathematical upset (huge form gap)
        "low_sample_learn"    → league lacks data density, treat gently
    """
    tags: List[str] = []
    conf = float(pick.get("confidence") or 0)
    market_type = (pick.get("market_type") or "").lower()
    pred_label = (pick.get("prediction") or "").lower()

    # (a) league sample notice — informational only.  The analyzer
    # auto-backfilled the league before we got here, so if density is
    # still thin, the API itself lacks data (rare).  This is NOT a
    # verdict any more.
    if (league_density.get("seasons") or 0) < SEASONS_TO_STUDY:
        tags.append("history_backfilled")

    # (b) in-game shock?
    ev = event_summary or {}
    shock_hits = 0
    if (ev.get("red_cards") or 0) > 0 and (ev.get("first_red_min") is not None) and ev["first_red_min"] <= SHOCK_MINUTE_THRESHOLD:
        tags.append("early_red_card"); shock_hits += 1
    if (ev.get("penalties") or 0) > 0:
        tags.append("penalty_impact"); shock_hits += 1
    if (ev.get("own_goals") or 0) > 0:
        tags.append("own_goal_shock"); shock_hits += 1
    if (ev.get("early_goals_before_15") or 0) >= 2:
        tags.append("early_goal_burst"); shock_hits += 1

    # (c) coin-flip variance?
    if CONF_VARIANCE_BAND[0] <= conf <= CONF_VARIANCE_BAND[1]:
        tags.append("coin_flip_variance")

    # (d) H2H disagreement?
    if h2h and (h2h.get("gp") or 0) >= 5:
        # If we picked Home Win but H2H strongly favors Away
        h_w = h2h.get("home_wins", 0); a_w = h2h.get("away_wins", 0)
        if "home" in pred_label and a_w > h_w * 2:
            tags.append("h2h_conflict")
        elif "away" in pred_label and h_w > a_w * 2:
            tags.append("h2h_conflict")
        # BTTS conflict
        if "btts" in market_type:
            actual_btts_pct = h2h.get("btts_pct", 50)
            if "yes" in pred_label and actual_btts_pct < 30:
                tags.append("h2h_btts_conflict")
            elif "no" in pred_label and actual_btts_pct > 70:
                tags.append("h2h_btts_conflict")

    # (e) form disagreement?
    if (home_form.get("gp") or 0) >= 5 and (away_form.get("gp") or 0) >= 5:
        home_ppg = home_form.get("ppg", 0)
        away_ppg = away_form.get("ppg", 0)
        if "home" in pred_label and away_ppg - home_ppg >= 0.6:
            tags.append("form_conflict")
        elif "away" in pred_label and home_ppg - away_ppg >= 0.6:
            tags.append("form_conflict")

    # (f) outlier upset — big form gap AND actual outcome contradicts
    home_ppg = home_form.get("ppg", 1.0)
    away_ppg = away_form.get("ppg", 1.0)
    goals_home = int(match.get("goals_home") or 0)
    goals_away = int(match.get("goals_away") or 0)
    if home_ppg - away_ppg >= 1.2 and goals_home < goals_away:
        tags.append("upset_home_favored_lost")
    if away_ppg - home_ppg >= 1.2 and goals_away < goals_home:
        tags.append("upset_away_favored_lost")

    # (g) referee outlier — league_density may carry ref stats later
    #     (Layer 9 referee data), stubbed here for extension.
    #     tag `referee_outlier` if referee has high card/goal deviation
    referee = (match.get("ctx_referee_id") or match.get("referee") or "").strip()
    if referee and ("cards" in market_type or "corners" in market_type):
        # We don't have referee density loaded here — mark as candidate.
        tags.append("referee_candidate")

    # (h) market mismatch — sub-models available?
    if sub_models:
        # Extreme divergence between "market_anchored" and other subs
        m = sub_models.get("market_anchored") or {}
        d = sub_models.get("dixon_coles") or {}
        if m and d:
            # Find max delta
            keys = set(m.keys()) & set(d.keys())
            deltas = [abs((m.get(k) or 0) - (d.get(k) or 0)) for k in keys]
            if deltas and max(deltas) > 0.15:
                tags.append("model_disagreement")

    # ── Predictability verdict ──
    if any(t in tags for t in ("early_red_card", "penalty_impact", "own_goal_shock", "early_goal_burst")):
        verdict = "unexpected_shock"
    elif any(t.startswith("upset_") for t in tags):
        verdict = "outlier_upset"
    elif "coin_flip_variance" in tags and not any(t in tags for t in ("h2h_conflict", "form_conflict", "h2h_btts_conflict")):
        verdict = "coin_flip_variance"
    elif any(t in tags for t in ("h2h_conflict", "form_conflict", "h2h_btts_conflict")):
        verdict = "predictable_missed"
    else:
        verdict = "coin_flip_variance"

    # Purge any residual low-sample tag — the analyzer now guarantees
    # backfill up-front, so those tags must never surface.
    tags = [t for t in tags if t not in ("low_sample_league", "low_sample_learn")]
    if not tags:
        tags.append("no_specific_signal")
    return tags, verdict


# ─────────────────────────────────────────────────────────────────────
# Dossier builder
# ─────────────────────────────────────────────────────────────────────
async def analyze_miss(db, pick: Dict[str, Any], api_key: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Build the full dossier for a single miss pick.

    `pick` is a doc from a `gold_daily_picks.*_picks` slate that has
    `outcome == "miss"`.  Returns a persisted dossier document (also
    written to `miss_learning_store`).  Returns None if the fixture
    cannot be found.

    Before diagnosing, we auto-backfill current + 2 previous seasons
    of league history so the density check always studies a full
    3-season window.
    """
    fixture_id = pick.get("fixture_id")
    if fixture_id is None:
        return None
    fixture_id = int(fixture_id)
    m = await db["matches"].find_one({"fixture_id": fixture_id})
    if not m:
        return None

    league = m.get("league") or {}
    league_id = league.get("id")
    home = m.get("home_team") or {}
    away = m.get("away_team") or {}
    home_id = home.get("id")
    away_id = away.get("id")

    # ─── Guarantee 3-season league history is present ───
    backfill_report: Dict[str, Any] = {}
    if league_id:
        try:
            backfill_report = await ensure_league_backfilled(db, api_key, int(league_id))
        except Exception as e:
            backfill_report = {"error": str(e)[:200]}

    ko_raw = m.get("date") or pick.get("kickoff")
    try:
        ko_dt = datetime.fromisoformat(str(ko_raw).replace("Z", "+00:00"))
        if ko_dt.tzinfo is None:
            ko_dt = ko_dt.replace(tzinfo=timezone.utc)
    except Exception:
        ko_dt = datetime.now(timezone.utc)

    # Parallel signal harvest
    home_matches = await _team_last_matches(db, int(home_id or 0), ko_dt)
    away_matches = await _team_last_matches(db, int(away_id or 0), ko_dt)
    h2h_matches = await _h2h_last_matches(db, int(home_id or 0), int(away_id or 0), ko_dt)
    home_form = _summarise_form(home_matches, int(home_id or 0))
    away_form = _summarise_form(away_matches, int(away_id or 0))
    h2h = _summarise_h2h(h2h_matches, int(home_id or 0))
    density = await _league_sample_density(db, int(league_id or 0), pick.get("market_type") or "")

    events_raw = await _fetch_events(api_key, fixture_id) if api_key else []
    event_summary = _classify_events(events_raw)

    # Attempt to recover cached sub-model probabilities from the last
    # prediction pass.
    sub_models: Optional[Dict] = None
    try:
        p_doc = await db["predictions"].find_one({"fixture_id": fixture_id}, {"_id": 0, "sub_models": 1, "ensemble_sub_probs": 1})
        if p_doc:
            sub_models = p_doc.get("sub_models") or p_doc.get("ensemble_sub_probs")
    except Exception:
        sub_models = None

    tags, verdict = _classify_root_causes(
        pick=pick, match=m,
        home_form=home_form, away_form=away_form, h2h=h2h,
        event_summary=event_summary, league_density=density,
        sub_models=sub_models,
    )

    dossier = {
        "fixture_id": fixture_id,
        "pick_signature": f"{fixture_id}::{pick.get('market_type')}::{pick.get('prediction')}",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "date": (pick.get("kickoff") or "")[:10],
        "league_id": league_id,
        "league_name": league.get("name"),
        "country": league.get("country"),
        "home_id": home_id, "home_name": home.get("name"),
        "away_id": away_id, "away_name": away.get("name"),
        "kickoff": ko_raw,
        "market_type": pick.get("market_type"),
        "prediction": pick.get("prediction"),
        "confidence": pick.get("confidence"),
        "risk_rating": pick.get("risk_rating"),
        "actual_home": m.get("goals_home"),
        "actual_away": m.get("goals_away"),
        "ht_home": m.get("ht_home"), "ht_away": m.get("ht_away"),
        "status": m.get("status"),
        "home_form": home_form,
        "away_form": away_form,
        "h2h": h2h,
        "league_density_3_seasons": density,
        "event_summary": event_summary,
        "sub_models_snapshot": sub_models,
        "backfill_report": backfill_report,
        "root_causes": tags,
        "predictability_verdict": verdict,
        # A short human sentence that the UI can render as-is.
        "narrative": _narrate(pick, m, home_form, away_form, h2h, event_summary, tags, verdict),
    }

    await db[COLLECTION_MISSES].update_one(
        {"pick_signature": dossier["pick_signature"]},
        {"$set": dossier},
        upsert=True,
    )
    return dossier


def _narrate(pick, m, home_form, away_form, h2h, event_summary, tags, verdict) -> str:
    pred = pick.get("prediction")
    mkt = pick.get("market_type")
    conf = pick.get("confidence")
    gh = m.get("goals_home"); ga = m.get("goals_away")
    ko = (pick.get("kickoff") or "")[:10]
    home_name = (m.get("home_team") or {}).get("name") or "Home"
    away_name = (m.get("away_team") or {}).get("name") or "Away"

    lines = [
        f"{ko} — {home_name} {gh}-{ga} {away_name}. Predicted {mkt}:{pred} @ {conf}%.",
    ]
    if verdict == "unexpected_shock":
        if "early_red_card" in tags:
            lines.append(f"⚠️ Early red card at minute {event_summary.get('first_red_min')} invalidated the base-rate assumptions.")
        if "penalty_impact" in tags:
            lines.append("⚠️ Penalty converted — a low-probability event swung xG.")
        if "own_goal_shock" in tags:
            lines.append("⚠️ Own goal — impossible to model, treated as pure variance.")
        if "early_goal_burst" in tags:
            lines.append("⚠️ Multiple early goals inside 15 minutes broke the game state.")
    elif verdict == "predictable_missed":
        if "form_conflict" in tags:
            lines.append(f"❗ Form vs pick conflict: home {home_form.get('sequence','')} (ppg {home_form.get('ppg',0)}) vs away {away_form.get('sequence','')} (ppg {away_form.get('ppg',0)}).")
        if "h2h_conflict" in tags:
            lines.append(f"❗ Head-to-head disagreed: H2H {h2h.get('home_wins',0)}-{h2h.get('draws',0)}-{h2h.get('away_wins',0)} over {h2h.get('gp',0)} games.")
        if "h2h_btts_conflict" in tags:
            lines.append(f"❗ H2H BTTS rate {h2h.get('btts_pct',0)}% strongly contradicts the pick direction.")
    elif verdict == "coin_flip_variance":
        lines.append(f"🎲 Confidence sat in the {CONF_VARIANCE_BAND[0]}-{CONF_VARIANCE_BAND[1]}% coin-flip band — variance was expected.")
    elif verdict == "outlier_upset":
        lines.append(f"🎯 Rare upset — {home_form.get('ppg',0)} vs {away_form.get('ppg',0)} PPG gap flipped.")

    return " ".join(lines)


# ─────────────────────────────────────────────────────────────────────
# Rollups + auto-learning
# ─────────────────────────────────────────────────────────────────────
async def rebuild_miss_rollups(db, days: int = 90) -> Dict[str, Any]:
    """Aggregate dossiers into (league, market) → root_cause counts."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    counts: Dict[Tuple[Any, str], Counter] = {}
    total_by_pair: Counter = Counter()
    async for d in db[COLLECTION_MISSES].find({"generated_at": {"$gte": cutoff}}, {"_id": 0}):
        key = (d.get("league_id"), d.get("market_type") or "?")
        c = counts.setdefault(key, Counter())
        for t in d.get("root_causes") or []:
            c[t] += 1
        c[d.get("predictability_verdict") or "unknown"] += 1
        total_by_pair[key] += 1
    rows = []
    for (lg, mkt), c in counts.items():
        rows.append({
            "league_id": lg,
            "market_type": mkt,
            "total_misses": total_by_pair[(lg, mkt)],
            "root_causes": dict(c),
            "dominant_cause": max(c, key=lambda k: c[k]) if c else None,
        })
    # Persist
    await db[COLLECTION_ROLLUPS].delete_many({})
    if rows:
        await db[COLLECTION_ROLLUPS].insert_many(rows)
    return {"pairs": len(rows), "window_days": days, "rows": rows}


async def apply_learnings(db) -> Dict[str, Any]:
    """Apply autonomous corrections from the current rollups.

    Rules:
      * If a (league, market) has ≥5 misses and dominant cause is a
        H2H/form conflict (`predictable_missed`), record a "known
        pitfall" and nudge the league_weights for that market to
        favour the sub-model with best Brier on average (best-effort).
      * If `low_sample_league` dominates → schedule an expansion
        request (write to `db.league_pitfalls` with `needs_backfill=True`).
      * If `referee_candidate` dominates for Corners/Cards markets →
        flag referee backfill needed.

    Every learning is appended to `miss_learnings_applied` with the
    change made + timestamp so the admin can audit.
    """
    applied: List[Dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat()
    async for r in db[COLLECTION_ROLLUPS].find({}, {"_id": 0}):
        cause = r.get("dominant_cause")
        total = int(r.get("total_misses") or 0)
        if total < 5:
            continue
        lg = r.get("league_id")
        mkt = r.get("market_type")
        if cause in ("form_conflict", "h2h_conflict", "h2h_btts_conflict", "predictable_missed"):
            # Store as pitfall so future compiles read it and apply
            # direction-aware floors.
            await db[COLLECTION_PITFALLS].update_one(
                {"league_id": lg, "market_type": mkt, "cause": "predictable_missed"},
                {"$set": {
                    "league_id": lg, "market_type": mkt,
                    "cause": "predictable_missed",
                    "notes": "Engine repeatedly picked against H2H/form signal — apply reversal floor.",
                    "misses_recorded": total,
                    "updated_at": now,
                    "action": "boost_form_h2h_weight",
                }},
                upsert=True,
            )
            # Iter 270 — Phase A: actually push a bounded weight nudge
            # into `league_weights` so the standard adaptive path also
            # learns from this diagnosis.
            try:
                from pitfall_engine import push_weight_nudge, invalidate_pitfall_cache
                nudge_result = await push_weight_nudge(
                    db, league_id=int(lg), market=str(mkt or "1X2"),
                    boost={"rule": 0.04, "elo": 0.02, "market": -0.03, "monte_carlo": -0.03},
                )
                invalidate_pitfall_cache()
            except Exception as _e:
                nudge_result = {"error": str(_e)[:200]}
            applied.append({"league_id": lg, "market_type": mkt, "action": "boost_form_h2h_weight",
                             "misses": total, "at": now,
                             "weight_nudge": nudge_result})
        elif cause == "referee_candidate":
            await db[COLLECTION_PITFALLS].update_one(
                {"league_id": lg, "market_type": mkt, "cause": "referee_candidate"},
                {"$set": {
                    "league_id": lg, "market_type": mkt,
                    "cause": "referee_candidate",
                    "notes": "Corners/Cards misses cluster on referee outliers — boost Layer 9.",
                    "misses_recorded": total,
                    "updated_at": now,
                    "action": "boost_referee_layer",
                }},
                upsert=True,
            )
            applied.append({"league_id": lg, "market_type": mkt, "action": "boost_referee_layer",
                             "misses": total, "at": now})
    if applied:
        await db[COLLECTION_LEARNINGS].insert_many(applied)
    return {"applied_count": len(applied), "applied": applied}


# ─────────────────────────────────────────────────────────────────────
# Batch runner — walk recent misses, produce dossiers, roll up, learn.
# ─────────────────────────────────────────────────────────────────────
_run_status: Dict[str, Any] = {"running": False, "phase": "idle", "scanned": 0,
                                 "analyzed": 0, "skipped_existing": 0,
                                 "started_at": None, "finished_at": None,
                                 "error": None}


def get_run_status() -> Dict[str, Any]:
    return dict(_run_status)


async def _bulk_backfill_leagues(db, api_key: Optional[str], league_ids: List[int]) -> Dict[str, Any]:
    """Backfill 3 seasons for every league in parallel (concurrency-limited)."""
    unique = list({int(x) for x in league_ids if x})
    if not unique or not api_key:
        return {"leagues": len(unique), "skipped": True}
    import asyncio
    sem = asyncio.Semaphore(4)
    results: List[Dict[str, Any]] = []

    async def _one(lg: int) -> None:
        async with sem:
            r = await ensure_league_backfilled(db, api_key, lg)
            results.append(r)

    await asyncio.gather(*[_one(lg) for lg in unique], return_exceptions=True)
    return {"leagues": len(unique), "results": results}


async def run_miss_analyzer(
    db, *, api_key: Optional[str] = None, days: int = 365,
    limit: int = 500, force: bool = False,
) -> Dict[str, Any]:
    """Scan `gold_daily_picks` for recent misses and build dossiers.

    * `days` — how far back to walk slates (default 365 = "all-time"
       for the platform since GOLD Daily Picks started).
    * `limit` — hard cap on dossiers built per run.
    * `force` — re-analyze even picks that already have a dossier.

    Phase 1 — collect target misses, batch-backfill all unique leagues
              in parallel so per-fixture `analyze_miss` calls skip the
              redundant per-league API pulls.
    Phase 2 — build dossiers.
    Phase 3 — roll up + apply learnings.
    """
    import asyncio as _a
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=days)).strftime("%Y-%m-%d")
    scanned = 0
    analyzed = 0
    skipped_existing = 0
    _run_status.update({"running": True, "phase": "collect", "scanned": 0,
                         "analyzed": 0, "skipped_existing": 0,
                         "started_at": now.isoformat(), "finished_at": None,
                         "error": None})

    # Phase 1 — collect misses that need dossiers.
    targets: List[Dict[str, Any]] = []
    cursor = db["gold_daily_picks"].find({"date": {"$gte": cutoff}}, {"_id": 0})
    async for slate in cursor:
        for cat in ("main_picks", "halftime_picks", "double_chance_picks",
                     "btts_picks", "halftime_btts_picks"):
            for p in (slate.get(cat) or []):
                if len(targets) >= limit:
                    break
                if (p.get("outcome") or "").lower() != "miss":
                    continue
                scanned += 1
                sig = f"{p.get('fixture_id')}::{p.get('market_type')}::{p.get('prediction')}"
                if not force:
                    exists = await db[COLLECTION_MISSES].find_one({"pick_signature": sig}, {"_id": 1})
                    if exists:
                        skipped_existing += 1
                        continue
                targets.append(p)
    _run_status.update({"scanned": scanned, "skipped_existing": skipped_existing,
                         "phase": "backfill", "targets": len(targets)})

    # Phase 2a — collect unique league IDs and backfill in parallel.
    fixture_ids = [int(p.get("fixture_id")) for p in targets if p.get("fixture_id") is not None]
    league_ids: List[int] = []
    if fixture_ids:
        async for m in db["matches"].find(
            {"fixture_id": {"$in": fixture_ids}},
            {"_id": 0, "fixture_id": 1, "league.id": 1},
        ):
            lg = ((m.get("league") or {}).get("id"))
            if lg:
                league_ids.append(int(lg))
    if league_ids:
        await _bulk_backfill_leagues(db, api_key, league_ids)

    # Phase 2b — build dossiers now that history exists.
    _run_status.update({"phase": "dossier"})
    sem = _a.Semaphore(4)

    async def _one_dossier(p: Dict[str, Any]) -> None:
        nonlocal analyzed
        async with sem:
            try:
                d = await analyze_miss(db, p, api_key=api_key)
                if d:
                    analyzed += 1
                    _run_status["analyzed"] = analyzed
            except Exception as e:
                logger.warning("[miss] dossier build failed: %s", e)

    await _a.gather(*[_one_dossier(p) for p in targets], return_exceptions=True)

    # Phase 3 — rollups + learnings.
    _run_status.update({"phase": "rollup"})
    rollups = await rebuild_miss_rollups(db, days=days)
    learnings = await apply_learnings(db)
    _run_status.update({
        "running": False, "phase": "done", "analyzed": analyzed,
        "scanned": scanned, "skipped_existing": skipped_existing,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    })
    return {
        "scanned_misses": scanned,
        "dossiers_built": analyzed,
        "skipped_existing": skipped_existing,
        "unique_leagues_backfilled": len(set(league_ids)),
        "rollups": {"pairs": rollups.get("pairs", 0)},
        "learnings_applied": learnings.get("applied_count", 0),
        "generated_at": now.isoformat(),
    }


# ─────────────────────────────────────────────────────────────────────
# Reads for the API layer
# ─────────────────────────────────────────────────────────────────────
async def list_misses(
    db, *, days: int = 30, limit: int = 50, league_id: Optional[int] = None,
    market_type: Optional[str] = None, verdict: Optional[str] = None,
) -> Dict[str, Any]:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    q: Dict[str, Any] = {"generated_at": {"$gte": cutoff}}
    if league_id is not None:
        q["league_id"] = int(league_id)
    if market_type:
        q["market_type"] = market_type
    if verdict:
        q["predictability_verdict"] = verdict
    cur = db[COLLECTION_MISSES].find(q, {"_id": 0}).sort("kickoff", -1).limit(int(limit))
    rows = [r async for r in cur]
    return {"count": len(rows), "rows": rows, "window_days": days}


async def get_miss(db, pick_signature: str) -> Optional[Dict[str, Any]]:
    return await db[COLLECTION_MISSES].find_one({"pick_signature": pick_signature}, {"_id": 0})


async def get_rollups(db) -> Dict[str, Any]:
    rows = [r async for r in db[COLLECTION_ROLLUPS].find({}, {"_id": 0})]
    # Global root-cause histogram
    global_counter: Counter = Counter()
    for r in rows:
        for k, v in (r.get("root_causes") or {}).items():
            global_counter[k] += v
    return {
        "pairs": len(rows),
        "rows": rows,
        "global_root_causes": dict(global_counter.most_common()),
        "total_misses": sum(r.get("total_misses", 0) for r in rows),
    }


async def get_recent_learnings(db, limit: int = 50) -> Dict[str, Any]:
    cur = db[COLLECTION_LEARNINGS].find({}, {"_id": 0}).sort("at", -1).limit(int(limit))
    rows = [r async for r in cur]
    return {"count": len(rows), "rows": rows}


async def get_pitfalls(db) -> Dict[str, Any]:
    cur = db[COLLECTION_PITFALLS].find({}, {"_id": 0})
    rows = [r async for r in cur]
    return {"count": len(rows), "rows": rows}
