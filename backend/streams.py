"""
Live-stream aggregation for NDAKUBET.

Strategy (per fixture):
  1. Admin override (db.streams with source="admin") — wins if present.
  2. aiscore.com scrape (Playwright, Cloudflare-protected) — cached in
     db.streams (source="aiscore").
  3. None.

Scraping aiscore is best-effort. Their HTML/JS layout changes; Cloudflare
may also block browser automation occasionally. Every failure path returns
`None` so the caller can fall back to the admin override.

Collection schema (db.streams):
  {
    "fixture_id": int,
    "source": "admin" | "aiscore",
    "url": str,                         # the iframe src or player url
    "kind": "iframe" | "hls" | "mp4",
    "home_team": str, "away_team": str,
    "updated_at": ISO datetime,
    "verified_at": ISO datetime | None,
    "working": bool,
    "notes": str | None,
  }
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


AISCORE_BASE = "https://www.aiscore.com"
AISCORE_LIVE = f"{AISCORE_BASE}/livescore"
AISCORE_TODAY = f"{AISCORE_BASE}/today-matches/soccer/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
HEADERS = {"User-Agent": USER_AGENT, "Accept-Language": "en"}

# Cache for the heavy /today-matches HTML — refreshed every 5 min so a
# burst of "Watch live" clicks doesn't hammer aiscore.
_TODAY_HTML_CACHE: Dict[str, Any] = {"html": None, "updated_at": 0.0}
_TODAY_TTL_S = 300


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(name: str) -> str:
    s = (name or "").lower().strip()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")


def _detect_kind(url: str) -> str:
    u = (url or "").lower()
    if ".m3u8" in u:
        return "hls"
    if u.endswith(".mp4") or ".mp4?" in u:
        return "mp4"
    return "iframe"


# ---------------------------------------------------------------------------
# aiscore.com Playwright scraper (Cloudflare-protected)
# ---------------------------------------------------------------------------

async def _aiscore_fetch_html(url: str) -> Optional[str]:
    """Launch a real Chromium via Playwright to bypass Cloudflare on aiscore."""
    try:
        from playwright.async_api import async_playwright
    except Exception as e:
        logger.info(f"Playwright not installed: {e}")
        return None

    try:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                channel="chromium",
                headless=True,
                args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
            )
            ctx = await browser.new_context(
                user_agent=USER_AGENT,
                locale="en-US",
                viewport={"width": 1280, "height": 800},
            )
            page = await ctx.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                # Give JS a moment to render the live list
                await page.wait_for_timeout(2500)
                html = await page.content()
            finally:
                await ctx.close()
                await browser.close()
            return html
    except Exception as e:
        logger.info(f"Playwright fetch failed ({url}): {e}")
        return None


async def _aiscore_list_live() -> List[Dict[str, Any]]:
    """Best-effort list of today's matches on aiscore (HTML cached 5 min).

    Each item: `{home, away, slug, match_url, live_tracker_url, page_url}`.
    `match_url` is the canonical `/match-{home}-{away}/{hash}` page that
    contains the embeddable live 3D widget; `live_tracker_url` is the
    `/live/football-{home}-vs-{away}` deterministic page (works without
    a hash).  Empty list on any failure.
    """
    import time as _time
    age = _time.time() - (_TODAY_HTML_CACHE.get("updated_at") or 0)
    if _TODAY_HTML_CACHE.get("html") and age < _TODAY_TTL_S:
        html = _TODAY_HTML_CACHE["html"]
    else:
        html = await _aiscore_fetch_html(AISCORE_TODAY)
        if html:
            _TODAY_HTML_CACHE["html"] = html
            _TODAY_HTML_CACHE["updated_at"] = _time.time()
    if not html:
        return []

    out: List[Dict[str, Any]] = []
    seen = set()

    # `/match-{home-slug}-{away-slug}/{hash}` — the canonical page that
    # embeds the live 3D widget.
    for href in re.findall(r'href="(/match-[^"/]+/[^"]+)"', html):
        if href in seen:
            continue
        seen.add(href)
        # path = "/match-arsenal-fulham/527r3i49yn9c47e"
        body = href[len("/match-"):]
        slug, _, hash_part = body.partition("/")
        # The slug is a single dashed string of "{home-tokens}-{away-tokens}"
        # without an explicit separator.  We can't reliably split it back
        # into home / away from this surface alone, so we rely on the
        # `/live/football-{home}-vs-{away}` surface for naming.
        out.append({
            "match_slug": slug,
            "match_hash": hash_part,
            "match_url": AISCORE_BASE + href,
            "live_tracker_url": None,
            "home": "",
            "away": "",
            "page_url": AISCORE_BASE + href,
            "slug": slug,
        })

    # `/live/football-{home-slug}-vs-{away-slug}` — has the explicit
    # home/away in the URL.  Use this to populate the names on each
    # corresponding `/match-*` row by index when possible.
    live_paths = re.findall(r'href="(/live/football-[^"]+-vs-[^"]+)"', html)
    for i, lp in enumerate(live_paths):
        body = lp[len("/live/football-"):]
        if "-vs-" not in body:
            continue
        home_slug, _, away_slug = body.partition("-vs-")
        if i < len(out):
            # Pair by document order — aiscore renders /match and /live
            # for the same fixture sequentially per row.
            out[i]["live_tracker_url"] = AISCORE_BASE + lp
            out[i]["home"] = home_slug.replace("-", " ")
            out[i]["away"] = away_slug.replace("-", " ")
        else:
            out.append({
                "match_slug": f"{home_slug}-{away_slug}",
                "match_hash": "",
                "match_url": "",
                "live_tracker_url": AISCORE_BASE + lp,
                "home": home_slug.replace("-", " "),
                "away": away_slug.replace("-", " "),
                "page_url": AISCORE_BASE + lp,
                "slug": f"{home_slug}-{away_slug}",
            })
    return out


async def _aiscore_extract_stream(page_url: str) -> Optional[Dict[str, Any]]:
    """Visit an aiscore /match-{slug}/{hash} page and pull out:
      - The live 3D widget iframe URL (always the primary embed; hosted
        on `widgets.thesports01.com`).
      - An optional HLS / MP4 live-video URL when one is published in
        the page source (rare on aiscore — they're a stats site).

    Filters out Google Tag Manager iframes which are always present
    but never the player.

    Returns:
      `{"url", "kind", "live_video_url", "live_video_kind"}` — the
      first two are the 3D widget (always populated when extraction
      succeeds), the latter two are the optional real broadcast.
    """
    html = await _aiscore_fetch_html(page_url)
    if not html:
        return None
    # Pass 1a — PRIORITY: capture the official 3D animation tracker
    # iframe hosted on `widgets.thesports01.com/.../3d/football?...&id=`.
    # This is the *real* live 3D animation widget aiscore embeds. Even
    # when the URL appears in the HTML as a relative scheme (`//widgets...`)
    # or with HTML-encoded ampersands (`&amp;`), we normalise and capture
    # the FIRST match. The `id` query parameter is the unique match key.
    animation_url = None
    THESPORTS_3D_RE = re.compile(
        r'["\']((?:https?:)?//widgets\.thesports01\.com/[^"\']*/3d/football[^"\']*\bid=[^"\'&\s]+[^"\']*)["\']',
        flags=re.I,
    )
    m3d = THESPORTS_3D_RE.search(html)
    if m3d:
        animation_url = m3d.group(1).replace("&amp;", "&").strip()
        if animation_url.startswith("//"):
            animation_url = "https:" + animation_url

    # Pass 1b — fallback: first non-analytics iframe on the page.
    if not animation_url:
        for raw in re.findall(r'<iframe[^>]+src=["\']([^"\']+)["\']', html, flags=re.I):
            url = raw.replace("&amp;", "&").strip()
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            u_l = url.lower()
            if "googletagmanager" in u_l or "google-analytics" in u_l:
                continue
            if "doubleclick" in u_l or "facebook.net" in u_l:
                continue
            animation_url = url
            break

    # Pass 2 — search the body for an HLS / MP4 manifest indicating an
    # actual live video broadcast.
    live_video_url = None
    live_video_kind = None
    m3u = re.search(r'["\'](https?://[^"\']+\.m3u8[^"\']*)["\']', html)
    if m3u:
        live_video_url = m3u.group(1)
        live_video_kind = "hls"
    else:
        mp4 = re.search(r'["\'](https?://[^"\']+\.mp4[^"\']*)["\']', html)
        if mp4:
            live_video_url = mp4.group(1)
            live_video_kind = "mp4"

    if not animation_url and not live_video_url:
        return None

    return {
        "url": animation_url,
        "kind": _detect_kind(animation_url) if animation_url else None,
        "live_video_url": live_video_url,
        "live_video_kind": live_video_kind,
    }


def _team_tokens(name: str) -> set:
    s = _slugify(name)
    drop = {"fc", "afc", "cf", "sc", "club", "the", "de", "of", "city", "u19", "u20", "u21", "u23", "w"}
    return {t for t in s.split("-") if t and t not in drop}


def _slug_match_score(home: str, away: str, slug: str) -> float:
    """Score how well a /match-{slug} string matches the (home, away) pair.

    Aiscore concatenates `{home-tokens}-{away-tokens}` with NO separator,
    so we score by how many tokens of each side appear in the slug.
    """
    if not slug:
        return 0.0
    slug_tokens = set(t for t in slug.split("-") if t)
    th = _team_tokens(home)
    ta = _team_tokens(away)
    if not th or not ta or not slug_tokens:
        return 0.0
    home_hits = len(th & slug_tokens) / len(th)
    away_hits = len(ta & slug_tokens) / len(ta)
    # Both sides need representation; multiply so a single-side full
    # match never beats a balanced both-sides 50% match.
    return home_hits * away_hits


def _match_score(home: str, away: str, cand_home: str, cand_away: str) -> float:
    th, ta = _team_tokens(home), _team_tokens(away)
    ch, ca = _team_tokens(cand_home), _team_tokens(cand_away)
    if not th or not ta or not ch or not ca:
        return 0.0
    same = (len(th & ch) + len(ta & ca)) / max(1, len(th) + len(ta))
    swap = (len(th & ca) + len(ta & ch)) / max(1, len(th) + len(ta))
    return max(same, swap)


async def scrape_aiscore_for_fixture(home: str, away: str) -> Optional[Dict[str, Any]]:
    """Return `{url, kind, source_url, live_tracker_url}` for the best
    aiscore match, or None.

    Strategy:
      1. Pull today's match index (cached 5 min HTML).
      2. Score each entry against (home, away) using both the explicit
         team names from the `/live/football-...-vs-...` surface AND the
         concatenated slug from the `/match-{slug}/{hash}` surface.
      3. Open the top match's `/match-...` page, extract the
         `widgets.thesports01.com` iframe.
      4. Always include the deterministic `/live/football-...-vs-...`
         tracker URL as a public fallback so the UI can offer "Open on
         Aiscore" even when the embedded widget can't be extracted.
    """
    try:
        candidates = await _aiscore_list_live()
    except Exception as e:
        logger.info(f"aiscore list failed: {e}")
        return None
    if not candidates:
        return None

    def score(c: Dict[str, Any]) -> float:
        explicit = _match_score(home, away, c.get("home", ""), c.get("away", ""))
        slug_only = _slug_match_score(home, away, c.get("match_slug") or c.get("slug") or "")
        return max(explicit, slug_only)

    ranked = sorted(candidates, key=score, reverse=True)
    best = ranked[0]
    if score(best) < 0.5:
        return None

    stream = None
    if best.get("match_url") and best.get("match_hash"):
        stream = await _aiscore_extract_stream(best["match_url"])

    # Build the always-available deterministic /live/ tracker URL.
    fallback_live = best.get("live_tracker_url")
    if not fallback_live and (best.get("home") or "") and (best.get("away") or ""):
        fallback_live = (
            f"{AISCORE_BASE}/live/football-"
            f"{_slugify(best['home'])}-vs-{_slugify(best['away'])}"
        )

    if not stream:
        # No iframe extracted — return the live tracker URL itself
        # (frontend will offer "Open on Aiscore" external link).
        if not fallback_live:
            return None
        return {
            "url": fallback_live,
            "kind": "external",
            "source_url": best.get("match_url") or fallback_live,
            "live_tracker_url": fallback_live,
        }

    return {
        "url": stream["url"],
        "kind": stream["kind"],
        "live_video_url": stream.get("live_video_url"),
        "live_video_kind": stream.get("live_video_kind"),
        "source_url": best.get("match_url") or fallback_live,
        "live_tracker_url": fallback_live,
    }


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------

async def get_stored_stream(db, fixture_id: int) -> Optional[Dict[str, Any]]:
    """
    Return the best-stored stream for a fixture:
      admin override > freshest scrape.
    """
    admin = await db.streams.find_one(
        {"fixture_id": int(fixture_id), "source": "admin"}, {"_id": 0}
    )
    if admin and admin.get("url"):
        return admin
    scraped = await db.streams.find_one(
        {"fixture_id": int(fixture_id), "source": {"$ne": "admin"}}, {"_id": 0}
    )
    return scraped or None


async def upsert_admin_stream(
    db, fixture_id: int, url: str, home_team: str = "", away_team: str = "", notes: str = ""
) -> Dict[str, Any]:
    doc = {
        "fixture_id": int(fixture_id),
        "source": "admin",
        "url": url.strip(),
        "kind": _detect_kind(url),
        "home_team": home_team,
        "away_team": away_team,
        "updated_at": _iso_now(),
        "verified_at": None,
        "working": True,
        "notes": notes or None,
    }
    await db.streams.update_one(
        {"fixture_id": doc["fixture_id"], "source": "admin"},
        {"$set": doc},
        upsert=True,
    )
    return doc


async def delete_admin_stream(db, fixture_id: int) -> bool:
    res = await db.streams.delete_one(
        {"fixture_id": int(fixture_id), "source": "admin"}
    )
    return res.deleted_count > 0


async def refresh_aiscore_stream(
    db, fixture_id: int, home: str, away: str
) -> Optional[Dict[str, Any]]:
    """Re-scrape aiscore for a fixture and cache the result."""
    try:
        found = await scrape_aiscore_for_fixture(home, away)
    except Exception as e:
        logger.info(f"aiscore scrape exception: {e}")
        return None
    if not found:
        return None
    doc = {
        "fixture_id": int(fixture_id),
        "source": "aiscore",
        "url": found["url"],
        "kind": found["kind"],
        "live_video_url": found.get("live_video_url"),
        "live_video_kind": found.get("live_video_kind"),
        "home_team": home,
        "away_team": away,
        "source_url": found.get("source_url"),
        "live_tracker_url": found.get("live_tracker_url"),
        "updated_at": _iso_now(),
        "working": True,
    }
    await db.streams.update_one(
        {"fixture_id": doc["fixture_id"], "source": "aiscore"},
        {"$set": doc},
        upsert=True,
    )
    return doc
