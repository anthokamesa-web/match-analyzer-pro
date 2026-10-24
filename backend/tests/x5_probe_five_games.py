"""Verify-only probe for the 5 games that failed on 2026-10-24.

For every game:
  * Looks up the pick in the x5 snapshot (date 2026-10-24).
  * Calls run_betway_parlay(probe_only=True, action="verify_only") to
    reach the event page, enumerate sections, record the initial
    aria-expanded state of each section, and check whether a `1st Half`
    sub-tab is present inside the section that owns the pick.
  * Calls run_betway_parlay(action="verify_only") to actually exercise
    the slip-build / HT-subtab-click path and read the slip price.
  * Prints one row per game with: event_loaded | sections | has_ht_tab |
    section_state | skip_reason | priced_odds.

NO BETS PLACED.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402
load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

DATE = "2026-10-24"

# (home_substr, away_substr) — case-insensitive substring match
TARGETS = [
    ("cf montreal",      "nashville sc"),
    ("partick",          "stenhousemuir"),
    ("quilmes",          "san martin"),      # San Martin Tucuman
    ("deportivo madryn", "san telmo"),
    ("hnk gorica",       "lokomotiva"),      # NK Lokomotiva Zagreb
]

# Which section header a given market_type lives under on Betway.
MARKET_SECTION = {
    "double chance":  "Double Chance",
    "ht btts":        "Both Teams To Score",
    "ht o/u 0.5":     "Total Goals",
    "ht o/u 1.5":     "Total Goals",
    "ht o/u 2.5":     "Total Goals",
}


def _owning_section(market_type: Optional[str]) -> Optional[str]:
    if not market_type:
        return None
    return MARKET_SECTION.get(market_type.strip().lower())


def _american_to_decimal(raw: Optional[str]) -> Optional[float]:
    try:
        t = (raw or "").replace(",", "").replace("−", "-").strip()
        if not t:
            return None
        t = t.split()[-1]
        if t.startswith("+"):
            return 1.0 + int(t[1:]) / 100.0
        if t.startswith("-"):
            n = int(t[1:])
            return 1.0 + 100.0 / n if n > 0 else None
        v = float(t)
        return v if v > 1.0 else None
    except Exception:
        return None


async def _resolve_user(db, user_id: Optional[str]) -> Optional[Dict[str, Any]]:
    from routes.auto_bet_routes import decrypt_pair  # type: ignore
    async for cfg in db.x5_rollover_config.find({}, {"_id": 0}):
        uid = cfg.get("user_id")
        if user_id and uid != user_id:
            continue
        acc = await db.betway_accounts.find_one({"user_id": uid})
        if not acc or not acc.get("betway_url"):
            continue
        try:
            uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
        except Exception:
            continue
        return {"user_id": uid, "username": uname, "password": pwd,
                "betway_url": acc.get("betway_url")}
    return None


async def _load_picks(db, date_iso: str) -> List[Dict[str, Any]]:
    snap = await db.daily_picks_snapshots.find_one(
        {"date": date_iso, "type": "x5"}, {"_id": 0, "picks": 1}
    )
    return (snap or {}).get("picks") or []


def _match_pick(picks: List[Dict[str, Any]], home_sub: str, away_sub: str
                ) -> Optional[Dict[str, Any]]:
    hs, as_ = home_sub.lower(), away_sub.lower()
    for p in picks:
        h = (p.get("home") or "").lower()
        a = (p.get("away") or "").lower()
        if hs in h and as_ in a:
            return p
    return None


def _selection(pick: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "match_id": str(pick.get("match_id") or ""),
        "home_team": pick.get("home") or "",
        "away_team": pick.get("away") or "",
        "league": pick.get("league_name"),
        "country": pick.get("league_country"),
        "kickoff_iso": pick.get("kickoff_iso"),
        "market_label": pick.get("market_type") or "",
        "pick": pick.get("prediction") or "",
        "odds": 1.01,
        "confidence": float(pick.get("confidence") or 0.0),
        "is_live": False,
    }


async def _run_one(sel: Dict[str, Any], pick: Dict[str, Any],
                   betway_url: str) -> Dict[str, Any]:
    """Return a row dict describing one game's verify_only probe."""
    from betway_automation import run_betway_parlay  # type: ignore

    row: Dict[str, Any] = {
        "home": pick.get("home"),
        "away": pick.get("away"),
        "market": pick.get("market_type"),
        "prediction": pick.get("prediction"),
        "league": pick.get("league_name"),
        "country": pick.get("league_country"),
        "event_loaded": False,
        "sections_found": [],
        "has_ht_tab_in_section": None,  # True/False/"n/a"
        "section_state_initial": None,  # "open"/"closed"/"n/a"
        "skip_reason": None,
        "priced_odds": None,
    }
    selection = _selection(pick)
    owning = _owning_section(pick.get("market_type"))

    # Phase A: probe_only — reach event page and read sections.
    try:
        probe_res = await asyncio.wait_for(
            run_betway_parlay(
                username=sel["username"], password=sel["password"],
                stake=1.0, selections=[selection],
                betway_url=betway_url,
                action="verify_only",
                probe_only=True,
            ),
            timeout=360,
        )
    except asyncio.TimeoutError:
        row["skip_reason"] = "probe_timeout"
        return row

    probe = probe_res.get("probe") or {}
    event_url = probe.get("event_url")
    sections = probe.get("sections") or []
    initial = probe.get("sections_initial") or []
    row["event_loaded"] = bool(event_url and "/sports/event/" in event_url)
    row["sections_found"] = [s.get("header") for s in sections]

    if not row["event_loaded"]:
        # Probe never reached event page — read the skip reason.
        skipped = probe_res.get("skipped_selections") or []
        if skipped:
            row["skip_reason"] = skipped[0].get("reason")
        else:
            row["skip_reason"] = probe_res.get("message") or probe_res.get("stage")
        row["has_ht_tab_in_section"] = "n/a"
        row["section_state_initial"] = "n/a"
        return row

    # Does the owning section carry a 1st Half tab?
    if owning:
        hit = next((s for s in sections if (s.get("header") or "").strip().lower()
                    == owning.lower()), None)
        row["has_ht_tab_in_section"] = (
            bool(hit.get("has_first_half_tab")) if hit else False
        )
        hit0 = next((s for s in initial if (s.get("header") or "").strip().lower()
                     == owning.lower()), None)
        if hit0:
            aria = hit0.get("aria_expanded")
            if aria == "true":
                row["section_state_initial"] = "open"
            elif aria == "false":
                row["section_state_initial"] = "closed"
            elif aria is None and hit0.get("tab_visible"):
                row["section_state_initial"] = "open (no aria)"
            elif aria is None:
                row["section_state_initial"] = "closed (no aria)"
            else:
                row["section_state_initial"] = str(aria)
        else:
            row["section_state_initial"] = "section_absent"
    else:
        row["has_ht_tab_in_section"] = "n/a (non-HT)"
        row["section_state_initial"] = "n/a"

    # Phase B: verify_only — actually exercise the slip path.
    try:
        v_res = await asyncio.wait_for(
            run_betway_parlay(
                username=sel["username"], password=sel["password"],
                stake=1.0, selections=[selection],
                betway_url=betway_url,
                action="verify_only",
                require_all_legs=False,
            ),
            timeout=360,
        )
    except asyncio.TimeoutError:
        row["skip_reason"] = "verify_timeout"
        return row

    placed = v_res.get("placed_selections") or []
    skipped = v_res.get("skipped_selections") or []
    if placed:
        p0 = placed[0]
        dec = _american_to_decimal(p0.get("slip_combined_american"))
        row["priced_odds"] = dec
        row["skip_reason"] = None
    elif skipped:
        row["skip_reason"] = skipped[0].get("reason")
    else:
        row["skip_reason"] = v_res.get("message") or v_res.get("stage")
    return row


