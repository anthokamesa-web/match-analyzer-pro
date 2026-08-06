"""Dry-run verification of the cached-href placement path.

Reads the live availability cache, picks a handful of fixtures, looks up
each one's cached `href`, navigates to it via the same Playwright launch
that the placement bot uses, and asserts both team names appear in the
landed page body.

This is the *exact* path taken by `betway_automation.py` lines 1608-1645
when `cached_event_loaded = True` — minus the actual bet click.  Run
this AFTER `/api/betway/availability/status` reports a fresh cache.

Usage:
    cd /app/backend && python tests/test_cached_href_navigation.py
"""
import asyncio
import json
import os
import sys
import unicodedata
import urllib.request

sys.path.insert(0, "/app/backend")

from betway_automation import _launch, _scrub_overlays  # noqa: E402


def _backend_url() -> str:
    p = "/app/frontend/.env"
    with open(p, "r") as f:
        for line in f:
            if line.startswith("REACT_APP_BACKEND_URL="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("REACT_APP_BACKEND_URL not found")


def _http_get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "ndakubet-test/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _http_post(url: str, payload: dict) -> dict:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        url, data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "ndakubet-test/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return s.lower()


# Sample fixtures we expect to be in cache.  Update if the league hubs
# rotate to a new game-week.
FIXTURES = [
    ("Brentford", "West Ham", "Premier League"),
    ("Newcastle", "Brighton", "Premier League"),
    ("Villarreal", "Levante", "La Liga"),
    ("Udinese", "Torino", "Serie A"),
    ("Como", "Napoli", "Serie A"),
    ("Bayern Munich", "Heidenheim", "Bundesliga"),
    ("Nantes", "Marseille", "Ligue 1"),
]


async def main():
    base = _backend_url()
    s = _http_get(f"{base}/api/betway/availability/status")
    print(f"Cache status: age={s.get('age_s')}s  leagues={len(s.get('leagues', {}))}")
    if not s.get("age_s"):
        print("⚠ Cache empty — wait for first refresh and rerun.")
        return 1

    r = _http_post(
        f"{base}/api/betway/availability/href",
        {"matches": [
            {"home_team": h, "away_team": a, "league": lg}
            for h, a, lg in FIXTURES
        ]},
    )

    # 1) Resolve each fixture to its cached href
    resolved = []
    for item in r.get("results", []):
        resolved.append((
            item["home_team"], item["away_team"],
            item["league"], item.get("href"),
        ))
        print(f"  cache: {item['home_team']:22s} vs {item['away_team']:22s} "
              f"({item['league']:14s}) -> {item.get('href')}")

    have_href = [r for r in resolved if r[3]]
    if not have_href:
        print("⚠ No fixtures resolved to cached hrefs.")
        return 1

    # 2) Navigate to each and verify both teams appear in body
    print(f"\nLaunching headless Playwright to verify {len(have_href)} hrefs...")
    pw, browser, page = await _launch(headless=True, slowmo_ms=0)
    passed = 0
    failed = 0
    try:
        for home, away, lg, href in have_href:
            url = f"https://betway.com{href}" if href.startswith("/") else href
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(1.5)
                await _scrub_overlays(page)
                body = (await page.content() or "")[:200000]
                body_n = _norm(body)
                a_ok = _norm(home).split()[0] in body_n
                b_ok = _norm(away).split()[0] in body_n
                if a_ok and b_ok:
                    print(f"  ✓ {home} vs {away}: both teams present on {url}")
                    passed += 1
                else:
                    print(f"  ✗ {home} vs {away}: missing teams (home={a_ok} away={b_ok}) on {url}")
                    failed += 1
            except Exception as e:
                print(f"  ✗ {home} vs {away}: nav error {e}")
                failed += 1
    finally:
        try:
            await browser.close()
            await pw.stop()
        except Exception:
            pass

    print(f"\nResult: {passed} passed, {failed} failed (out of {len(have_href)})")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
