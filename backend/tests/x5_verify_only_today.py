"""Standalone "verify_only" dry-run for today's X5 Rollover list.

PLACES NO BETS.  Logs into Betway, builds a Betway bet-slip containing
every pick from today's locked ``daily_picks_snapshots`` (type='x5'),
reads the LIVE combined American odds after each leg is added, derives
per-leg decimal odds, feeds the survivors through
``x5_rollover_engine.pick_best_combination`` and prints:

    * The games Betway could NOT list (dropped, not failed-day)
    * The games Betway could list with their LIVE decimal odds
    * The best in-memory combination ≤ 3.00 combined (max 5, min 2 legs)
      preferring more legs → higher total confidence → smaller combined
    * The resulting combined decimal price

Then STOPS.  Nothing is written to the ``x5_rollover_days`` collection
and no stake field is touched.

Usage::

    # Default: today's picks, first user with x5 config + Betway linked
    cd /app/backend && python3 tests/x5_verify_only_today.py

    # Explicit user:
    cd /app/backend && python3 tests/x5_verify_only_today.py <user_id>
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")

from motor.motor_asyncio import AsyncIOMotorClient  # noqa: E402

from x5_rollover_engine import (  # noqa: E402
    MAX_COMBINED_ODDS,
    MIN_KICKOFF_LEAD_MIN,
    _pick_identity,
    filter_kickoff_window,
    load_x5_snapshot_picks,
    pick_best_combination,
    picks_to_parlay_selections,
    sort_by_confidence_desc,
    today_utc_str,
)


def _american_to_decimal(raw: Optional[str]) -> Optional[float]:
    """Local copy of _american_to_decimal_str that also accepts plain
    decimal numbers Betway sometimes renders (e.g. ``1.40``).  Returns
    None when the value isn't parseable."""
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


def _pick_fingerprint(obj: Dict[str, Any]) -> str:
    """Match a placed_selection back to an input pick by (home, away,
    market_label, pick) — same shape used for both ends."""
    home = str(
        obj.get("home_team") or obj.get("home") or ""
    ).strip().lower()
    away = str(
        obj.get("away_team") or obj.get("away") or ""
    ).strip().lower()
    market = str(
        obj.get("market_label") or obj.get("market_type") or ""
    ).strip().lower()
    pick = str(obj.get("pick") or obj.get("prediction") or "").strip().lower()
    return f"{home}|{away}|{market}|{pick}"


async def _pick_user(db) -> Optional[Dict[str, Any]]:
    """Return the first (user_id, betway_url, username, password) tuple
    for a user who has BOTH an x5_rollover_config doc AND a linked
    Betway account."""
    from routes.auto_bet_routes import decrypt_pair  # type: ignore

    async for cfg in db.x5_rollover_config.find({}, {"_id": 0}):
        uid = cfg.get("user_id")
        if not uid:
            continue
        acc = await db.betway_accounts.find_one({"user_id": uid})
        if not acc:
            continue
        try:
            username, password = decrypt_pair(
                acc["enc_username"], acc["enc_password"]
            )
        except Exception as e:
            print(f"  (skip user {uid[:8]}: decrypt failed: {e})")
            continue
        return {
            "user_id": uid,
            "username": username,
            "password": password,
            "betway_url": acc.get("betway_url") or None,
            "cfg": cfg,
        }
    return None


