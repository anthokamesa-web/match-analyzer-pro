"""Iter 242 — Autopilot parlay mode: $1 live test slip with 2 listed games.

With autopilot OFF (scheduler won't tick), this script:
  1) Loads today's /schedule/day payload for the authenticated user.
  2) Ranks candidates through the autopilot engine with the user's config.
  3) Picks the top 2 candidates from DIFFERENT matches via `select_top_n`.
  4) Builds a ParlayRequest, evaluates it through `parlay_engine.evaluate_parlay`.
  5) Fires run_betway_parlay(require_all_legs=True, stake=$1).
  6) Prints legs, combined odds, screenshot path.

Temporarily sets `auto_bet_config.enabled=True` for user so placement is
allowed, restores it to False at the end. `autopilot_config.enabled`
stays False — no scheduler tick fires in parallel.

Usage:
    python /app/backend/tests/live_iter242_autopilot_parlay.py
"""
import asyncio
import base64
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s: %(message)s",
    stream=sys.stdout,
    force=True,
)
logging.getLogger("playwright").setLevel(logging.WARNING)

from motor.motor_asyncio import AsyncIOMotorClient

from autopilot_engine import AutopilotConfig, rank_candidates, select_top_n
from auto_bet_engine import AutoBetConfig
from parlay_engine import (
    ParlayConfig,
    ParlayLeg,
    ParlayRequest,
    evaluate_parlay,
    to_betway_selections,
)
from schedule_routes import get_day_schedule
from security_utils import decrypt_pair
from betway_automation import run_betway_parlay

USER_ID = "256a8034-4f3c-4b3f-a9fe-e0e646d81456"
STAKE = 10.0
N_LEGS = 2
# Iter 246 — $1 verify-only run per user instruction. Between legs,
# use Betway's back arrow (not page.goto, not Escape). Stop with a
# screenshot before pressing Place Bet.
PLACE_BETS = False


