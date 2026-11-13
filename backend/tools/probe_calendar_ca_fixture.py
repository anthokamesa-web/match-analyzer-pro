"""2026-02 — Capture a sanitized Canadian Betway /calendar response.

Opens the public soccer calendar through the configured Browserless CDP
endpoint with the same context kwargs the live scraper uses
(``en-CA`` locale + ``America/Toronto`` tz + ``BETWAY_PROXY_SERVER``),
then captures:

  * Every response to a URL containing ``/api/sports/content/``.
  * Every JSON-bodied response to ``/g/_next/data/`` (Next.js RSC
    JSON data path) and ``/_next/`` chunks that return JSON.
  * The parsed ``__NEXT_DATA__`` and every ``application/ld+json``
    script tag in the rendered DOM.
  * The goto response (status + headers + landing URL).

Sanitization:
  * ``Set-Cookie`` / ``Cookie`` / ``Authorization`` / ``X-Api-Key`` /
    ``X-Session-Id`` headers are replaced with ``"<REDACTED>"``.
  * URL query strings are stripped (``?foo=bar`` → path only) so a
    session token in a query cannot leak.

Writes NOTHING to MongoDB.  NO bets.  Pure read-only.

Usage:
    cd /app/backend && set -a && . ./.env && set +a && \
        python tools/probe_calendar_ca_fixture.py
"""
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from playwright.async_api import async_playwright  # noqa: E402

BWS = os.environ.get("BROWSER_WS_ENDPOINT", "").strip()
PROXY_SERVER = os.environ.get("BETWAY_PROXY_SERVER", "").strip()
PROXY_USER = os.environ.get("BETWAY_PROXY_USERNAME", "").strip()
PROXY_PASS = os.environ.get("BETWAY_PROXY_PASSWORD", "").strip()

CAL_URL = "https://betway.com/g/en-ca/sports/cat/soccer/calendar"

OUT_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
OUT_DIR.mkdir(parents=True, exist_ok=True)


def _proxy_cfg():
    if not PROXY_SERVER:
        return None
    cfg = {"server": PROXY_SERVER}
    if PROXY_USER:
        cfg["username"] = PROXY_USER
    if PROXY_PASS:
        cfg["password"] = PROXY_PASS
    return cfg


def _redact_headers(h):
    out = {}
    for k, v in (h or {}).items():
        lk = k.lower()
        if lk in ("set-cookie", "cookie", "authorization",
                  "x-api-key", "x-session-id"):
            out[lk] = "<REDACTED>"
        else:
            out[lk] = v
    return out


def _strip_url(u: str) -> str:
    try:
        return u.split("?", 1)[0]
    except Exception:
        return u


_JSONISH_PATHS = (
    "/api/sports/content/",
    "/g/_next/data/",
)


