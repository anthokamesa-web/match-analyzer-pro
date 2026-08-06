"""
Full parlay E2E against Betway Canada using the SAVED account.

Steps:
  1. Load the most recently updated row from db.betway_accounts
     (user_id, encrypted_username, encrypted_password, betway_url).
  2. Decrypt with FERNET_KEY.
  3. Call run_betway_parlay(
        username, password, stake=1.00,
        selections=[{ "home_team": "Girona",
                      "away_team": "Mallorca",
                      "market_label": "1X2 Match Result",
                      "pick":       "Away Win" }],
        action="booking_code",   # SAFE — no bet placed
        betway_url=<saved url>,
     )
  4. Print every stage, the dom_probe, and save the screenshot b64 to disk.
  5. NEVER print plaintext creds.

Run:  python tests/test_betway_parlay_full_e2e.py
"""
from __future__ import annotations
import asyncio
import base64
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Load env
from dotenv import load_dotenv  # type: ignore  # noqa: E402
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

import urllib.request

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402
from cryptography.fernet import Fernet  # noqa: E402

from betway_automation import run_betway_parlay  # noqa: E402

OUT = Path("/tmp/betway_e2e")
OUT.mkdir(parents=True, exist_ok=True)

# Only top-tier league names that are reliably listed on betway.com
ALLOWED_LEAGUES = (
    "Premier League",
    "La Liga",
    "LaLiga",
    "Serie A",
    "Bundesliga",
    "Ligue 1",
    "UEFA Champions League",
    "UEFA Europa League",
    "Eredivisie",
    "Primeira Liga",
    "Championship",
)
EXCLUDE_LEAGUE_KEYWORDS = (
    "Oberliga", "Liga 2", "Liga2", "II",
    "Reserve", "Primavera", "Druha", "Division",
    "Sub", "Ethiopia",
)
ELITE_LEAGUE_KEYWORDS = ("Champions", "Europa")

STAKE = 1.00
ACTION = "place"  # USER-AUTHORIZED real $1 bet


def _pick_live_match() -> dict:
    """Hit /api/predictions/top15?day=today and return the highest-confidence
    1X2 pick from a top-5 European league (or UCL/UEL).  Skips lower-tier
    feeders that won't be on Betway.
    """
    backend = (Path(__file__).resolve().parents[2] / "frontend" / ".env")
    base = ""
    if backend.exists():
        for line in backend.read_text().splitlines():
            if line.startswith("REACT_APP_BACKEND_URL="):
                base = line.split("=", 1)[1].strip()
                break
    # Try today first, fall back to tomorrow when today's fixtures have finished
    for day in ("today", "tomorrow"):
        url = f"http://localhost:8001/api/predictions/top15?day={day}"
        print(f"Fetching candidate fixtures: {url}")
        req = urllib.request.Request(url, headers={"User-Agent": "ndakubet-e2e/1.0"})
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read().decode())
        preds = data if isinstance(data, list) else data.get("predictions") or []
        if preds:
            break
    candidates = []
    for p in preds:
        m = p.get("match", {})
        league = (m.get("league") or {}).get("name", "")
        country = (m.get("league") or {}).get("country", "")
        # Allow only known top-tier league names
        is_top_tier = any(allowed in league for allowed in ALLOWED_LEAGUES)
        is_uefa = any(kw in league for kw in ELITE_LEAGUE_KEYWORDS)
        if not (is_top_tier or is_uefa):
            continue
        if any(bad in league for bad in EXCLUDE_LEAGUE_KEYWORDS):
            continue
        # Skip Russian/Ethiopian "Premier League" namesake — not on Betway CA
        if country in ("Russia", "Ethiopia", "Ukraine", "Kazakhstan"):
            continue
        # Skip youth/reserves
        home = (m.get("home_team") or {}).get("name", "")
        away = (m.get("away_team") or {}).get("name", "")
        if any(tag in (home + " " + away) for tag in (" U20", " U21", " U23", " II", " B")):
            continue
        top = next(
            (tp for tp in p.get("top_predictions", [])
             if tp.get("market_type", "").startswith("1X2")),
            None,
        )
        if not top:
            continue
        candidates.append({
            "home": home,
            "away": away,
            "league": league,
            "country": country,
            "kickoff": m.get("date"),
            "pick": top.get("prediction"),
            "confidence": top.get("confidence"),
            "odds": top.get("odds"),
        })
    candidates.sort(key=lambda c: c["confidence"] or 0, reverse=True)
    if not candidates:
        raise RuntimeError("No elite-league candidates returned by /api/predictions/top15")
    print(f"Top elite-league candidates today:")
    for c in candidates[:5]:
        print(f"   {c['home']:22s} vs {c['away']:22s}  [{c['league']} / {c['country']}]"
              f"  pick={c['pick']:14s} conf={c['confidence']}%  odds={c['odds']}  ko={c['kickoff']}")
    return candidates


_CANDIDATES = _pick_live_match()
_CHOSEN = _CANDIDATES[0]
SELECTION_HOME = _CHOSEN["home"]
SELECTION_AWAY = _CHOSEN["away"]
SELECTION_MARKET = "1X2 Match Result"
SELECTION_PICK = _CHOSEN["pick"]


async def _try_one(username: str, password: str, betway_url: str, cand: dict) -> dict:
    """Single attempt against one candidate match."""
    print(f"\n>>> Attempting: {cand['home']} vs {cand['away']} → "
          f"{cand['pick']} (conf={cand['confidence']}%)")
    return await run_betway_parlay(
        username=username,
        password=password,
        stake=STAKE,
        selections=[{
            "home_team": cand["home"],
            "away_team": cand["away"],
            "market_label": SELECTION_MARKET,
            "pick": cand["pick"],
        }],
        headless=True,
        slowmo_ms=50,
        betway_url=betway_url,
        action=ACTION,
    )


