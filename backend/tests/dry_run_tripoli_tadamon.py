"""Iter 241 — Dry run for Tripoli SC vs Tadamon Sour (Lebanese Premier League).

With autopilot OFF, this script walks the exact navigation that
`betway_automation._place_single_bet` performs for this pick. It never
clicks an outcome, never fills a stake, never submits a bet.

Reports which step was reached:
    1. league_map_hit         — hardcoded `_COUNTRY_LEAGUE_URL_MAP['lebanon']`
                                 resolved. League page loaded.
    2. match_located_on_page  — JS event-finder clicked a card whose text
                                 contains BOTH teams; event URL printed.
    3. country_menu_fallback  — forced test of the new Soccer A-Z menu
                                 nav (STEP 0c) to prove it also works
                                 when the hardcoded map is bypassed.

Usage:
    python /app/backend/tests/dry_run_tripoli_tadamon.py
"""
import asyncio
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

from betway_automation import (
    _launch,
    _scrub_overlays,
    _league_url_path,
    _navigate_via_country_menu,
    _normalize_team,
)

TARGET_URL = "https://betway.com/g/en-ca"
LEAGUE = "Premier League"
COUNTRY = "Lebanon"
HOME = "Tripoli SC"
AWAY = "Tadamon Sour"


async def _find_match_on_page(page, team_a: str, team_b: str):
    """Mirror of the main-flow JS card finder, scoped to the current page."""

    def _side(t: str):
        n = _normalize_team(t)
        toks = [tok for tok in n.split() if len(tok) >= 4]
        return {"full": n, "alts": [n], "tokens": toks}

    sides = [_side(HOME), _side(AWAY)]
    return await page.evaluate(
        r"""(sides) => {
            const norm = (s) => (s || '')
                .normalize('NFKD')
                .replace(/[\u0300-\u036f]/g, '')
                .toLowerCase()
                .replace(/[^a-z0-9]+/g, ' ');
            const sideScore = (side, txt) => {
                for (const a of side.alts) {
                    if (a && txt.includes(a)) return 3;
                }
                for (const t of side.tokens) {
                    if (t && txt.includes(t)) return 1;
                }
                return 0;
            };
            const links = Array.from(document.querySelectorAll("a[href*='/event/']"));
            let best = {score: 0, href: null};
            for (const a of links) {
                let p = a;
                for (let i = 0; i < 6; i++) {
                    p = p.parentElement;
                    if (!p) break;
                    const raw = (p.innerText || '').slice(0, 500);
                    if (raw.length < 10) continue;
                    const txt = norm(raw);
                    const scores = sides.map(s => sideScore(s, txt));
                    if (scores.every(s => s > 0)) {
                        const total = scores.reduce((a,b) => a+b, 0);
                        if (total > best.score) {
                            best = {score: total, href: a.getAttribute('href')};
                        }
                        break;
                    }
                }
            }
            if (best.href) return best.href;
            const cards = document.querySelectorAll('[class*="eventBaseCard"]');
            for (const c of cards) {
                const raw = (c.innerText || '').slice(0, 500);
                const txt = norm(raw);
                const scores = sides.map(s => sideScore(s, txt));
                if (scores.every(s => s > 0)) {
                    const a = c.querySelector("a[href*='/event/']");
                    if (a) return a.getAttribute('href');
                    return '__CARD_WITHOUT_LINK__';
                }
            }
            return null;
        }""",
        sides,
    )


async def main() -> None:
    print(f"=== DRY RUN: {HOME} vs {AWAY} | country={COUNTRY!r} league={LEAGUE!r}")

    # --- Pre-flight: confirm map resolution.
    mapped = _league_url_path(LEAGUE, COUNTRY)
    print(f"[preflight] _league_url_path -> {mapped!r}")
    if not mapped:
        print("STEP REACHED: country_menu_only (map miss — would use STEP 0c)")

    pw, browser, page = await _launch(True, 30)
    step_reached = "none"
    try:
        # ============================================================
        # Path A — hardcoded map (the normal production path post-fix).
        # ============================================================
        if mapped:
            league_full_url = f"{TARGET_URL.rstrip('/')}{mapped}"
            print(f"\n[Path A] Opening hardcoded league URL: {league_full_url}")
            resp = await page.goto(
                league_full_url, wait_until="domcontentloaded", timeout=25000
            )
            await asyncio.sleep(1.8)
            await _scrub_overlays(page)
            status = resp.status if resp else 0
            print(f"[Path A] HTTP status: {status}  final URL: {page.url}")
            if status in (404, 410):
                print("STEP REACHED: league_map_404")
            else:
                step_reached = "league_map_hit"
                print(f"STEP REACHED: {step_reached}")
                for _ in range(6):
                    try:
                        await page.evaluate("window.scrollBy(0, 1200)")
                    except Exception:
                        pass
                    await asyncio.sleep(0.3)
                href = await _find_match_on_page(page, HOME, AWAY)
                print(f"[Path A] JS finder href: {href!r}")
                if href and href != "__CARD_WITHOUT_LINK__":
                    step_reached = "match_located_on_page"
                    print(f"STEP REACHED: {step_reached}  event_href={href}")
                else:
                    step_reached = "match_not_found"
                    print(f"STEP REACHED: {step_reached}")

        # ============================================================
        # Path B — force the new STEP 0c country-menu fallback so we
        # also exercise the new code path end-to-end.
        # ============================================================
        print("\n[Path B] Forcing STEP 0c (country-menu nav) regardless of map hit…")
        status_b, league_url_b = await _navigate_via_country_menu(
            page, TARGET_URL, COUNTRY, LEAGUE
        )
        print(f"[Path B] menu_nav status={status_b!r} league_url={league_url_b!r}")
        if status_b != "ok":
            print(f"STEP REACHED (Path B): {status_b}")
        else:
            href_b = await _find_match_on_page(page, HOME, AWAY)
            print(f"[Path B] JS finder href: {href_b!r}")
            if href_b and href_b != "__CARD_WITHOUT_LINK__":
                print(f"STEP REACHED (Path B): match_located_on_page  event_href={href_b}")
            else:
                print("STEP REACHED (Path B): match_not_found")

    finally:
        print(f"\n[summary] Path A final step: {step_reached}")
        try:
            await browser.close()
        except Exception:
            pass
        try:
            await pw.stop()
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
