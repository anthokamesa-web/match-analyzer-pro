"""Ticket #288530 - end-to-end parlay-assembly check. NEVER places a bet.

Runs the real `run_betway_parlay` with action='verify_only' (stops before the
stake field / Place Bet) for two Double Chance legs in DIFFERENT leagues, and
prints what the slip actually holds.  Always clears the slip afterwards.

Usage: python tests/live_t288530_verify.py [cross|same]
"""
import asyncio, json, os, sys
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s", stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)
from motor.motor_asyncio import AsyncIOMotorClient
from security_utils import decrypt_pair
import betway_session
from betway_automation import run_betway_parlay, _launch, _clear_betslip

USER_ID = "256a8034-4f3c-4b3f-a9fe-e0e646d81456"
MODE = sys.argv[1] if len(sys.argv) > 1 else "cross"
if len(sys.argv) > 2 and sys.argv[2] == "sabotage":
    # Safety-net test: make the outcome click a silent no-op (like the old forced click that
    # missed) and confirm the bot aborts with slip_leg_missing instead of building a short slip.
    import betway_automation as _b
    async def _noop_click(loc):
        return "sabotaged_noop"
    _b._click_outcome_reliably = _noop_click

def leg(home, away, league, country):
    return {"home_team": home, "away_team": away, "league": league, "country": country,
            "market_label": "Double Chance", "pick": "1X", "odds": 1.3, "confidence": 90.0, "is_live": False}

LEGS = {
    "ht3":   [leg("Crystal Palace", "Newcastle", "Premier League", "England"),
              {"home_team": "Liverpool", "away_team": "Brighton", "league": "Premier League", "country": "England", "market_label": "HT BTTS", "pick": "No", "odds": 1.5, "confidence": 80.0, "is_live": False},
              leg("Manchester Utd", "Bournemouth", "Premier League", "England")],
    "skip3": [leg("Crystal Palace", "Newcastle", "Premier League", "England"),
              leg("Manchester Utd", "Bournemouth", "Premier League", "England"),
              leg("Zzyzx Rovers", "Qwerty Albion", "Premier League", "England")],
    "ops":   [{"home_team": "Operario-PR", "away_team": "Athletic Club", "league": "Serie B", "country": "Brazil", "market_label": "HT BTTS", "pick": "No", "odds": 1.5, "confidence": 80.9, "is_live": False}],
    "cross": [leg("Valencia", "Villarreal", "La Liga", "Spain"), leg("Napoli", "Roma", "Serie A", "Italy")],
    "same":  [leg("Arsenal", "Everton", "Premier League", "England"), leg("Coventry City", "Fulham", "Premier League", "England")],
}[MODE]

async def main():
    db = AsyncIOMotorClient(os.environ["MONGO_URL"])[os.environ["DB_NAME"]]
    acct = await db.betway_accounts.find_one({"user_id": USER_ID}, {"_id": 0})
    username, password = decrypt_pair(acct["enc_username"], acct["enc_password"])
    ap = await db.autopilot_config.find_one({"user_id": USER_ID}, {"_id": 0, "enabled": 1}) or {}
    print(f"[safety] autopilot.enabled={ap.get('enabled')} action=verify_only (no stake, no Place Bet)")
    try:
        res = await run_betway_parlay(username=username, password=password, stake=1.0,
                                      selections=LEGS, action="verify_only", require_all_legs=True,
                                      betway_url=acct.get("betway_url"))
    finally:
        try:
            st = betway_session.load_state(username) if betway_session.is_state_fresh(username) else None
            pw, br, page = await _launch(True, 0, storage_state=st)
            await page.goto("https://betway.com/g/en-ca/sports", wait_until="domcontentloaded", timeout=45000)
            await asyncio.sleep(4)
            n = await _clear_betslip(page)
            print(f"[cleanup] removed {n} pick(s) from the slip")
            await br.close(); await pw.stop()
        except Exception as e:
            print("[cleanup] error:", str(e)[:150])
    slim = {k: v for k, v in res.items() if k not in ("screenshot_b64", "dom_probe") and not k.endswith("_b64")}
    for p in slim.get("placed_selections") or []:
        p.pop("slip_screenshot_b64", None)
    print("\n=== RESULT ===")
    print(json.dumps({k: slim.get(k) for k in ("success", "stage", "message", "skip_reason")}, indent=1))
    print("pre_place_odds:", json.dumps(slim.get("pre_place_odds")))
    print("pre_place_slip_state:", json.dumps({k: (slim.get("pre_place_slip_state") or {}).get(k) for k in ("count", "kind", "selection_names", "combined_american")}))
    for p in slim.get("placed_selections") or []:
        print(" leg:", json.dumps({k: p.get(k) for k in ("home_team", "away_team", "clicked_outcome_name", "clicked_button_odds", "slip_count_after_click", "slip_names_after_click", "slip_kind_after_click", "slip_combined_american")}))
    print("skipped:", json.dumps([{k: s.get(k) for k in ('home_team', 'reason')} for s in slim.get("skipped_selections") or []]))

asyncio.run(main())
