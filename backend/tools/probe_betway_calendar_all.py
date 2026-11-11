"""One-shot read-only probe: open Betway soccer calendar, click the 'All'
tab, capture every /getEvents / events API response the page issues, and
summarise unique events, countries (subcategoryName), leagues (groupName)
and kickoff spread. NO BETS. Decision aid only.
"""
import asyncio
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright

BWS = os.environ["BROWSER_WS_ENDPOINT"]
URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"
RESP_CAPTURE_SECONDS = 25
IDLE_BUFFER_SECONDS = 8


def _extract_events(payload):
    """Walk a JSON payload and yield every dict that looks like a Betway
    calendar event entry (has eventName or groupName+subcategoryName)."""
    stack = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            # Heuristics for a Betway event row
            if (
                ("eventName" in node and "startTime" in node)
                or (
                    "groupName" in node
                    and "subcategoryName" in node
                    and ("eventId" in node or "id" in node)
                )
            ):
                yield node
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)


async def main():
    captured = []  # list of (url, payload_or_None, status, bytes)
    events_total = []

    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(BWS)
        try:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()

            async def on_response(resp):
                u = resp.url
                if not re.search(r"(getEvents|calendar|events|sports)", u, re.I):
                    return
                try:
                    body = await resp.body()
                except Exception:
                    body = b""
                if not body:
                    return
                payload = None
                # Only try to parse JSON payloads
                ct = (resp.headers or {}).get("content-type", "")
                if "json" in ct.lower() or body[:1] in (b"{", b"["):
                    try:
                        payload = json.loads(body.decode("utf-8", errors="ignore"))
                    except Exception:
                        payload = None
                captured.append({
                    "url": u,
                    "status": resp.status,
                    "bytes": len(body),
                    "ct": ct,
                    "has_json": payload is not None,
                })
                if payload is not None:
                    for ev in _extract_events(payload):
                        events_total.append(ev)

            page.on("response", lambda r: asyncio.create_task(on_response(r)))

            print(f"[probe] navigating to {URL}")
            await page.goto(URL, wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(5_000)

            # Try to click the 'All' tab — Betway uses pill filters above the
            # schedule. Attempt several selector shapes.
            clicked = False
            for sel in [
                "role=tab[name=/^All$/i]",
                "role=button[name=/^All$/i]",
                "text=/^All$/i",
                "[data-testid*=all i]",
            ]:
                try:
                    loc = page.locator(sel).first
                    if await loc.count() and await loc.is_visible():
                        await loc.click(timeout=4_000)
                        clicked = True
                        print(f"[probe] clicked 'All' via selector: {sel}")
                        break
                except Exception:
                    pass
            if not clicked:
                print("[probe] 'All' tab not found; proceeding with default view")

            # After clicking, let Betway fetch & paginate
            await page.wait_for_timeout(RESP_CAPTURE_SECONDS * 1000)

            # Scroll a bit to trigger lazy-loads
            for i in range(4):
                await page.evaluate(f"window.scrollTo(0, {600 * (i+1)})")
                await page.wait_for_timeout(1_500)

            await page.wait_for_timeout(IDLE_BUFFER_SECONDS * 1000)
            await page.close()
        finally:
            try:
                await browser.close()
            except Exception:
                pass

    # ---------- Report ----------
    print()
    print("=" * 70)
    print(f"Captured {len(captured)} candidate responses")
    # Show distinct JSON endpoints & event counts
    by_endpoint = Counter()
    bytes_by_endpoint = Counter()
    for c in captured:
        key = re.sub(r"\?.*$", "", c["url"])
        by_endpoint[key] += 1
        bytes_by_endpoint[key] += c["bytes"]
    print("\nTop JSON-ish endpoints:")
    for ep, n in by_endpoint.most_common(15):
        print(f"  x{n:3d}  {bytes_by_endpoint[ep]/1024:7.1f} KB  {ep[:110]}")

    # Deduplicate events
    seen = set()
    uniq = []
    for ev in events_total:
        eid = (
            ev.get("eventId")
            or ev.get("id")
            or (ev.get("eventName"), ev.get("startTime"))
        )
        if eid in seen:
            continue
        seen.add(eid)
        uniq.append(ev)

    print(f"\nRaw event-like nodes: {len(events_total)}")
    print(f"Unique events       : {len(uniq)}")

    # Country & league breakdown
    countries = Counter()
    leagues = Counter()
    kickoff_hours = Counter()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_only = 0
    for ev in uniq:
        countries[ev.get("subcategoryName") or "?"] += 1
        leagues[(ev.get("subcategoryName") or "?", ev.get("groupName") or "?")] += 1
        st = ev.get("startTime") or ""
        # startTime can be epoch ms, ISO, etc.
        iso = None
        try:
            if isinstance(st, (int, float)) and st > 1e10:
                iso = datetime.fromtimestamp(st / 1000, tz=timezone.utc).isoformat()
            elif isinstance(st, str) and st:
                # Betway often sends ISO with ms
                iso = st
        except Exception:
            iso = None
        if iso and iso.startswith(today):
            today_only += 1
            kickoff_hours[iso[11:13]] += 1

    print(f"\nUnique countries    : {len(countries)}")
    print(f"Unique leagues      : {len(leagues)}")
    print(f"Events today ({today}): {today_only}")

    print("\nTop 20 countries (subcategoryName):")
    for c, n in countries.most_common(20):
        print(f"  {n:4d}  {c}")

    print("\nTop 30 leagues (subcategoryName / groupName):")
    for (sub, grp), n in leagues.most_common(30):
        print(f"  {n:4d}  {sub} / {grp}")

    print("\nKickoff hour distribution (today, UTC):")
    for h in sorted(kickoff_hours):
        print(f"  {h}:00  {kickoff_hours[h]}")

    # Dump one sample event for shape
    if uniq:
        print("\nSample event keys:")
        print(sorted(uniq[0].keys()))
        print("\nSample event (truncated):")
        print(json.dumps({k: uniq[0].get(k) for k in list(uniq[0].keys())[:20]}, default=str, indent=2)[:1500])


if __name__ == "__main__":
    asyncio.run(main())
