"""2026-02 — Sanitize the raw live-capture fixture into a compact,
committable test asset.

Reads the newest ``calendar_ca_<ts>.json`` under
``backend/tests/fixtures/`` produced by
``tools/probe_calendar_ca_fixture.py``, extracts every embedded
groupName/subcategoryName/id/startsAt JSON event from the
``calendar/matches`` RSC flight stream, and writes a minimal,
auditable fixture ``calendar_ca_matches_rsc_sanitized.json`` that
contains:

  * ``captured_at_utc`` — original capture timestamp.
  * ``verification`` — final_url, goto_status, locale slug, CF-Ray
    region hint (``yul`` == Montreal), content-language if present.
  * ``rsc_endpoint_path`` — the verified path that serves the
    data (``/g/en-ca/sports/cat/soccer/calendar/matches``).
  * ``rsc_body_length_bytes`` — size of the captured flight stream.
  * ``rsc_events`` — list of every unique event dict with the full
    verified schema (id, groupName, subcategoryName, categoryCName,
    groupCName, subcategoryCName, startsAt, outright, name).
  * ``rsc_event_counts`` — breakdown by outright, by country, by
    league.

Nothing else from the live capture is persisted; no cookies, no
auth headers, no PII.
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from pathlib import Path

FIX_DIR = Path(__file__).resolve().parent.parent / "tests" / "fixtures"


def _extract_flat_events_from_flight(text: str) -> list[dict]:
    """Walk the RSC flight stream and return every embedded event
    dict that carries the full groupName schema.

    Betway events are leaf objects (no nested braces inside the
    event body other than ``sameGameParlay``).  We scan the stream
    for ``"id":<digits>,"version":`` prefixes (the canonical shape)
    and brace-balance from the opening ``{`` immediately before it.
    """
    out = []
    required = {"groupName", "subcategoryName", "id", "startsAt",
                "categoryCName"}
    for m in re.finditer(r'"id":\d+,"version":\d+', text):
        pos = m.start()
        # walk back to opening {
        i = pos
        depth = 0
        while i >= 0:
            c = text[i]
            if c == '}':
                depth += 1
            elif c == '{':
                if depth == 0:
                    break
                depth -= 1
            i -= 1
        if i < 0:
            continue
        start = i
        # forward brace-balance, string-aware
        j = start
        depth = 0
        in_str = False
        esc = False
        while j < len(text):
            c = text[j]
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_str = not in_str
            elif not in_str:
                if c == '{':
                    depth += 1
                elif c == '}':
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if j >= len(text):
            continue
        blob = text[start:j + 1]
        try:
            ev = json.loads(blob)
        except Exception:
            continue
        if not isinstance(ev, dict):
            continue
        if not required.issubset(ev.keys()):
            continue
        out.append(ev)
    # Dedup by numeric id.
    seen = set()
    uniq = []
    for ev in out:
        try:
            eid = int(ev["id"])
        except (TypeError, ValueError):
            continue
        if eid in seen:
            continue
        seen.add(eid)
        uniq.append(ev)
    return uniq


def main():
    raw_fixtures = sorted(FIX_DIR.glob("calendar_ca_[0-9]*.json"))
    if not raw_fixtures:
        print("no raw fixture found; run probe_calendar_ca_fixture.py first",
              file=sys.stderr)
        sys.exit(2)
    src = raw_fixtures[-1]
    print(f"Sanitizing: {src}")
    data = json.loads(src.read_text())

    matches_xhr = None
    for x in data.get("captured_xhr") or []:
        if "calendar/matches" in x.get("url_path", ""):
            matches_xhr = x
            break
    if matches_xhr is None:
        print("no calendar/matches response in raw fixture",
              file=sys.stderr)
        sys.exit(3)

    flight = matches_xhr.get("body_sample") or ""
    events = _extract_flat_events_from_flight(flight)
    print(f"  extracted events: {len(events)}")

    cf_ray = (data.get("goto_headers") or {}).get("cf-ray", "")
    sanitized = {
        "captured_at_utc": data.get("captured_at_utc"),
        "verification": {
            "requested_url": data.get("requested_url"),
            "final_url": data.get("final_url"),
            "goto_status": data.get("goto_status"),
            "locale_slug_in_final_url": data.get("locale_slug_in_final_url"),
            "cf_ray": cf_ray,
            # ``YUL`` = Montreal, ``LHR`` = London, ``JNB`` =
            # Johannesburg.  A ``yul`` suffix confirms the response
            # was served out of the Canadian Cloudflare PoP.
            "cf_ray_region": (cf_ray.rsplit("-", 1)[-1].lower()
                              if cf_ray else None),
            "content_type": (data.get("goto_headers") or {}).get(
                "content-type"),
            "content_language": (data.get("goto_headers") or {}).get(
                "content-language"),
            "server": (data.get("goto_headers") or {}).get("server"),
        },
        "rsc_endpoint_path": matches_xhr.get("url_path"),
        "rsc_status": matches_xhr.get("status"),
        "rsc_content_type": matches_xhr.get("content_type"),
        "rsc_body_length_bytes": matches_xhr.get("body_length"),
        "rsc_events": events,
        "rsc_event_counts": {
            "total": len(events),
            "outrights": sum(1 for e in events if e.get("outright")),
            "non_outrights": sum(1 for e in events if not e.get("outright")),
            "by_country": Counter(
                e.get("subcategoryName") or "" for e in events
            ).most_common(),
            "by_league_top_30": Counter(
                e.get("groupName") or "" for e in events
            ).most_common(30),
            "distinct_leagues": len({
                (e.get("subcategoryName") or "",
                 e.get("groupName") or "") for e in events
            }),
        },
    }

    out = FIX_DIR / "calendar_ca_matches_rsc_sanitized.json"
    out.write_text(json.dumps(sanitized, indent=2, default=str))
    print(f"wrote → {out}")
    print(f"  total events       : {sanitized['rsc_event_counts']['total']}")
    print(f"  non-outrights      : "
          f"{sanitized['rsc_event_counts']['non_outrights']}")
    print(f"  outrights          : "
          f"{sanitized['rsc_event_counts']['outrights']}")
    print(f"  distinct leagues   : "
          f"{sanitized['rsc_event_counts']['distinct_leagues']}")
    print(f"  cf_ray_region      : "
          f"{sanitized['verification']['cf_ray_region']}")


if __name__ == "__main__":
    main()
