"""Standalone verbose "verify_only" dry run for the X5 Rollover.

Usage::

    cd /app/backend && python3 tests/x5_verify_only.py --date 2026-10-24
    cd /app/backend && python3 tests/x5_verify_only.py --user-id <uid>
    cd /app/backend && python3 tests/x5_verify_only.py        # defaults to tomorrow UTC

Does the FULL pipeline except placing a bet:

1. Builds (or loads) the X5 snapshot for the date on the server via
   ``x5_list_builder.build_or_load_x5_snapshot`` — same output as
   ``buildX5Parlay`` on the Schedule page.
2. Classifies every leg into exactly ONE status:
       already_kicked_off | inside_lead_time |
       league_not_on_betway | name_not_found | priced
3. For every "priced" leg, derives the live decimal from Betway's
   running cumulative American odds on the slip.
4. Feeds the priced legs to ``pick_best_combination`` (max 5 legs,
   min 2, combined ≤ max_combined_odds).
5. Prints a tidy table + the chosen combination + its combined price.

Places NO bets.  verify_only exits before Betway's "Place Bet" button
is ever reached — the stake field is never touched.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

from x5_list_builder import build_or_load_x5_snapshot  # noqa: E402
from x5_rollover_engine import (  # noqa: E402
    MAX_COMBINED_ODDS,
    _pick_identity,
    pick_best_combination,
    picks_to_parlay_selections,
    sort_by_confidence_desc,
)


# ─── helpers ──────────────────────────────────────────────────────────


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


def _parse_ko(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        s = iso.replace("Z", "+00:00") if iso.endswith("Z") else iso
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _pick_fingerprint(obj: Dict[str, Any]) -> str:
    home = str(obj.get("home_team") or obj.get("home") or "").strip().lower()
    away = str(obj.get("away_team") or obj.get("away") or "").strip().lower()
    market = str(
        obj.get("market_label") or obj.get("market_type") or ""
    ).strip().lower()
    pick = str(obj.get("pick") or obj.get("prediction") or "").strip().lower()
    return f"{home}|{away}|{market}|{pick}"


async def _resolve_user(db, user_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """Return (user_id, uname, pwd, betway_url, cfg)."""
    from routes.auto_bet_routes import decrypt_pair  # type: ignore

    if user_id:
        acc = await db.betway_accounts.find_one({"user_id": user_id})
        if not acc:
            return None
        uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
        cfg = await db.x5_rollover_config.find_one(
            {"user_id": user_id}, {"_id": 0}
        ) or {}
        return {"user_id": user_id, "username": uname, "password": pwd,
                "betway_url": acc.get("betway_url"), "cfg": cfg}

    async for cfg in db.x5_rollover_config.find({}, {"_id": 0}):
        uid = cfg.get("user_id")
        acc = await db.betway_accounts.find_one({"user_id": uid})
        if not acc:
            continue
        try:
            uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
        except Exception:
            continue
        return {"user_id": uid, "username": uname, "password": pwd,
                "betway_url": acc.get("betway_url"), "cfg": cfg}
    return None


# ─── per-pick status classification ───────────────────────────────────

STATUS_ALREADY_KICKED = "already_kicked_off"
STATUS_INSIDE_LEAD = "inside_lead_time"
STATUS_NO_LEAGUE = "league_not_on_betway"
STATUS_NO_NAME = "name_not_found"
STATUS_HT_NOT_OFFERED = "ht_market_not_offered"
STATUS_PRICED = "priced"


def _reason_to_status(reason: Optional[str]) -> str:
    """Map a Betway skip-reason string to a verify-only status label.

    Only the LABEL changes — slip construction / placement logic in
    `betway_automation.py` is untouched (2026-10-24 user request).
    """
    r = (reason or "").strip().lower()
    if r.startswith("ht_subtab_not_found") or "1st half" in r:
        return STATUS_HT_NOT_OFFERED
    return STATUS_NO_NAME


def _classify_time(ko: Optional[datetime], now: datetime, lead_min: int) -> Optional[str]:
    if ko is None:
        return None
    if ko <= now:
        return STATUS_ALREADY_KICKED
    cutoff = now + timedelta(minutes=lead_min)
    if ko <= cutoff:
        return STATUS_INSIDE_LEAD
    return None


def _classify_league(league_name: Optional[str], country: Optional[str]) -> bool:
    try:
        from betway_league_filter import is_league_betway_eligible
    except Exception:
        return True  # assume eligible if filter missing
    try:
        return bool(is_league_betway_eligible(league_name, country))
    except Exception:
        return True


# ─── printer ──────────────────────────────────────────────────────────


def _fmt_row(idx: int, pick: Dict[str, Any], status: str,
             live_dec: Optional[float], note: str = "") -> str:
    home = (pick.get("home") or pick.get("home_team") or "")[:22]
    away = (pick.get("away") or pick.get("away_team") or "")[:22]
    market = (pick.get("market_type") or pick.get("market_label") or "")[:14]
    sel = (pick.get("prediction") or pick.get("pick") or "")[:18]
    conf = float(pick.get("confidence") or 0.0)
    ko = pick.get("kickoff_iso") or "?"
    pri = f"{live_dec:.4f}" if live_dec is not None else "—"
    return (
        f"  [{idx:>2}] {home:<22} vs {away:<22} | {market:<14} "
        f"→ {sel:<18} | conf={conf:>5.1f} | ko={ko:<25} "
        f"| {status:<22} | odds={pri}"
        + (f"  ({note})" if note else "")
    )


# ─── main entrypoint ──────────────────────────────────────────────────


async def run(args: argparse.Namespace) -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    # Default date: TOMORROW (UTC) per 2026-10-23 spec
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tomorrow_utc = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%d")
    date_iso = args.date or tomorrow_utc

    print("=" * 90)
    print(f"X5 Rollover — verbose verify_only dry run — date={date_iso} (today UTC = {today_utc})")
    print("=" * 90)

    # 1) Resolve user + cfg
    sel = await _resolve_user(db, args.user_id)
    if not sel:
        print("✗ no user has x5_rollover_config + Betway account linked — abort")
        return 1
    cfg = sel["cfg"] or {}
    kickoff_lead = int(cfg.get("kickoff_lead_min") or 60)
    max_odds = float(cfg.get("max_combined_odds") or MAX_COMBINED_ODDS)
    max_legs = int(cfg.get("max_legs") or 5)
    min_legs = max(2, int(cfg.get("min_legs") or 2))
    print(
        f"▶ user={sel['user_id'][:12]}…  betway_url={sel['betway_url']!r}  "
        f"kickoff_lead={kickoff_lead}min  max_combined={max_odds}  "
        f"legs=[{min_legs}..{max_legs}]"
    )

    # 2) Server-side build-or-load snapshot
    print(f"▶ Loading/building X5 snapshot for {date_iso} on the server…")
    try:
        snap = await build_or_load_x5_snapshot(db, date_iso)
    except Exception as e:
        print(f"✗ build_or_load_x5_snapshot failed: {e}")
        return 1
    picks = snap.get("picks") or []
    print(
        f"  source={snap['source']}  built_now={snap['built_now']}  "
        f"picks={len(picks)}  pool_size={snap.get('pool_size')}  "
        f"product={snap.get('product')}"
    )
    if not picks:
        print(f"✗ no picks in the snapshot for {date_iso}")
        return 1

    sorted_picks = sort_by_confidence_desc(picks)

    # 3) Classify picks on local info first (time + league)
    now = datetime.now(timezone.utc)
    pre_status: Dict[int, str] = {}  # idx → status
    probe_candidates: List[Tuple[int, Dict[str, Any]]] = []
    for i, p in enumerate(sorted_picks):
        ko = _parse_ko(p.get("kickoff_iso"))
        t_status = _classify_time(ko, now, kickoff_lead)
        if t_status:
            pre_status[i] = t_status
            continue
        league_ok = _classify_league(
            p.get("league_name"), p.get("league_country")
        )
        if not league_ok:
            pre_status[i] = STATUS_NO_LEAGUE
            continue
        probe_candidates.append((i, p))

    print(f"▶ Local classification: {len(probe_candidates)} candidate(s) to probe on Betway "
          f"out of {len(sorted_picks)} total.")
    for i, p in enumerate(sorted_picks):
        if i in pre_status:
            print(_fmt_row(i + 1, p, pre_status[i], None))

    # 4) Betway probe for candidates (verify_only, no stake, no place)
    live_odds_by_idx: Dict[int, float] = {}
    probe_statuses: Dict[int, str] = {}
    probe_notes: Dict[int, str] = {}
    if probe_candidates:
        selections = picks_to_parlay_selections([p for _, p in probe_candidates])
        print(f"▶ Probing Betway (verify_only) with {len(selections)} selection(s)…")

        from betway_automation import run_betway_parlay  # type: ignore

        try:
            probe = await asyncio.wait_for(
                run_betway_parlay(
                    username=sel["username"], password=sel["password"],
                    stake=1.0, selections=selections,
                    betway_url=sel["betway_url"],
                    action="verify_only",
                    require_all_legs=False,
                ),
                timeout=600,
            )
        except asyncio.TimeoutError:
            print("✗ Playwright timed out after 10 min — abort")
            return 1

        placed = probe.get("placed_selections") or []
        skipped = probe.get("skipped_selections") or []
        print(f"  probe stage={probe.get('stage')!r}  placed={len(placed)}  skipped={len(skipped)}")

        # Correlate placed back to probe_candidates (by fingerprint).
        fp_to_idx: Dict[str, int] = {}
        for idx, p in probe_candidates:
            fp_to_idx[_pick_fingerprint(p)] = idx

        running: Optional[float] = None
        for i, pl in enumerate(placed):
            american = pl.get("slip_combined_american")
            cumulative = _american_to_decimal(american)
            if cumulative is None:
                leg_dec = None
            else:
                if running is None or i == 0:
                    leg_dec = cumulative
                else:
                    leg_dec = cumulative / running if running > 0 else cumulative
                running = cumulative
            fp = _pick_fingerprint(pl)
            idx = fp_to_idx.get(fp)
            if idx is None:
                # Fallback match on home+away only
                h = str(pl.get("home_team") or "").strip().lower()
                a = str(pl.get("away_team") or "").strip().lower()
                for cand_idx, p in probe_candidates:
                    if (
                        str(p.get("home") or "").strip().lower() == h
                        and str(p.get("away") or "").strip().lower() == a
                    ):
                        idx = cand_idx
                        break
            if idx is None or leg_dec is None or leg_dec <= 1.0:
                continue
            probe_statuses[idx] = STATUS_PRICED
            live_odds_by_idx[idx] = float(leg_dec)

        for sk in skipped:
            fp = _pick_fingerprint(sk)
            idx = fp_to_idx.get(fp)
            if idx is None:
                h = str(sk.get("home_team") or "").strip().lower()
                a = str(sk.get("away_team") or "").strip().lower()
                for cand_idx, p in probe_candidates:
                    if (
                        str(p.get("home") or "").strip().lower() == h
                        and str(p.get("away") or "").strip().lower() == a
                    ):
                        idx = cand_idx
                        break
            if idx is None:
                continue
            reason = sk.get("reason") or ""
            probe_statuses[idx] = _reason_to_status(reason)
            probe_notes[idx] = reason[:80]

        # Any candidate that didn't come back placed OR skipped is also
        # treated as name_not_found (Betway didn't acknowledge it at all).
        for idx, _ in probe_candidates:
            if idx not in probe_statuses:
                probe_statuses[idx] = STATUS_NO_NAME
                probe_notes[idx] = "no slip ack"

    # 5) Build combined status table (ALL picks, in confidence order)
    print("")
    print("─── TABLE: today's X5 list — per-leg status ───")
    for i, p in enumerate(sorted_picks):
        if i in pre_status:
            continue  # already printed above
        status = probe_statuses.get(i, STATUS_NO_NAME)
        note = probe_notes.get(i, "")
        live = live_odds_by_idx.get(i)
        print(_fmt_row(i + 1, p, status, live, note))

    # 6) Combinator pick
    print("")
    priced_picks: List[Dict[str, Any]] = [
        sorted_picks[i] for i in sorted(live_odds_by_idx)
    ]
    live_odds_by_id: Dict[str, float] = {
        _pick_identity(sorted_picks[i]): v
        for i, v in live_odds_by_idx.items()
    }
    print(f"▶ Priced legs available: {len(priced_picks)}")

    best = pick_best_combination(
        priced_picks, live_odds_by_id,
        min_legs=min_legs, max_legs=max_legs, max_combined=max_odds,
    )

    print("")
    print("═" * 90)
    if not best:
        print(
            f"NO VIABLE COMBINATION (need {min_legs}..{max_legs} legs, "
            f"combined ≤ {max_odds}; priced legs: {len(priced_picks)})"
        )
        print("Day would NOT be marked done — scheduler will retry.")
    else:
        print(f"CHOSEN COMBINATION — {best['n_legs']} legs, combined ≤ {max_odds}")
        print(f"  combined_decimal = {best['combined_decimal']}")
        print(f"  total_confidence = {best['total_confidence']}")
        print("  legs:")
        for p in best["picks"]:
            live = live_odds_by_id.get(_pick_identity(p))
            print(
                f"    • {p.get('home')} vs {p.get('away')}  "
                f"| {p.get('market_type')} → {p.get('prediction')}  "
                f"| conf={float(p.get('confidence') or 0.0):.1f}  | live={live:.4f}"
            )
    print("═" * 90)
    print("── VERIFY ONLY — no stake entered, no bet placed. STOP. ──")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="X5 Rollover verbose verify_only dry run")
    ap.add_argument("--date", help="YYYY-MM-DD (UTC). Default: tomorrow UTC.")
    ap.add_argument("--user-id", dest="user_id", help="x5 config user_id to probe with")
    args = ap.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())