async def main():
    if not BWS:
        print("ERROR: BROWSER_WS_ENDPOINT not set", file=sys.stderr)
        sys.exit(2)

    print(f"BROWSER_WS_ENDPOINT    : {BWS.split('?')[0]}")
    print(f"BETWAY_PROXY_SERVER    : {PROXY_SERVER or '(unset)'}")
    print(f"Target URL             : {CAL_URL}\n")

    captured_xhr = []
    v2_group_events = []
    all_xhr_paths = []  # every request URL path we saw, for audit
    upcoming_summaries = []

    final_url = None
    goto_status = None
    goto_headers = {}

    async with async_playwright() as pw:
        try:
            browser = await pw.chromium.connect_over_cdp(BWS)
        except Exception as e:
            print(f"CDP connect failed: {e}", file=sys.stderr)
            sys.exit(3)

        ctx_kwargs = dict(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1920, "height": 1080},
            locale="en-CA",
            timezone_id="America/Toronto",
        )
        px = _proxy_cfg()
        if px is not None:
            ctx_kwargs["proxy"] = px

        ctx = await browser.new_context(**ctx_kwargs)
        try:
            page = await ctx.new_page()

            async def on_resp(r):
                u = r.url
                all_xhr_paths.append(_strip_url(u))
                ctype = ""
                try:
                    hdrs = await r.all_headers()
                    ctype = (hdrs.get("content-type")
                             or hdrs.get("Content-Type")
                             or "").lower()
                except Exception:
                    hdrs = {}

                is_jsonish_path = any(p in u for p in _JSONISH_PATHS)
                is_json_ct = "application/json" in ctype or "text/x-component" in ctype
                if not (is_jsonish_path or is_json_ct):
                    return
                try:
                    body = await r.body()
                except Exception:
                    return
                if not body:
                    return

                # Try JSON first; fall back to Next.js flight parsing.
                parsed = None
                text = ""
                try:
                    text = body.decode("utf-8", errors="ignore")
                except Exception:
                    pass
                try:
                    parsed = json.loads(text) if text else None
                except Exception:
                    parsed = None

                record = {
                    "status": r.status,
                    "url_path": _strip_url(u),
                    "content_type": ctype,
                    "headers": _redact_headers(hdrs),
                    "body_json": parsed,
                    "body_sample": None,
                }
                if parsed is None and text:
                    # Keep a small SAMPLE of flight/RSC streams so we
                    # can inspect the schema without leaking the full
                    # (potentially long) chunk.
                    # Keep enough to spot the data shape.  Full RSC
                    # streams can be multi-MB on the Calendar; cap at
                    # 2 MB so non-outright fixtures (which live after
                    # the outrights block) are included.
                    record["body_sample"] = text[:2_000_000]
                    record["body_length"] = len(text)
                captured_xhr.append(record)

                # Scan both JSON and raw text for the groupName schema.
                from betway_calendar_feed import (
                    extract_group_name_schema_events,
                )
                if parsed is not None:
                    try:
                        for ev in extract_group_name_schema_events(parsed):
                            v2_group_events.append(ev)
                    except Exception:
                        pass
                    # Legacy EventSummaries live under getUpcoming JSON.
                    if isinstance(parsed, dict):
                        for s in (parsed.get("EventSummaries") or []):
                            if not s.get("IsOutright"):
                                upcoming_summaries.append(s)
                elif text:
                    # Next.js flight streams embed JSON objects.  Pull
                    # every JSON blob that contains "groupName" and
                    # try to parse it.
                    for m in re.finditer(
                        r'\{[^{}]*"groupName"[^{}]*\}', text,
                    ):
                        try:
                            node = json.loads(m.group(0))
                            v2_group_events.append(node)
                        except Exception:
                            continue

            page.on("response", lambda r: asyncio.create_task(on_resp(r)))

            try:
                resp = await page.goto(
                    CAL_URL, wait_until="domcontentloaded", timeout=30_000,
                )
            except Exception as e:
                print(f"goto failed: {e}", file=sys.stderr)
                sys.exit(4)

            final_url = page.url
            if resp is not None:
                goto_status = resp.status
                try:
                    goto_headers = await resp.all_headers()
                except Exception:
                    goto_headers = {}

            await asyncio.sleep(10)
            for i in range(8):
                try:
                    await page.evaluate("window.scrollBy(0, 1800)")
                except Exception:
                    break
                await asyncio.sleep(1.2)
            await asyncio.sleep(6)

            # SSR DOM harvest — __NEXT_DATA__ + every ld+json script.
            ssr_dump = await page.evaluate(
                r"""() => {
                    const out = { next_data: null, ldjson_blocks: [],
                                  table_sections: 0,
                                  event_wrappers: 0 };
                    const nd = document.getElementById('__NEXT_DATA__');
                    if (nd) {
                        try { out.next_data = JSON.parse(nd.textContent); }
                        catch (e) { out.next_data_error = String(e); }
                    }
                    document.querySelectorAll(
                        "script[type='application/ld+json'], " +
                        "script[data-testid='ldjson-events']"
                    ).forEach(s => {
                        try { out.ldjson_blocks.push(
                            JSON.parse(s.textContent)); }
                        catch(e) {}
                    });
                    out.table_sections = document.querySelectorAll(
                        "[data-testid='table-section']").length;
                    out.event_wrappers = document.querySelectorAll(
                        "[data-testid='event-info-wrapper']").length;
                    return out;
                }""")
        finally:
            try:
                await ctx.close()
            except Exception:
                pass

    # Walk __NEXT_DATA__ for v2 groupName schema too.
    if ssr_dump.get("next_data"):
        try:
            from betway_calendar_feed import (
                extract_group_name_schema_events,
            )
            for ev in extract_group_name_schema_events(ssr_dump["next_data"]):
                v2_group_events.append(ev)
        except Exception:
            pass

    # Dedup v2 by numeric id.
    seen = set()
    v2_dedup = []
    for ev in v2_group_events:
        try:
            eid = int(ev.get("id"))
        except (TypeError, ValueError):
            continue
        if eid in seen:
            continue
        seen.add(eid)
        v2_dedup.append(ev)

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = {
        "captured_at_utc": ts,
        "requested_url": CAL_URL,
        "final_url": final_url,
        "goto_status": goto_status,
        "goto_headers": _redact_headers(goto_headers),
        "locale_slug_in_final_url": ("/en-ca/" in (final_url or "").lower()),
        "xhr_path_count": len(all_xhr_paths),
        "unique_xhr_paths_sample": sorted(set(all_xhr_paths))[:80],
        "jsonish_xhr_captured": len(captured_xhr),
        "upcoming_summary_count": len(upcoming_summaries),
        "v2_group_event_raw_count": len(v2_group_events),
        "v2_group_event_unique_count": len(v2_dedup),
        "sample_v2_event_keys": sorted({
            k for ev in v2_dedup[:5] for k in ev.keys()
        }),
        "sample_v2_events": v2_dedup[:5],
        "ssr_counts": {
            "ldjson_blocks": len(ssr_dump.get("ldjson_blocks") or []),
            "next_data_present": ssr_dump.get("next_data") is not None,
            "table_sections": ssr_dump.get("table_sections"),
            "event_wrappers": ssr_dump.get("event_wrappers"),
        },
        "captured_xhr": captured_xhr,
        "ssr_next_data": ssr_dump.get("next_data"),
        "ssr_ldjson_blocks": ssr_dump.get("ldjson_blocks"),
    }

    out_path = OUT_DIR / f"calendar_ca_{ts}.json"
    out_path.write_text(json.dumps(report, indent=2, default=str))
    print(f"\nwrote fixture → {out_path}")
    print(f"  final_url                     : {final_url}")
    print(f"  goto_status                   : {goto_status}")
    print(f"  locale_slug_in_final_url      : "
          f"{'/en-ca/' in (final_url or '').lower()}")
    print(f"  xhr_responses_seen            : {len(all_xhr_paths)}")
    print(f"  jsonish_xhr_captured          : {len(captured_xhr)}")
    print(f"  upcoming_summaries            : {len(upcoming_summaries)}")
    print(f"  v2 groupName events (raw)     : {len(v2_group_events)}")
    print(f"  v2 groupName events (unique)  : {len(v2_dedup)}")
    print(f"  ldjson blocks on page         : "
          f"{len(ssr_dump.get('ldjson_blocks') or [])}")
    print(f"  __NEXT_DATA__ present         : "
          f"{ssr_dump.get('next_data') is not None}")
    print(f"  DOM table_sections            : "
          f"{ssr_dump.get('table_sections')}")
    print(f"  DOM event_wrappers            : "
          f"{ssr_dump.get('event_wrappers')}")


if __name__ == "__main__":
    asyncio.run(main())
