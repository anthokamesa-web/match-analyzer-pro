"""Iter 243 — Validate the updated availability scraper against 3 live
Betway league pages. Prints the parsed fixtures per league. No bets.
"""
import asyncio, logging, sys
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).resolve().parents[1] / ".env")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s",
                    stream=sys.stdout, force=True)
logging.getLogger("playwright").setLevel(logging.WARNING)

from betway_automation import _launch
from betway_availability import _scrape_one_league

LEAGUES = {
    "english premier league": "/sports/grp/soccer/england/premier-league",
    "spanish la liga": "/sports/grp/soccer/spain/la-liga",
    "italian serie a": "/sports/grp/soccer/italy/serie-a",
}


async def main():
    pw, browser, page = await _launch(True, 25)
    try:
        for name, path in LEAGUES.items():
            print(f"\n===== {name} ({path})")
            parsed = await _scrape_one_league(page, name, path)
            print(f"  parsed fixtures: {len(parsed)}")
            for p in parsed[:6]:
                print(f"    - {p.get('home')!r} vs {p.get('away')!r} "
                      f"odds home={p.get('home_odds_decimal')} "
                      f"draw={p.get('draw_odds_decimal')} "
                      f"away={p.get('away_odds_decimal')} "
                      f"(am {p.get('home_odds_american')}/{p.get('draw_odds_american')}/{p.get('away_odds_american')})")
    finally:
        try: await browser.close()
        except Exception: pass
        try: await pw.stop()
        except Exception: pass


if __name__ == "__main__":
    asyncio.run(main())