async def run_verify_only(user_id: Optional[str] = None) -> int:
    client = AsyncIOMotorClient(os.environ["MONGO_URL"])
    db = client[os.environ["DB_NAME"]]

    date_str = today_utc_str()
    print("=" * 70)
    print(f"X5 Rollover — verify_only dry run — {date_str} UTC")
    print("=" * 70)

    # ── 1) Pick the user ────────────────────────────────────────
    if user_id:
        acc = await db.betway_accounts.find_one({"user_id": user_id})
        if not acc:
            print(f"✗ user {user_id} has no linked Betway account — abort")
            return 1
        from routes.auto_bet_routes import decrypt_pair  # type: ignore
        try:
            uname, pwd = decrypt_pair(acc["enc_username"], acc["enc_password"])
        except Exception as e:
            print(f"✗ decrypt_pair failed for user {user_id}: {e}")
            return 1
        cfg = await db.x5_rollover_config.find_one(
            {"user_id": user_id}, {"_id": 0}
        ) or {}
        selected = {
            "user_id": user_id,
            "username": uname,
            "password": pwd,
            "betway_url": acc.get("betway_url"),
            "cfg": cfg,
        }
    else:
        selected = await _pick_user(db)
        if not selected:
            print("✗ no user has both x5_rollover_config AND a Betway account")
            return 1
    print(f"▶ Using user {selected['user_id'][:12]}…  betway_url={selected['betway_url']!r}")

    cfg = selected["cfg"] or {}
    # verify_only never places a bet, so the usual kickoff-lead gate
    # (which exists to stop us from betting on a match about to start)
    # is relaxed to 0 here.  Betway itself will drop past matches
    # when they can't be found in the sportsbook, which is what we
    # want to surface in the dropped-games list.
    kickoff_lead = 0
    max_odds = float(cfg.get("max_combined_odds") or MAX_COMBINED_ODDS)
    max_legs = int(cfg.get("max_legs") or 5)
    min_legs = max(2, int(cfg.get("min_legs") or 2))

    # ── 2) Load today's x5 picks ────────────────────────────────
    # For a verify_only probe we SKIP the kickoff-lead filter — Betway
    # itself drops matches it no longer sells, and we want to surface
    # that in the "dropped games" list rather than hide them here.
    raw_picks = await load_x5_snapshot_picks(db, date_str)
    if not raw_picks:
        print(f"✗ no x5 snapshot locked for {date_str} — abort")
        return 1
    filtered = raw_picks  # verify_only: no kickoff filter
    print(f"▶ Picks: {len(raw_picks)} total (no kickoff-lead filter in verify_only)")
    if len(filtered) < min_legs:
        print(f"✗ only {len(filtered)} pick(s) remain, need ≥ {min_legs} — abort")
        return 1

    sorted_picks = sort_by_confidence_desc(filtered)
    print("")
    print("─── TODAY'S X5 LIST (sorted by confidence desc) ───")
    for i, p in enumerate(sorted_picks, 1):
        ko = p.get("kickoff_iso") or "?"
        print(
            f"  [{i:>2}] {p.get('home')} vs {p.get('away')}  "
            f"| {p.get('market_type')}  →  {p.get('prediction')}  "
            f"| conf={p.get('confidence'):>5.1f}  | ko={ko}"
        )
    print("")

    # ── 3) Probe Betway with ALL legs via verify_only ───────────
    selections = picks_to_parlay_selections(sorted_picks)
    print(f"▶ Probing Betway (verify_only, no stake, no place) — {len(selections)} selection(s)")
    print("   This may take 90–180s because every leg has to be clicked on Betway.")
    print("")

    from betway_automation import run_betway_parlay  # type: ignore

    try:
        probe = await asyncio.wait_for(
            run_betway_parlay(
                username=selected["username"],
                password=selected["password"],
                stake=1.0,  # verify_only never touches the stake field
                selections=selections,
                betway_url=selected["betway_url"],
                action="verify_only",
                require_all_legs=False,  # drop missing, don't abort
            ),
            timeout=420,
        )
    except asyncio.TimeoutError:
        print("✗ Playwright timed out after 7 min — abort")
        return 1

    print("─── Betway probe response ───")
    print(f"  success        = {probe.get('success')}")
    print(f"  stage          = {probe.get('stage')}")
    print(f"  message        = {probe.get('message')}")
    print(f"  placed_count   = {len(probe.get('placed_selections') or [])}")
    print(f"  skipped_count  = {len(probe.get('skipped_selections') or [])}")

    placed = probe.get("placed_selections") or []
    skipped = probe.get("skipped_selections") or []

    # ── 4) Report dropped games ─────────────────────────────────
    if skipped:
        print("")
        print("─── GAMES BETWAY DID NOT LIST (dropped, day NOT skipped) ───")
        for s in skipped:
            print(
                f"  ✗ {s.get('home_team')} vs {s.get('away_team')}  "
                f"| {s.get('market_label')} → {s.get('pick')}  "
                f"| reason={s.get('reason')!r}"
            )

    if len(placed) < min_legs:
        # Still show the live odds for the leg(s) that DID price so the
        # dry run output has concrete numbers.
        if placed:
            print("")
            print("─── LIVE PER-LEG DECIMAL ODDS (derived from Betway slip) ───")
            running: Optional[float] = None
            for i, pl in enumerate(placed):
                american = pl.get("slip_combined_american")
                cumulative = _american_to_decimal(american)
                if cumulative is None:
                    print(
                        f"  [{i+1:>2}] {pl.get('home_team')} vs {pl.get('away_team')} "
                        f"→ unparseable slip odds ({american!r})"
                    )
                    continue
                leg_dec = cumulative if running is None or i == 0 else (
                    cumulative / running if running > 0 else cumulative
                )
                running = cumulative
                print(
                    f"  [{i+1:>2}] {pl.get('home_team')} vs {pl.get('away_team')} "
                    f"| {pl.get('market_label')} → {pl.get('pick')}  "
                    f"| leg_dec={leg_dec:.4f}  (Am={american!r})"
                )
        print("")
        print(
            f"✗ only {len(placed)} leg(s) made it onto the slip "
            f"— need ≥ {min_legs}; nothing to combinate.  Day would be SKIPPED."
        )
        print("── VERIFY ONLY — no stake entered, no bet placed. STOP. ──")
        return 0

    # ── 5) Derive per-leg decimal odds from running combined American ──
    print("")
    print("─── LIVE PER-LEG DECIMAL ODDS (derived from Betway slip) ───")
    live_odds_by_id: Dict[str, float] = {}
    running: Optional[float] = None
    per_leg_decimals: List[Optional[float]] = []
    for i, pl in enumerate(placed):
        american = pl.get("slip_combined_american")
        cumulative = _american_to_decimal(american)
        if cumulative is None:
            print(
                f"  [{i+1:>2}] {pl.get('home_team')} vs {pl.get('away_team')} "
                f"→ unparseable slip odds ({american!r}) — skip from combinator"
            )
            per_leg_decimals.append(None)
            continue
        if running is None or i == 0:
            leg_dec = cumulative
        else:
            leg_dec = cumulative / running if running > 0 else None
        running = cumulative
        per_leg_decimals.append(leg_dec)
        print(
            f"  [{i+1:>2}] {pl.get('home_team')} vs {pl.get('away_team')} "
            f"| {pl.get('market_label')} → {pl.get('pick')}  "
            f"| leg_dec={leg_dec:.4f}  (cumulative Am={american!r} → {cumulative:.4f})"
        )
    print("")

    # ── 6) Correlate placed legs back to input picks ────────────
    by_fp: Dict[str, Dict[str, Any]] = {
        _pick_fingerprint(p): p for p in sorted_picks
    }
    usable_picks: List[Dict[str, Any]] = []
    for i, pl in enumerate(placed):
        leg_dec = per_leg_decimals[i]
        if leg_dec is None or leg_dec <= 1.0:
            continue
        fp = _pick_fingerprint(pl)
        pk = by_fp.get(fp)
        if pk is None:
            # Fallback: match on home+away only
            for p in sorted_picks:
                home = str(p.get("home") or "").strip().lower()
                away = str(p.get("away") or "").strip().lower()
                if home == str(pl.get("home_team") or "").strip().lower() and \
                   away == str(pl.get("away_team") or "").strip().lower():
                    pk = p
                    break
        if pk is None:
            print(f"  ⚠ could not match slip leg #{i+1} back to any input pick: fp={fp!r}")
            continue
        live_odds_by_id[_pick_identity(pk)] = float(leg_dec)
        usable_picks.append(pk)

    print(f"▶ usable picks (survived + priced): {len(usable_picks)} / {len(sorted_picks)}")
    print("")

    # ── 7) Combinator pick ──────────────────────────────────────
    best = pick_best_combination(
        usable_picks,
        live_odds_by_id,
        min_legs=min_legs,
        max_legs=max_legs,
        max_combined=max_odds,
    )
    if not best:
        print(
            f"✗ no subset of size {min_legs}..{max_legs} fits under {max_odds} "
            f"combined — day would be skipped."
        )
        return 0

    print("═" * 70)
    print(f"BEST COMBINATION (max {max_legs}, min {min_legs}, combined ≤ {max_odds})")
    print("═" * 70)
    print(f"  n_legs           = {best['n_legs']}")
    print(f"  combined_decimal = {best['combined_decimal']}")
    print(f"  total_confidence = {best['total_confidence']}")
    print("  legs:")
    for p in best["picks"]:
        live = live_odds_by_id.get(_pick_identity(p))
        print(
            f"    • {p.get('home')} vs {p.get('away')}  "
            f"| {p.get('market_type')} → {p.get('prediction')}  "
            f"| conf={p.get('confidence'):.1f}  | live={live:.4f}"
        )
    print("")
    print("── VERIFY ONLY — no stake entered, no bet placed. STOP. ──")
    return 0


def main() -> int:
    uid = sys.argv[1] if len(sys.argv) >= 2 else None
    return asyncio.run(run_verify_only(uid))


if __name__ == "__main__":
    sys.exit(main())
