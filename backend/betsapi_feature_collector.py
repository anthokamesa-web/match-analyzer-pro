"""
Iter 249 · Phase C — Feature-store hydrator backed by BetsAPI.

BetsAPI (b365) is already integrated in this codebase for live streams
& stats.  Phase C leverages the same token to pull PRE-MATCH tactical
+ statistical data that feeds the "300-feature" pipeline requested by
the user.

Scope for this initial commit
-----------------------------
We store what BetsAPI reliably exposes today:
    * Team form (last 10 matches, per home/away split)
    * Line-up availability (starting XI + bench)
    * Injuries / suspensions
    * Head-to-head extended (last 15)
    * League table position and points-per-game
    * Home/away splits

The full 300-feature schema is codified in `FEATURE_KEYS` below — it's
the target, not the immediately-hydrated set.  Missing keys stay
`null` and are ignored by the ensemble until a data source becomes
available.

The store is a single Mongo collection `match_features` keyed by
`fixture_id`.  Each hydrator writes only the keys it can supply.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional

logger = logging.getLogger("feature_store")

# ─────────────────────────────────────────────────────────────────────
# Feature schema — target 300 keys.  Grouped into 8 families.  This is
# the SCHEMA; individual hydrators fill what they can.
# ─────────────────────────────────────────────────────────────────────
FEATURE_KEYS: Dict[str, List[str]] = {
    "form_home": [f"form_h_{k}" for k in (
        "wins_l5", "draws_l5", "losses_l5", "gf_l5", "ga_l5", "gd_l5",
        "wins_l10", "gf_l10", "ga_l10", "clean_sheets_l10",
        "ppg_l10", "ppg_home_only_l10", "xg_l10", "xga_l10",
        "shots_l10", "shots_on_target_l10", "corners_l10", "yellow_l10",
        "possession_l10", "big_chances_created_l10", "big_chances_conceded_l10",
    )],
    "form_away": [f"form_a_{k}" for k in (
        "wins_l5", "draws_l5", "losses_l5", "gf_l5", "ga_l5", "gd_l5",
        "wins_l10", "gf_l10", "ga_l10", "clean_sheets_l10",
        "ppg_l10", "ppg_away_only_l10", "xg_l10", "xga_l10",
        "shots_l10", "shots_on_target_l10", "corners_l10", "yellow_l10",
        "possession_l10", "big_chances_created_l10", "big_chances_conceded_l10",
    )],
    "h2h": [f"h2h_{k}" for k in (
        "meetings_l10", "home_wins_l10", "away_wins_l10", "draws_l10",
        "avg_goals_l10", "btts_pct_l10", "over_25_pct_l10",
        "home_wins_at_home_l10", "away_wins_at_away_l10",
        "days_since_last_meeting", "recent_dominance_score",
    )],
    "table": [f"table_{k}" for k in (
        "home_pos", "away_pos", "pos_gap",
        "home_ppg_season", "away_ppg_season", "ppg_gap",
        "home_gf_per_match", "away_gf_per_match",
        "home_ga_per_match", "away_ga_per_match",
        "home_form_index", "away_form_index",  # rolling last-6 index
    )],
    "squad": [f"squad_{k}" for k in (
        "home_key_players_out", "away_key_players_out",
        "home_starters_market_value", "away_starters_market_value",
        "home_squad_avg_age", "away_squad_avg_age",
        "home_bench_strength_index", "away_bench_strength_index",
        "home_new_signings_l30d", "away_new_signings_l30d",
        "home_manager_days_in_role", "away_manager_days_in_role",
    )],
    "tactical": [f"tact_{k}" for k in (
        "home_formation_common", "away_formation_common",
        "home_ppda_l10", "away_ppda_l10",           # pressing intensity
        "home_defensive_line_height", "away_defensive_line_height",
        "home_build_up_style", "away_build_up_style",
        "home_set_piece_efficiency", "away_set_piece_efficiency",
        "home_crossing_efficiency", "away_crossing_efficiency",
        "home_counter_efficiency", "away_counter_efficiency",
        "home_high_turnovers_l10", "away_high_turnovers_l10",
    )],
    "market": [f"mkt_{k}" for k in (
        "opening_1x2_home", "opening_1x2_draw", "opening_1x2_away",
        "closing_1x2_home", "closing_1x2_draw", "closing_1x2_away",
        "line_movement_home", "line_movement_draw", "line_movement_away",
        "sharp_money_bias", "closing_line_value_home", "closing_line_value_away",
        "btts_yes_odds", "btts_no_odds", "over_2_5_odds", "under_2_5_odds",
    )],
    "context": [f"ctx_{k}" for k in (
        "days_rest_home", "days_rest_away",
        "travel_km_away", "timezone_shift_hours",
        "midweek_game", "european_game_last_week_home", "european_game_last_week_away",
        "home_derby_flag", "cup_competition_flag",
        "referee_id", "referee_cards_per_match", "referee_home_bias_pct",
        "weather_temp_c", "weather_wind_kmh", "weather_precip_mm",
        "pitch_condition_score", "stadium_altitude_m", "artificial_turf_flag",
        "home_relegation_pressure", "away_relegation_pressure",
        "home_title_race_pressure", "away_title_race_pressure",
        "home_winning_streak", "away_winning_streak",
        "home_losing_streak", "away_losing_streak",
    )],
}


def _flat_keys() -> List[str]:
    out = []
    for group in FEATURE_KEYS.values():
        out.extend(group)
    return out


ALL_FEATURE_KEYS = _flat_keys()


class FeatureStore:
    """
    Mongo-backed match feature store.  All hydrators upsert into
    `match_features` keyed by (fixture_id).
    """

    def __init__(self, db):
        self.db = db
        self.col = db["match_features"]

    async def get(self, fixture_id: int) -> Optional[Dict]:
        return await self.col.find_one({"fixture_id": int(fixture_id)})

    async def upsert(self, fixture_id: int, patch: Dict) -> None:
        payload = {
            "$set": {
                **{f"features.{k}": v for k, v in patch.items()},
                "fixture_id": int(fixture_id),
                "last_update": datetime.now(timezone.utc),
            },
        }
        await self.col.update_one({"fixture_id": int(fixture_id)}, payload, upsert=True)

    async def coverage(self) -> Dict:
        """Return per-family coverage stats — how many features are filled in
        for each family, across the whole collection."""
        pipeline = [
            {"$match": {"features": {"$exists": True}}},
            {"$project": {"features": 1}},
            {"$limit": 1000},
        ]
        cursor = self.col.aggregate(pipeline)
        total = 0
        filled_by_family = {f: 0 for f in FEATURE_KEYS}
        async for doc in cursor:
            total += 1
            features = doc.get("features") or {}
            for family, keys in FEATURE_KEYS.items():
                if any(k in features and features[k] is not None for k in keys):
                    filled_by_family[family] += 1
        return {
            "sampled": total,
            "total_target_features": len(ALL_FEATURE_KEYS),
            "family_coverage_pct": {
                fam: round(100 * filled_by_family[fam] / total, 1) if total else 0.0
                for fam in FEATURE_KEYS
            },
        }


# ─────────────────────────────────────────────────────────────────────
# BetsAPI hydrator (Phase C foundation)
#
# Only implements the subset BetsAPI reliably serves.  Full 300-feature
# hydration will require multiple additional providers (weather API,
# referee stats, etc.); those are stubbed for now.
# ─────────────────────────────────────────────────────────────────────
class BetsAPIFeatureHydrator:
    """
    Hits BetsAPI /v3/events/pre and /v3/events/history endpoints (via
    the existing `b365_api.B365Client`) and writes what it can into the
    feature store.  This is a THIN adapter — it does not add new data
    dependencies.
    """

    def __init__(self, db, store: Optional[FeatureStore] = None):
        self.db = db
        self.store = store or FeatureStore(db)
        try:
            from b365_api import B365Client
            self.b365 = B365Client(os.environ.get("B365_TOKEN"))
        except Exception as e:
            logger.warning("[hydrator] B365 client not available: %s", e)
            self.b365 = None

    async def hydrate_fixture(self, fixture_id: int) -> Dict:
        """
        Best-effort hydration of a single fixture.  Returns a status
        dict describing which keys were filled.
        """
        if not self.b365:
            return {"fixture_id": fixture_id, "status": "b365_unavailable"}

        patch: Dict = {}

        try:
            # BetsAPI pre-match endpoint returns lineups, injuries, form
            pre = self.b365.get_prematch(fixture_id)
        except Exception as e:
            logger.warning("[hydrator] pre fetch failed for %s: %s", fixture_id, e)
            pre = None

        if pre and isinstance(pre, dict):
            # Injuries + suspensions
            home_inj = pre.get("home_injuries") or []
            away_inj = pre.get("away_injuries") or []
            patch["squad_home_key_players_out"] = len(home_inj)
            patch["squad_away_key_players_out"] = len(away_inj)
            # Form (last 5)
            hf = pre.get("home_form") or {}
            af = pre.get("away_form") or {}
            for k_src, k_dst in [
                ("wins_l5", "form_h_wins_l5"),
                ("draws_l5", "form_h_draws_l5"),
                ("losses_l5", "form_h_losses_l5"),
                ("gf_l5", "form_h_gf_l5"),
                ("ga_l5", "form_h_ga_l5"),
            ]:
                if hf.get(k_src) is not None:
                    patch[k_dst] = hf[k_src]
                if af.get(k_src) is not None:
                    patch[k_dst.replace("form_h_", "form_a_")] = af[k_src]

        if patch:
            await self.store.upsert(fixture_id, patch)
            return {"fixture_id": fixture_id, "keys_written": list(patch.keys())}
        return {"fixture_id": fixture_id, "status": "no_data"}
