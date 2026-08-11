"""Iter 56 — Team Scope-Aware Form.

Multi-dimensional team-shape summary used by every NDAKUBET prediction
engine when the upcoming fixture is a UEFA continental competition
(UCL / UEL / UECL / Super Cup / CWC) or any other continental /
international club competition where the sample of *fixture-relevant*
matches is too small to be predictive on its own.

Problem
-------
Predicting a Champions League match from only that team's UCL history
gives you 6–12 datapoints — too noisy for a stable prediction. The
team's TRUE current competitive shape lives in its domestic league
(where it plays 30+ matches / season). This module fetches the team's
full recent match window from `db.matches`, buckets each match into
one of the 4 competition scopes (DOMESTIC / CONTINENTAL /
INTERNATIONAL_NT / FRIENDLY), and computes per-scope metrics —
ppg, gf_pm, ga_pm, home/away splits, BTTS%, O2.5%, clean-sheet% —
so the prediction engine has *both* the domestic-shape ground truth
AND the continental sample separately available before it makes a
decision.

Not just a filter — a decomposition.  The engines can still ask for a
single relevance-weighted composite (identical to Iter 275n's
behaviour) but they now also see the raw domestic-league form
separately.  When upcoming = CONTINENTAL, they can boost the domestic
signal to the primary role.

Public API
----------
    build_team_scope_form(db, team_id, upcoming_ctx, upcoming_kickoff_iso,
                          *, window=25) → dict

Fields returned
---------------
    primary_domestic_league_id          int|None
    primary_domestic_league_name        str|None
    domestic:    {matches, ppg, gf_pm, ga_pm, home_ppg, away_ppg,
                  home_matches, away_matches, btts_rate, over_25_rate,
                  clean_sheet_rate, form_seq}
    continental: same shape
    cup:         same shape
    friendly:    same shape (only populated when actually present)
    overall_recent:      same shape (all matches, unfiltered)
    weighted_composite:  same shape but computed with the
                         `relevance_weight(historical_ctx, upcoming_ctx)`
                         matrix — the "single number" view for legacy
                         callers.
    sample_dimensions:   {domestic, continental, cup, international_nt,
                          friendly} — raw counts.
    scope_ready:         bool — True when we have ≥5 DOMESTIC and
                         ≥1 CONTINENTAL matches.  Used by the
                         prediction engines to decide whether to
                         apply the "study domestic form deeply" boost.
    audit:               list[str] — human-readable notes for the UI
                         dossier chip ("21 domestic matches analysed,
                         6 continental — domestic form used at 70%").
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from competition_context import (
    LEAGUE, DOMESTIC_CUP, CONTINENTAL_CLUB, PLAYOFF,
    INTERNATIONAL_COMP, INTERNATIONAL_FRIENDLY, CLUB_FRIENDLY, OTHER,
    SCOPE_DOMESTIC, SCOPE_CONTINENTAL, SCOPE_INTERNATIONAL_NT, SCOPE_FRIENDLY,
    classify_context, competition_scope, relevance_weight,
)

logger = logging.getLogger(__name__)

DEFAULT_WINDOW = 25         # pull last 25 settled matches per team
MIN_MATCHES_SCOPE_READY = 5
_SETTLED = {"$in": ["FT", "AET", "PEN"]}


def _blank_bucket() -> Dict[str, Any]:
    return {
        "matches": 0, "wins": 0, "draws": 0, "losses": 0,
        "ppg": 0.0,
        "gf_pm": 0.0, "ga_pm": 0.0,
        "home_matches": 0, "away_matches": 0,
        "home_ppg": 0.0, "away_ppg": 0.0,
        "home_gf_pm": 0.0, "home_ga_pm": 0.0,
        "away_gf_pm": 0.0, "away_ga_pm": 0.0,
        "btts_rate": 0.0, "over_25_rate": 0.0, "over_15_rate": 0.0,
        "clean_sheet_rate": 0.0, "failed_to_score_rate": 0.0,
        "form_seq": "",
    }


def _add_to_bucket(bucket: Dict[str, Any], row: Dict[str, Any]) -> None:
    """In-place: fold a settled-match row into a bucket accumulator.
    Row shape: {result, goals_for, goals_against, is_home}.
    """
    bucket["matches"] += 1
    r = row["result"]
    bucket["form_seq"] += r
    if r == "W":
        bucket["wins"] += 1
    elif r == "D":
        bucket["draws"] += 1
    else:
        bucket["losses"] += 1
    bucket["gf_pm"] += row["goals_for"]
    bucket["ga_pm"] += row["goals_against"]
    if row.get("is_home"):
        bucket["home_matches"] += 1
        bucket["home_gf_pm"] += row["goals_for"]
        bucket["home_ga_pm"] += row["goals_against"]
        bucket["home_ppg"] += 3 if r == "W" else (1 if r == "D" else 0)
    else:
        bucket["away_matches"] += 1
        bucket["away_gf_pm"] += row["goals_for"]
        bucket["away_ga_pm"] += row["goals_against"]
        bucket["away_ppg"] += 3 if r == "W" else (1 if r == "D" else 0)
    if row["goals_for"] >= 1 and row["goals_against"] >= 1:
        bucket["btts_rate"] += 1
    if (row["goals_for"] + row["goals_against"]) >= 3:
        bucket["over_25_rate"] += 1
    if (row["goals_for"] + row["goals_against"]) >= 2:
        bucket["over_15_rate"] += 1
    if row["goals_against"] == 0:
        bucket["clean_sheet_rate"] += 1
    if row["goals_for"] == 0:
        bucket["failed_to_score_rate"] += 1


def _finalise_bucket(bucket: Dict[str, Any]) -> Dict[str, Any]:
    n = bucket["matches"]
    if n == 0:
        return bucket
    bucket["ppg"] = round((bucket["wins"] * 3 + bucket["draws"]) / n, 3)
    bucket["gf_pm"] = round(bucket["gf_pm"] / n, 3)
    bucket["ga_pm"] = round(bucket["ga_pm"] / n, 3)
    for prefix in ("home", "away"):
        nn = bucket[f"{prefix}_matches"]
        if nn > 0:
            bucket[f"{prefix}_ppg"] = round(bucket[f"{prefix}_ppg"] / nn, 3)
            bucket[f"{prefix}_gf_pm"] = round(bucket[f"{prefix}_gf_pm"] / nn, 3)
            bucket[f"{prefix}_ga_pm"] = round(bucket[f"{prefix}_ga_pm"] / nn, 3)
    for r in ("btts_rate", "over_25_rate", "over_15_rate",
              "clean_sheet_rate", "failed_to_score_rate"):
        bucket[r] = round(bucket[r] / n, 4)
    return bucket


def _weighted_bucket_add(bucket: Dict[str, Any], row: Dict[str, Any], w: float) -> None:
    """In-place weighted accumulation for the `weighted_composite` view.

    Same layout as `_add_to_bucket` but every count/goal contribution
    is scaled by `w` (the historical→upcoming relevance weight).
    The `_finalise_weighted_bucket` step then divides by the SUM of
    weights to get calibrated per-match metrics.
    """
    r = row["result"]
    pts = 3 if r == "W" else (1 if r == "D" else 0)
    bucket["_weight_sum"] += w
    bucket["_weighted_pts"] += pts * w
    bucket["_weighted_gf"] += row["goals_for"] * w
    bucket["_weighted_ga"] += row["goals_against"] * w
    if row.get("is_home"):
        bucket["_home_w_sum"] += w
        bucket["_home_w_pts"] += pts * w
        bucket["_home_w_gf"] += row["goals_for"] * w
        bucket["_home_w_ga"] += row["goals_against"] * w
    else:
        bucket["_away_w_sum"] += w
        bucket["_away_w_pts"] += pts * w
        bucket["_away_w_gf"] += row["goals_for"] * w
        bucket["_away_w_ga"] += row["goals_against"] * w
    if row["goals_for"] >= 1 and row["goals_against"] >= 1:
        bucket["_w_btts"] += w
    if (row["goals_for"] + row["goals_against"]) >= 3:
        bucket["_w_o25"] += w
    if row["goals_against"] == 0:
        bucket["_w_cs"] += w
    if row["goals_for"] == 0:
        bucket["_w_fts"] += w
    bucket["matches"] += 1  # raw count for observability
    if r == "W":
        bucket["wins"] += 1
    elif r == "D":
        bucket["draws"] += 1
    else:
        bucket["losses"] += 1


def _finalise_weighted_bucket(b: Dict[str, Any]) -> Dict[str, Any]:
    ws = b.pop("_weight_sum", 0.0)
    out = _blank_bucket()
    out["matches"] = b["matches"]
    out["wins"] = b["wins"]
    out["draws"] = b["draws"]
    out["losses"] = b["losses"]
    if ws > 0:
        out["ppg"] = round(b.pop("_weighted_pts", 0.0) / ws, 3)
        out["gf_pm"] = round(b.pop("_weighted_gf", 0.0) / ws, 3)
        out["ga_pm"] = round(b.pop("_weighted_ga", 0.0) / ws, 3)
    hw = b.pop("_home_w_sum", 0.0)
    if hw > 0:
        out["home_matches"] = int(round(hw))  # approximate effective count
        out["home_ppg"] = round(b.pop("_home_w_pts", 0.0) / hw, 3)
        out["home_gf_pm"] = round(b.pop("_home_w_gf", 0.0) / hw, 3)
        out["home_ga_pm"] = round(b.pop("_home_w_ga", 0.0) / hw, 3)
    aw = b.pop("_away_w_sum", 0.0)
    if aw > 0:
        out["away_matches"] = int(round(aw))
        out["away_ppg"] = round(b.pop("_away_w_pts", 0.0) / aw, 3)
        out["away_gf_pm"] = round(b.pop("_away_w_gf", 0.0) / aw, 3)
        out["away_ga_pm"] = round(b.pop("_away_w_ga", 0.0) / aw, 3)
    if ws > 0:
        out["btts_rate"] = round(b.pop("_w_btts", 0.0) / ws, 4)
        out["over_25_rate"] = round(b.pop("_w_o25", 0.0) / ws, 4)
        out["clean_sheet_rate"] = round(b.pop("_w_cs", 0.0) / ws, 4)
        out["failed_to_score_rate"] = round(b.pop("_w_fts", 0.0) / ws, 4)
    out["_effective_weight"] = round(ws, 3)
    return out


def _match_row(m: Dict[str, Any], team_id: int) -> Optional[Dict[str, Any]]:
    """Convert a `db.matches` doc into a compact team-scoped row."""
    home = m.get("home_team") or {}
    away = m.get("away_team") or {}
    home_id = int(home.get("id") or 0)
    away_id = int(away.get("id") or 0)
    if team_id not in (home_id, away_id):
        return None
    gh = m.get("goals_home")
    ga = m.get("goals_away")
    if gh is None or ga is None:
        g = m.get("goals") or (m.get("score") or {}).get("fulltime") or {}
        if isinstance(g, dict):
            gh = g.get("home"); ga = g.get("away")
    try:
        gh = int(gh); ga = int(ga)
    except (TypeError, ValueError):
        return None
    is_home = (home_id == team_id)
    gf, gag = (gh, ga) if is_home else (ga, gh)
    if gf > gag: r = "W"
    elif gf < gag: r = "L"
    else: r = "D"
    return {
        "result": r,
        "goals_for": gf,
        "goals_against": gag,
        "is_home": is_home,
        "league": m.get("league") or {},
        "date": m.get("date"),
    }


async def build_team_scope_form(
    db,
    team_id: int,
    *,
    upcoming_ctx: str = LEAGUE,
    upcoming_kickoff_iso: Optional[str] = None,
    window: int = DEFAULT_WINDOW,
) -> Dict[str, Any]:
    """Fetch and bucket a team's recent form across every competition
    scope. Never raises — returns a payload with empty buckets on any
    error so callers can inspect `scope_ready` and downgrade gracefully.
    """
    result: Dict[str, Any] = {
        "team_id": int(team_id) if team_id else None,
        "upcoming_ctx": upcoming_ctx,
        "window": window,
        "primary_domestic_league_id": None,
        "primary_domestic_league_name": None,
        "domestic": _blank_bucket(),
        "continental": _blank_bucket(),
        "cup": _blank_bucket(),
        "international_nt": _blank_bucket(),
        "friendly": _blank_bucket(),
        "overall_recent": _blank_bucket(),
        "weighted_composite": _blank_bucket(),
        "sample_dimensions": {
            "domestic": 0, "continental": 0, "cup": 0,
            "international_nt": 0, "friendly": 0,
        },
        "scope_ready": False,
        "audit": [],
    }
    if not team_id:
        return result

    query: Dict[str, Any] = {
        "$or": [
            {"home_team.id": int(team_id)},
            {"away_team.id": int(team_id)},
        ],
        "$or_status": None,  # sentinel replaced below
    }
    # Two schema shapes tolerated (see h2h_engine notes).
    query.pop("$or_status", None)
    query["$or"] = [
        {"home_team.id": int(team_id), "$or": [{"status.short": _SETTLED}, {"status": _SETTLED}]},
        {"away_team.id": int(team_id), "$or": [{"status.short": _SETTLED}, {"status": _SETTLED}]},
    ]
    if upcoming_kickoff_iso:
        query["date"] = {"$lt": upcoming_kickoff_iso}

    try:
        cursor = db["matches"].find(
            query,
            {
                "_id": 0, "home_team": 1, "away_team": 1,
                "goals": 1, "goals_home": 1, "goals_away": 1,
                "score": 1, "date": 1, "league": 1, "status": 1,
            },
        ).sort("date", -1).limit(int(window))
        matches = await cursor.to_list(length=int(window))
    except Exception as e:
        logger.debug("team_scope_form fetch failed for team=%s: %s", team_id, e)
        matches = []

    if not matches:
        return result

    # Prepare the weighted composite bucket separately (uses hidden
    # `_weight_sum` accumulators — see `_weighted_bucket_add`).
    wcomp = {
        "matches": 0, "wins": 0, "draws": 0, "losses": 0,
        "_weight_sum": 0.0, "_weighted_pts": 0.0,
        "_weighted_gf": 0.0, "_weighted_ga": 0.0,
        "_home_w_sum": 0.0, "_home_w_pts": 0.0,
        "_home_w_gf": 0.0, "_home_w_ga": 0.0,
        "_away_w_sum": 0.0, "_away_w_pts": 0.0,
        "_away_w_gf": 0.0, "_away_w_ga": 0.0,
        "_w_btts": 0.0, "_w_o25": 0.0, "_w_cs": 0.0, "_w_fts": 0.0,
    }

    league_id_counts: Dict[int, int] = {}
    league_id_names: Dict[int, str] = {}

    for m in matches:
        row = _match_row(m, team_id)
        if not row:
            continue
        ctx = classify_context(m)
        scope = competition_scope(ctx)
        w = relevance_weight(ctx, upcoming_ctx)
        row["_ctx"] = ctx
        row["_scope"] = scope
        row["_form_weight"] = w

        # Bucket assignment
        if scope == SCOPE_DOMESTIC:
            if ctx == LEAGUE or ctx == PLAYOFF:
                _add_to_bucket(result["domestic"], row)
                result["sample_dimensions"]["domestic"] += 1
                lg = row.get("league") or {}
                lid = int(lg.get("id") or 0)
                if lid:
                    league_id_counts[lid] = league_id_counts.get(lid, 0) + 1
                    league_id_names[lid] = lg.get("name") or ""
            elif ctx == DOMESTIC_CUP:
                _add_to_bucket(result["cup"], row)
                result["sample_dimensions"]["cup"] += 1
        elif scope == SCOPE_CONTINENTAL:
            _add_to_bucket(result["continental"], row)
            result["sample_dimensions"]["continental"] += 1
        elif scope == SCOPE_INTERNATIONAL_NT:
            _add_to_bucket(result["international_nt"], row)
            result["sample_dimensions"]["international_nt"] += 1
        elif scope == SCOPE_FRIENDLY:
            _add_to_bucket(result["friendly"], row)
            result["sample_dimensions"]["friendly"] += 1

        _add_to_bucket(result["overall_recent"], row)
        _weighted_bucket_add(wcomp, row, w)

    # Finalise all buckets.
    for k in ("domestic", "continental", "cup", "international_nt",
              "friendly", "overall_recent"):
        result[k] = _finalise_bucket(result[k])
    result["weighted_composite"] = _finalise_weighted_bucket(wcomp)

    # Identify primary domestic league (most-played LEAGUE in the window).
    if league_id_counts:
        top_lid, _n = max(league_id_counts.items(), key=lambda kv: kv[1])
        result["primary_domestic_league_id"] = top_lid
        result["primary_domestic_league_name"] = league_id_names.get(top_lid) or None

    dom_n = result["domestic"]["matches"]
    cont_n = result["continental"]["matches"]
    result["scope_ready"] = dom_n >= MIN_MATCHES_SCOPE_READY

    # Audit rationale for the dossier chip.
    result["audit"].append(
        f"team_scope: window={len(matches)} → "
        f"domestic={dom_n} continental={cont_n} "
        f"cup={result['cup']['matches']} intl_nt={result['international_nt']['matches']} "
        f"friendly={result['friendly']['matches']}"
    )
    if upcoming_ctx == CONTINENTAL_CLUB and result["scope_ready"]:
        result["audit"].append(
            f"upcoming=CONTINENTAL_CLUB → domestic form ({dom_n} matches, "
            f"{result['domestic']['ppg']:.2f} ppg, {result['domestic']['gf_pm']:.2f} gf/pm) "
            f"used as PRIMARY team-shape signal; continental sample ({cont_n} matches) "
            f"provides supplementary opponent-quality context"
        )
    elif upcoming_ctx == CONTINENTAL_CLUB and not result["scope_ready"]:
        result["audit"].append(
            f"upcoming=CONTINENTAL_CLUB but only {dom_n} domestic matches — "
            f"falling back to weighted composite (all competitions)"
        )
    return result


# ══════════════════════════════════════════════════════════════════
# Adjustment helper — used by the 3 prediction engines when
# upcoming is CONTINENTAL / INTERNATIONAL_CLUB.
# ══════════════════════════════════════════════════════════════════
def compute_scope_form_delta(
    home_scope: Dict[str, Any],
    away_scope: Dict[str, Any],
    *,
    upcoming_ctx: str = LEAGUE,
) -> Dict[str, Any]:
    """Return bounded xG + 1X2 deltas driven by the DOMESTIC-form gap
    between the two teams.  Only meaningful when both scopes are ready
    AND upcoming_ctx is CONTINENTAL_CLUB.

    Bounded to ±0.20 xG and ±3pp on 1X2 so the scope-aware boost
    supplements (never overrides) the ensemble's core prediction.
    """
    out = {
        "applied": False,
        "reason": None,
        "home_xg_delta": 0.0, "away_xg_delta": 0.0,
        "p_home_delta": 0.0, "p_draw_delta": 0.0, "p_away_delta": 0.0,
        "audit": [],
    }
    if upcoming_ctx != CONTINENTAL_CLUB:
        out["reason"] = "upcoming_not_continental"
        return out
    if not home_scope.get("scope_ready") or not away_scope.get("scope_ready"):
        out["reason"] = "insufficient_domestic_sample"
        out["audit"].append(
            f"scope_form: scope_ready home={home_scope.get('scope_ready')} "
            f"away={away_scope.get('scope_ready')} — skipping"
        )
        return out

    h_dom = home_scope["domestic"]
    a_dom = away_scope["domestic"]
    # ── xG shift: (home domestic gf_pm − home_ga baseline) vs symmetric
    # for away. Bounded ±0.20 per side.
    def _clamp(x, lo, hi): return max(lo, min(hi, x))
    home_xg_delta = _clamp((h_dom["gf_pm"] - 1.35) * 0.15 - (a_dom["ga_pm"] - 1.35) * 0.10, -0.20, 0.20)
    away_xg_delta = _clamp((a_dom["gf_pm"] - 1.35) * 0.15 - (h_dom["ga_pm"] - 1.35) * 0.10, -0.20, 0.20)
    # ── 1X2 shift from PPG differential
    ppg_gap = h_dom["ppg"] - a_dom["ppg"]           # -3..+3
    p_home_delta = _clamp(ppg_gap * 0.010, -0.03, 0.03)   # ±3pp
    p_away_delta = _clamp(-ppg_gap * 0.010, -0.03, 0.03)
    p_draw_delta = -(p_home_delta + p_away_delta) * 0.30   # small counter-nudge

    out.update({
        "applied": True,
        "home_xg_delta": round(home_xg_delta, 3),
        "away_xg_delta": round(away_xg_delta, 3),
        "p_home_delta": round(p_home_delta, 4),
        "p_draw_delta": round(p_draw_delta, 4),
        "p_away_delta": round(p_away_delta, 4),
    })
    out["audit"].append(
        f"scope_form: domestic ppg h={h_dom['ppg']:.2f} vs a={a_dom['ppg']:.2f} "
        f"(gap={ppg_gap:+.2f}) → ΔH={p_home_delta*100:+.2f}pp ΔA={p_away_delta*100:+.2f}pp"
    )
    out["audit"].append(
        f"scope_form: domestic gf/pm h={h_dom['gf_pm']:.2f} a={a_dom['gf_pm']:.2f} "
        f"ga/pm h={h_dom['ga_pm']:.2f} a={a_dom['ga_pm']:.2f} → "
        f"ΔxG_h={home_xg_delta:+.3f} ΔxG_a={away_xg_delta:+.3f}"
    )
    return out