async def main() -> None:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    # ── Load configs ──────────────────────────────────────
    ap_doc = await db.autopilot_config.find_one({"user_id": USER_ID}, {"_id": 0}) or {}
    ab_doc = await db.auto_bet_config.find_one({"user_id": USER_ID}, {"_id": 0}) or {}
    ap_cfg = AutopilotConfig.from_dict(ap_doc)
    ab_cfg = AutoBetConfig.from_dict(ab_doc)
    print(f"[cfg] autopilot.enabled={ap_cfg.enabled} parlay_mode={ap_cfg.parlay_mode_enabled} "
          f"legs={ap_cfg.parlay_legs} stake={ap_cfg.parlay_stake}")
    print(f"[cfg] auto_bet.enabled={ab_cfg.enabled}")

    # ── Load today's schedule and rank ────────────────────
    from datetime import datetime, timezone, timedelta
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    schedule = await get_day_schedule(db, today, engine="standard")
    payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()
    ranked = rank_candidates(payload, ap_cfg)
    print(f"[ranked] {len(ranked)} candidates from today's schedule")
    if len(ranked) < N_LEGS:
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
        print(f"[ranked] not enough today, falling back to {tomorrow}")
        schedule = await get_day_schedule(db, tomorrow, engine="standard")
        payload = schedule.model_dump() if hasattr(schedule, "model_dump") else schedule.dict()
        ranked = rank_candidates(payload, ap_cfg)
        print(f"[ranked] {len(ranked)} candidates from tomorrow's schedule")

    # Blacklist filter (mirrors run_tick)
    try:
        from betway_league_blacklist import all_blacklisted_leagues
        bl = await all_blacklisted_leagues(db)
        if bl:
            before = len(ranked)
            ranked = [c for c in ranked if (c.league or "").strip().lower() not in bl]
            print(f"[blacklist] filtered {before - len(ranked)} from {len(bl)} blacklisted leagues")
    except Exception as e:
        print(f"[blacklist] filter err: {e}")

    # ── Pick top 2 from DIFFERENT matches ─────────────────
    picks = select_top_n(ranked, set(), N_LEGS)
    if len(picks) < N_LEGS:
        print(f"NOT ENOUGH ELIGIBLE CANDIDATES ({len(picks)}/{N_LEGS}). Aborting.")
        return
    for i, c in enumerate(picks, 1):
        print(f"  leg {i}: {c.home_team} vs {c.away_team} | {c.league} | "
              f"{c.market_type} / {c.pick_label} | conf={c.confidence:.1f}% "
              f"odds~{c.estimated_odds:.2f}")

    # ── Build and evaluate parlay ──────────────────────────
    parlay_cfg = ParlayConfig(
        enabled=True, min_legs=N_LEGS, max_legs=N_LEGS,
        min_combined_odds=1.0001, max_combined_odds=100000.0,
        min_leg_confidence=ap_cfg.min_confidence, min_slip_confidence=0.0,
        max_stake_per_slip=max(STAKE, ap_cfg.max_stake, 1.0),
        allow_same_fixture_legs=False,
    )
    legs = [
        ParlayLeg(
            match_id=c.match_id, home_team=c.home_team, away_team=c.away_team,
            league=c.league, country=c.country,
            market_label=c.market_type, pick=c.pick_label,
            odds=c.estimated_odds, quantum_confidence=c.confidence,
            event_match_confidence=0.95, is_live=c.is_live,
        )
        for c in picks
    ]
    req = ParlayRequest(legs=legs, stake=STAKE, note="iter242 dry test slip")
    verdict = evaluate_parlay(req, parlay_cfg, ab_cfg, daily_slip_loss=0.0,
                              duplicate_slip_exists=False)
    print(f"[verdict] ok={verdict.ok} combined_odds={verdict.combined_odds} "
          f"slip_conf={verdict.slip_confidence_pct}% reasons={verdict.reasons}")
    if not verdict.ok:
        print("Parlay engine rejected the slip — stopping before placement.")
        return

    # ── Decrypt Betway creds ──────────────────────────────
    acct = await db.betway_accounts.find_one({"user_id": USER_ID}, {"_id": 0})
    if not acct:
        print("No Betway account on file — stopping.")
        return
    username, password = decrypt_pair(acct["enc_username"], acct["enc_password"])

    # ── Flip auto_bet.enabled on JUST for this run ────────
    await db.auto_bet_config.update_one({"user_id": USER_ID},
                                        {"$set": {"enabled": True}})
    try:
        selections = to_betway_selections(req)
        # Iter 244 — Dry run per user instruction. action='booking_code'
        # walks every leg (selects outcomes, verifies odds, builds the
        # slip) and generates Betway's shareable booking code INSTEAD
        # of pressing "Place Bet" — so we can observe which buttons
        # were clicked and the slip's combined odds without putting
        # any money at risk.
        chosen_action = "place" if PLACE_BETS else "verify_only"
        print(f"[placement] firing run_betway_parlay(action={chosen_action!r}, "
              f"require_all_legs=True, stake=${STAKE})")
        result = await asyncio.wait_for(
            run_betway_parlay(
                username=username, password=password, stake=STAKE,
                selections=selections, betway_url=acct.get("betway_url"),
                action=chosen_action, require_all_legs=True,
            ),
            timeout=300,
        )
    finally:
        await db.auto_bet_config.update_one({"user_id": USER_ID},
                                            {"$set": {"enabled": False}})
        print("[cleanup] auto_bet.enabled restored to False")

    # ── Report ────────────────────────────────────────────
    print("\n=== RESULT ===")
    print(f"success={result.get('success')} stage={result.get('stage')!r} "
          f"bet_id={result.get('bet_id')} booking_code={result.get('booking_code')}")
    print(f"message: {result.get('message')}")
    print(f"slip_odds: {result.get('slip_odds')}")
    pps = result.get("pre_place_slip_state")
    if pps:
        print(f"\n=== PRE-PLACE SLIP STATE ===")
        print(f"  mode:            {pps.get('mode')}")
        print(f"  slip count:      {pps.get('count')}")
        print(f"  selection names: {pps.get('selection_names')}")
        print(f"  raw text[:300]:  {(pps.get('raw_text') or '')[:300]!r}")
    ppo = result.get("pre_place_odds")
    if ppo:
        print(f"\n=== PRE-PLACE ODDS ===")
        print(f"  per-leg decimals:  {ppo.get('per_leg_decimal')}")
        print(f"  expected combined: {ppo.get('expected_combined_decimal')}")
        print(f"  slip combined:     {ppo.get('slip_combined_decimal')}")
        print(f"  diff pct:          {ppo.get('diff_pct')}")
    placed = result.get("placed_selections") or []
    if placed:
        print(f"\n=== PLACED LEGS ({len(placed)}) ===")
        for leg in placed:
            print(f"  [#{leg.get('idx')+1}] {leg.get('home_team')} vs "
                  f"{leg.get('away_team')} ({leg.get('league')}, "
                  f"{leg.get('country')!r})")
            print(f"      market       : {leg.get('market_label')!r}  "
                  f"pick: {leg.get('pick')!r}")
            print(f"      clicked label: {leg.get('clicked_outcome_label')!r} "
                  f"(position {leg.get('clicked_outcome_position')})")
            print(f"      Betway name  : {leg.get('clicked_outcome_name')!r}")
            print(f"      button odds  : {leg.get('clicked_button_text')!r}")
            print(f"      event_url    : {leg.get('event_url')}")
            print(f"      slip count   : {leg.get('slip_count_after_click')}")
            print(f"      slip mode    : {leg.get('slip_mode_after_click')}")
            print(f"      slip names   : {leg.get('slip_names_after_click')}")
            print(f"      slip diag    : {leg.get('slip_diag_after_click')}")
            raw = (leg.get('slip_raw_text') or '')
            if raw:
                print(f"      slip raw[:250]: {raw[:250]!r}")
            # Save per-leg screenshot
            b64_leg = leg.get("slip_screenshot_b64") or ""
            if b64_leg:
                shot_path = Path(f"/tmp/iter245_leg{leg.get('idx')+1}_slip.png")
                shot_path.write_bytes(base64.b64decode(b64_leg))
                print(f"      slip screenshot: {shot_path} ({shot_path.stat().st_size} bytes)")
    skipped = result.get("skipped_selections") or []
    if skipped:
        print(f"\nskipped legs ({len(skipped)}):")
        for s in skipped:
            print(f"  - home={s.get('home_team')!r} away={s.get('away_team')!r} "
                  f"market={s.get('market_label')!r} pick={s.get('pick')!r} "
                  f"reason={s.get('reason')!r}")

    # Save screenshot
    b64 = result.get("screenshot_b64") or ""
    if b64:
        out = Path("/tmp/iter242_autopilot_parlay.png")
        out.write_bytes(base64.b64decode(b64))
        print(f"screenshot saved to {out} ({out.stat().st_size} bytes)")

    print("\n=== LEG SUMMARY ===")
    print(f"total legs planned: {len(picks)}")
    print(f"combined odds (engine):  {verdict.combined_odds}")
    print(f"combined odds (betway):  {result.get('slip_odds')}")
    print(f"slip confidence:         {verdict.slip_confidence_pct}%")
    for i, c in enumerate(picks, 1):
        print(f"  {i}. {c.home_team} vs {c.away_team} ({c.league}): "
              f"{c.market_type} / {c.pick_label} @ ~{c.estimated_odds:.2f}")


if __name__ == "__main__":
    asyncio.run(main())