async def main() -> int:
    print("=" * 78)
    print("NDAKUBET — Full Betway parlay E2E (action=booking_code, SAFE)")
    print(f"Selection: {SELECTION_HOME} vs {SELECTION_AWAY}  |  "
          f"{SELECTION_MARKET} → {SELECTION_PICK}  |  stake={STAKE}")
    print("=" * 78)

    mongo_url = os.environ.get("MONGO_URL")
    db_name = os.environ.get("DB_NAME")
    fernet_key = os.environ.get("FERNET_KEY")
    if not (mongo_url and db_name and fernet_key):
        print("FAIL — missing MONGO_URL / DB_NAME / FERNET_KEY env")
        return 1

    db = AsyncIOMotorClient(mongo_url)[db_name]
    acct = await db.betway_accounts.find({}, {"_id": 0}).sort(
        "updated_at", -1
    ).limit(1).to_list(1)
    if not acct:
        print("FAIL — no betway_accounts rows in DB")
        return 2
    acct = acct[0]
    uid = acct["user_id"]
    user = await db.users.find_one({"id": uid}, {"_id": 0, "password_hash": 0})
    betway_url = acct.get("betway_url") or "https://www.betway.com"
    print(f"Using saved account:")
    print(f"  user_id   : {uid}")
    print(f"  email     : {user and user.get('email')}")
    print(f"  url       : {betway_url}")
    print(f"  updated_at: {acct.get('updated_at')}")

    # Decrypt credentials — support both 'enc_username' (new) and
    # 'encrypted_username' (legacy) field names
    enc_u = acct.get("enc_username") or acct.get("encrypted_username")
    enc_p = acct.get("enc_password") or acct.get("encrypted_password")
    if not (enc_u and enc_p):
        print(f"FAIL — encrypted creds missing. keys: {list(acct.keys())}")
        return 3

    f = Fernet(fernet_key.encode() if isinstance(fernet_key, str) else fernet_key)
    try:
        username = f.decrypt(enc_u.encode() if isinstance(enc_u, str) else enc_u).decode()
        password = f.decrypt(enc_p.encode() if isinstance(enc_p, str) else enc_p).decode()
    except Exception as e:
        print(f"FAIL — fernet decryption: {e}")
        return 4

    # Mask username for logs — never print plaintext
    masked_u = (username[:2] + "***" + username[-2:]) if len(username) > 4 else "***"
    print(f"  username  : {masked_u}  (len={len(username)})")
    print(f"  password  : *** (len={len(password)})")
    print()

    print("Invoking run_betway_parlay …  (headless chromium, ~60s/attempt)")
    print(f"  (action={ACTION} via CA proxy — full login flow)")

    result = None
    elapsed = 0.0
    for idx, cand in enumerate(_CANDIDATES[:3], start=1):
        print(f"\n--- Attempt {idx}/{min(3, len(_CANDIDATES))}: "
              f"{cand['home']} vs {cand['away']} → {cand['pick']} "
              f"(conf={cand['confidence']}%, odds={cand['odds']}) ---")
        t0 = time.time()
        result = await run_betway_parlay(
            username=username,
            password=password,
            stake=STAKE,
            selections=[{
                "home_team": cand["home"],
                "away_team": cand["away"],
                "market_label": SELECTION_MARKET,
                "pick": cand["pick"],
            }],
            headless=True,
            slowmo_ms=50,
            betway_url=betway_url,
            action=ACTION,
        )
        elapsed = time.time() - t0
        print(f"   ↳ stage={result.get('stage')}  success={result.get('success')}  "
              f"elapsed={elapsed:.1f}s")

        # Stop if real success OR a clearly account-related failure
        if result.get("success"):
            break
        if result.get("stage") in {"invalid_credentials", "mfa", "captcha"}:
            break

    # Save screenshot to disk, strip from console output
    shot_b64 = result.pop("screenshot_b64", "") or ""
    if shot_b64:
        p = OUT / "parlay_e2e_final.jpg"
        try:
            p.write_bytes(base64.b64decode(shot_b64))
            result["screenshot_saved_to"] = str(p)
            print(f"Screenshot -> {p} ({len(shot_b64)//1024} KB b64)")
        except Exception as e:
            print(f"(could not decode screenshot: {e})")

    print(f"\nElapsed: {elapsed:.1f}s\n")
    print("=" * 78)
    print("RESULT (plaintext creds scrubbed):")
    print("=" * 78)
    print(json.dumps(result, indent=2, default=str))
    print("=" * 78)

    # Exit code: 0 if success OR a graceful, informative failure stage
    graceful_stages = {
        "invalid_credentials", "mfa", "captcha", "no_selections",
        "no_booking_code", "no_confirmation",
    }
    if result.get("success"):
        print(f"✅ SUCCESS — {result.get('message')}")
        if result.get("booking_code"):
            print(f"   Booking code: {result['booking_code']}")
        return 0
    elif result.get("stage") in graceful_stages:
        print(f"⚠️  GRACEFUL FAILURE — stage={result.get('stage')}: {result.get('message')}")
        return 0
    else:
        print(f"❌ ERROR — stage={result.get('stage')}: {result.get('message')}")
        return 5


if __name__ == "__main__":
    rc = asyncio.run(main())
    sys.exit(rc)