def _fmt_table(rows: List[Dict[str, Any]]) -> str:
    out: List[str] = []
    sep = "─" * 170
    out.append(sep)
    out.append(
        f"  {'#':<2} {'Game':<38} {'Market/Pick':<26} "
        f"{'Loaded':<6} {'Sect?':<7} {'HT tab':<10} "
        f"{'State':<16} {'Price':<8} {'Skip reason':<40}"
    )
    out.append(sep)
    for i, r in enumerate(rows, 1):
        game = f"{(r.get('home') or '')[:17]} vs {(r.get('away') or '')[:17]}"
        mkt  = f"{(r.get('market') or '')[:12]}→{(r.get('prediction') or '')[:12]}"
        loaded = "Y" if r.get("event_loaded") else "N"
        sects = len(r.get("sections_found") or [])
        ht = r.get("has_ht_tab_in_section")
        ht_s = ("—" if ht is None else "Y" if ht is True else "N" if ht is False else str(ht))[:10]
        state = str(r.get("section_state_initial") or "—")[:16]
        price = f"{r['priced_odds']:.4f}" if r.get("priced_odds") else "—"
        skip = (r.get("skip_reason") or "")[:40]
        out.append(
            f"  {i:<2} {game:<38} {mkt:<26} "
            f"{loaded:<6} {sects:<7} {ht_s:<10} "
            f"{state:<16} {price:<8} {skip:<40}"
        )
    out.append(sep)
    return "\n".join(out)


async def run(args: argparse.Namespace) -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    sel = await _resolve_user(db, args.user_id)
    if not sel:
        print("✗ no suitable user")
        return 1
    print(f"▶ user={sel['user_id'][:12]}…  betway_url={sel['betway_url']!r}  date={DATE}")

    picks = await _load_picks(db, DATE)
    print(f"▶ snapshot picks loaded: {len(picks)}")

    rows: List[Dict[str, Any]] = []
    for home_sub, away_sub in TARGETS:
        pick = _match_pick(picks, home_sub, away_sub)
        if not pick:
            rows.append({
                "home": home_sub.title(), "away": away_sub.title(),
                "market": "?", "prediction": "?",
                "event_loaded": False, "sections_found": [],
                "has_ht_tab_in_section": "n/a",
                "section_state_initial": "n/a",
                "skip_reason": "pick_not_in_snapshot",
                "priced_odds": None,
            })
            continue
        print(
            f"\n▶ Probing: {pick.get('home')} vs {pick.get('away')} "
            f"({pick.get('market_type')} → {pick.get('prediction')})…"
        )
        try:
            row = await _run_one(sel, pick, sel["betway_url"])
        except Exception as e:
            row = {
                "home": pick.get("home"), "away": pick.get("away"),
                "market": pick.get("market_type"),
                "prediction": pick.get("prediction"),
                "event_loaded": False, "sections_found": [],
                "has_ht_tab_in_section": "n/a",
                "section_state_initial": "n/a",
                "skip_reason": f"crash: {e}",
                "priced_odds": None,
            }
        rows.append(row)
        s = len(row.get("sections_found") or [])
        print(f"  → loaded={row.get('event_loaded')} sections={s} "
              f"ht_tab={row.get('has_ht_tab_in_section')} "
              f"state={row.get('section_state_initial')} "
              f"price={row.get('priced_odds')} "
              f"skip={row.get('skip_reason')}")

    print("")
    print(_fmt_table(rows))
    print("── verify_only complete — no bet placed. STOP. ──")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--user-id", dest="user_id",
                    help="x5 config user_id with Betway account")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
