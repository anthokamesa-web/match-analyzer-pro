"""
Live-stream API routes.

Public:
  GET   /api/streams/{fixture_id}          -> {available, url, kind, source, source_url, updated_at}
  POST  /api/streams/{fixture_id}/refresh  -> re-scrape aisoccer (rate-limited)
  GET   /api/streams/embed?u=<widget-url>&page=<aiscore-page>  -> referrer-spoofing proxy

Authenticated (admin override — any logged-in user can curate):
  POST   /api/streams/{fixture_id}/admin   -> upsert admin stream
  DELETE /api/streams/{fixture_id}/admin   -> remove admin override
  GET    /api/streams/admin/all            -> list all admin overrides

Collection: db.streams (see streams.py docstring).
"""
from __future__ import annotations

import logging
import re
from typing import Optional
from urllib.parse import urlparse

import requests
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from auth import build_auth_deps
from streams import (
    delete_admin_stream,
    get_stored_stream,
    refresh_aiscore_stream,
    upsert_admin_stream,
)

logger = logging.getLogger(__name__)


class AdminStreamIn(BaseModel):
    url: str = Field(min_length=8, max_length=1024)
    home_team: str = Field(default="", max_length=120)
    away_team: str = Field(default="", max_length=120)
    notes: Optional[str] = Field(default=None, max_length=300)


def build_streams_router(db) -> APIRouter:
    router = APIRouter(prefix="/streams", tags=["streams"])
    get_current_user = build_auth_deps(db)

    def _envelope(fixture_id: int, doc: dict, source: str) -> dict:
        """Iter 107 — Unified stream envelope.

        Surfaces TWO independently-consumable fields:
          - `animation_3d`: ALWAYS populated when extraction succeeded
            (the `widgets.thesports01.com/3d/football` widget).
          - `live_video`: populated ONLY when an actual broadcast HLS / MP4
            URL was found in the page source (rare on aiscore).

        The legacy `url`/`kind` fields are kept for backward compatibility
        with existing callers and mirror the animation feed.
        """
        animation_url = doc.get("url")
        animation_kind = doc.get("kind", "iframe") if animation_url else None
        live_video_url = doc.get("live_video_url")
        live_video_kind = doc.get("live_video_kind")
        return {
            "available": bool(animation_url or live_video_url),
            "fixture_id": fixture_id,
            # Two-track payload (preferred by frontend)
            "animation_3d": (
                {"url": animation_url, "kind": animation_kind}
                if animation_url else None
            ),
            "live_video": (
                {"url": live_video_url, "kind": live_video_kind}
                if live_video_url else None
            ),
            # Legacy fields (kept for older clients)
            "url": animation_url,
            "kind": animation_kind,
            "source": source,
            "source_url": doc.get("source_url"),
            "live_tracker_url": doc.get("live_tracker_url"),
            "home_team": doc.get("home_team"),
            "away_team": doc.get("away_team"),
            "updated_at": doc.get("updated_at"),
            "notes": doc.get("notes"),
        }

    # Whitelist of upstream hosts our embed-proxy is allowed to fetch.
    # Aiscore embeds the live 3D widget from `widgets.thesports01.com`;
    # the widget itself fetches live data from `api.thesports01.com` /
    # `api.live-widgets.com` (hardcoded inside the JS bundle).  Adding an
    # extra entry here is a one-line change for new sources; anything else
    # returns 400 to prevent SSRF.
    EMBED_PROXY_ALLOWED_HOSTS = {
        "widgets.thesports01.com",
        "widgets.sports01.com",
        "tv.thesports01.com",
        "api.thesports01.com",
        "api.live-widgets.com",
    }

    # JS bundles for the thesports01 widget hardcode the live-data API
    # base URLs.  We rewrite those constants inside any text/javascript
    # response we proxy so the runtime XHR calls go through our asset
    # proxy too (otherwise the widget hits `api.thesports01.com` directly
    # with our origin and gets "This domain is unauthorized").
    JS_API_REWRITES = {
        "http://api.thesports01.com": "/api/streams/widget-asset/api.thesports01.com",
        "https://api.thesports01.com": "/api/streams/widget-asset/api.thesports01.com",
        "http://api.live-widgets.com": "/api/streams/widget-asset/api.live-widgets.com",
        "https://api.live-widgets.com": "/api/streams/widget-asset/api.live-widgets.com",
    }

    @router.get("/embed", response_class=HTMLResponse)
    async def proxy_embed(
        u: str = Query(..., min_length=10, max_length=1024, description="Upstream widget URL"),
        page: Optional[str] = Query(None, max_length=400, description="Aiscore match page URL (used as Referer)"),
    ):
        """
        Iter 124c — Full-path widget proxy.

        The thesports01 widget enforces a domain whitelist SERVER-SIDE: its
        bundle calls `widgets.thesports01.com/api/auth/check` and if the
        request's `Origin` / `Referer` headers don't reflect aiscore.com it
        returns "This domain is unauthorized" and the bundle bails.

        We can't override `Origin` from JavaScript (browser sets it on
        cross-origin fetches; `referrerpolicy` doesn't help here).  So we
        proxy EVERYTHING the widget loads through this server: HTML, JS
        bundles, CSS, images, AND the runtime API/auth calls.  By rewriting
        `<base href>` to point at `/api/streams/widget-asset/`, every
        relative URL in the widget HTML resolves back to OUR domain.  Our
        `widget_asset` route then refetches the upstream resource with
        `Referer: aiscore.com` and `Origin: https://www.aiscore.com`
        injected, satisfying the widget's auth gate.
        """
        try:
            parsed = urlparse(u)
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid URL")
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise HTTPException(status_code=400, detail="Invalid URL scheme")
        if parsed.hostname not in EMBED_PROXY_ALLOWED_HOSTS:
            raise HTTPException(
                status_code=400,
                detail=f"Host '{parsed.hostname}' not in embed-proxy allowlist",
            )

        referer = page if (page and "aiscore.com" in page) else "https://www.aiscore.com/"

        try:
            r = requests.get(
                u,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Referer": referer,
                    "Origin": "https://www.aiscore.com",
                    "Accept-Language": "en-US,en;q=0.9",
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                },
                timeout=12,
            )
        except requests.RequestException as e:
            raise HTTPException(status_code=502, detail=f"Upstream fetch failed: {e}")

        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail="Upstream non-200")

        html = r.text or ""
        if not html.lstrip().lower().startswith(("<!doctype", "<html")):
            raise HTTPException(status_code=502, detail="Upstream returned non-HTML")

        # Build the asset-proxy base — relative paths in the widget HTML
        # (e.g. `/js/vendor.js`, `/api/auth/check`) become absolute URLs on
        # OUR domain via the <base> tag.  Each one then comes back through
        # `widget_asset` below where we inject the spoofed Referer/Origin.
        upstream_host = parsed.hostname
        asset_base = f"/api/streams/widget-asset/{upstream_host}/"

        # Minimal JS shim — only spoof `document.referrer`.  We deliberately
        # do NOT override `window.top.location` / `window.parent.location`
        # any more (that previously broke the widget's own integrity check
        # because `window.top.location.href !== window.location.href`).
        # `document.referrer` alone is enough when sub-resources also carry
        # spoofed Referer headers via the asset proxy.
        shim = (
            "<style>html,body,#app,#root{height:100%;width:100%;margin:0;padding:0;background:#000;}</style>"
            "<script>(function(){try{"
            "Object.defineProperty(document,'referrer',{configurable:true,"
            "get:function(){return 'https://www.aiscore.com/';}});"
            "}catch(e){}})();</script>"
        )
        base_tag = f'<base href="{asset_base}">'

        # Rewrite any absolute URLs to the upstream host so they go through
        # our asset proxy too.  Catches inline `https://widgets.thesports01.com/...`
        # references baked into the HTML or JSON config blocks.
        html = re.sub(
            rf'https?://{re.escape(upstream_host)}/',
            asset_base,
            html,
            flags=re.IGNORECASE,
        )
        # Scheme-less form (`//widgets.thesports01.com/...`)
        html = re.sub(
            rf'//{re.escape(upstream_host)}/',
            asset_base,
            html,
            flags=re.IGNORECASE,
        )

        # Iter 124c — `<base href>` does NOT constrain absolute-path URLs
        # like `src="/js/foo.js"` (those replace the entire path from the
        # host).  Rewrite root-relative paths in src/href attributes to
        # be relative ("js/foo.js") so the <base> actually applies.
        # This catches the widget's <script src="/js/vendor.js"> etc.
        # Skip any attribute whose value already targets our asset proxy
        # (the absolute-URL rewrites above may have produced them).
        def _strip_leading_slash(match):
            attr, val = match.group(1), match.group(2)
            if val.startswith("/api/streams/"):
                return match.group(0)
            return f'{attr}="{val.lstrip("/")}"'

        html = re.sub(
            r'(src|href)="(/[^"/][^"]*)"',
            _strip_leading_slash,
            html,
            flags=re.IGNORECASE,
        )

        # Inject base + shim immediately after <head>
        new_html, n = re.subn(
            r"<head([^>]*)>",
            r"<head\1>" + base_tag + shim,
            html,
            count=1,
            flags=re.IGNORECASE,
        )
        if n == 0:
            new_html = "<head>" + base_tag + shim + "</head>" + html

        return HTMLResponse(
            content=new_html,
            headers={
                "X-Frame-Options": "ALLOWALL",
                "Cache-Control": "no-store",
                "Content-Security-Policy": "frame-ancestors *",
            },
        )

    @router.get("/widget-asset/{upstream_host}/{path:path}")
    async def widget_asset(
        upstream_host: str,
        path: str,
        request: Request,
    ):
        """Iter 124c — Sub-resource proxy for the widget bundle.

        Forwards GET requests for any path on the upstream widget host with
        spoofed `Referer: aiscore.com` and `Origin: https://www.aiscore.com`
        headers.  Streams the response back with the upstream's
        `Content-Type` so JS / JSON / images / fonts render correctly.
        """
        if upstream_host not in EMBED_PROXY_ALLOWED_HOSTS:
            raise HTTPException(status_code=400, detail="Host not allowed")
        # Preserve query string from the original request.
        qs = request.url.query
        target = f"https://{upstream_host}/{path}"
        if qs:
            target += f"?{qs}"
        try:
            r = requests.get(
                target,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                    ),
                    "Referer": "https://www.aiscore.com/",
                    "Origin": "https://www.aiscore.com",
                    "Accept": request.headers.get("Accept", "*/*"),
                    "Accept-Language": "en-US,en;q=0.9",
                },
                timeout=12,
                stream=False,
            )
        except requests.RequestException as e:
            raise HTTPException(status_code=502, detail=f"Asset fetch failed: {e}")

        # Pass through content type and bytes.
        ct = r.headers.get("Content-Type", "application/octet-stream")

        # Iter 124c — Rewrite hardcoded API base URLs inside JS bundles so
        # the widget's runtime XHR calls flow through our asset proxy
        # rather than hitting `api.thesports01.com` directly (where they
        # would carry our Origin header and be rejected as unauthorized).
        body = r.content
        if "javascript" in ct.lower() or "ecmascript" in ct.lower():
            try:
                text = body.decode("utf-8", errors="ignore")
                for old, new in JS_API_REWRITES.items():
                    text = text.replace(old, new)
                body = text.encode("utf-8")
            except Exception:
                pass

        # Strip headers that would break cross-origin/sandboxed usage.
        return Response(
            content=body,
            status_code=r.status_code,
            media_type=ct,
            headers={
                "Cache-Control": "public, max-age=300",
                "Access-Control-Allow-Origin": "*",
            },
        )

    async def _find_fixture_meta(fixture_id: int):
        """Best-effort lookup of home/away names for a fixture id.

        Tries `db.matches` first, then falls back to the stored stream
        record (which carries home/away from the original add) and
        finally `db.predictions` so live now-playing fixtures (which
        live in a separate API surface) can still be refreshed.
        """
        m = await db.matches.find_one(
            {"fixture_id": int(fixture_id)},
            {"_id": 0, "home_team.name": 1, "away_team.name": 1},
        )
        if m:
            return (
                (m.get("home_team") or {}).get("name", ""),
                (m.get("away_team") or {}).get("name", ""),
            )
        # Fallback 1 — existing stream record (admin or scraped)
        s = await db.streams.find_one(
            {"fixture_id": int(fixture_id)},
            {"_id": 0, "home_team": 1, "away_team": 1},
        )
        if s and (s.get("home_team") or s.get("away_team")):
            return s.get("home_team", "") or "", s.get("away_team", "") or ""
        # Fallback 2 — predictions DB
        p = await db.predictions.find_one(
            {"fixture_id": int(fixture_id)},
            {"_id": 0, "home_team": 1, "away_team": 1},
        )
        if p:
            return p.get("home_team", "") or "", p.get("away_team", "") or ""
        return "", ""

    @router.get("/{fixture_id}")
    async def get_stream(
        fixture_id: int,
        home: Optional[str] = None,
        away: Optional[str] = None,
    ):
        """aiscore-only stream lookup.  Returns the unified envelope
        (`animation_3d` always when scraping succeeds, `live_video` when
        a real broadcast is found)."""
        doc = await get_stored_stream(db, fixture_id)
        if doc and (doc.get("url") or doc.get("live_video_url")):
            return _envelope(fixture_id, doc, doc.get("source", "unknown"))

        # Lazy-fill: if we know who's playing (passed by caller OR
        # resolvable from db) try a one-shot scrape inline so first-time
        # "Watch live" clicks don't show empty state.
        if not home or not away:
            home, away = await _find_fixture_meta(fixture_id)
        if home and away:
            doc = await refresh_aiscore_stream(db, fixture_id, home, away)
            if doc and (doc.get("url") or doc.get("live_video_url")):
                doc = {**doc, "home_team": home, "away_team": away}
                return _envelope(fixture_id, doc, "aiscore")
        return {"available": False, "fixture_id": fixture_id}

    @router.post("/{fixture_id}/refresh")
    async def refresh_stream(
        fixture_id: int,
        home: Optional[str] = None,
        away: Optional[str] = None,
    ):
        if not home or not away:
            home, away = await _find_fixture_meta(fixture_id)
        if not home or not away:
            raise HTTPException(404, "Unknown fixture")
        doc = await refresh_aiscore_stream(db, fixture_id, home, away)
        if not doc:
            return {"refreshed": False, "reason": "no aiscore match found"}
        return {
            "refreshed": True,
            "url": doc["url"],
            "kind": doc["kind"],
            "source": "aiscore",
            "source_url": doc.get("source_url"),
            "live_tracker_url": doc.get("live_tracker_url"),
            "updated_at": doc["updated_at"],
        }

    @router.post("/{fixture_id}/admin")
    async def admin_upsert(
        fixture_id: int,
        payload: AdminStreamIn,
        user=Depends(get_current_user),
    ):
        home_in, away_in = payload.home_team, payload.away_team
        if not home_in or not away_in:
            hf, af = await _find_fixture_meta(fixture_id)
            home_in = home_in or hf
            away_in = away_in or af
        doc = await upsert_admin_stream(
            db,
            fixture_id=fixture_id,
            url=payload.url,
            home_team=home_in,
            away_team=away_in,
            notes=payload.notes or "",
        )
        logger.info(
            f"admin stream upsert: fixture={fixture_id} by user={user.get('id')}"
        )
        return {"ok": True, "stream": doc}

    @router.delete("/{fixture_id}/admin")
    async def admin_delete(fixture_id: int, user=Depends(get_current_user)):
        deleted = await delete_admin_stream(db, fixture_id)
        return {"deleted": deleted}

    @router.get("/admin/all")
    async def admin_list(user=Depends(get_current_user)):
        items = await db.streams.find(
            {"source": "admin"}, {"_id": 0}
        ).sort("updated_at", -1).to_list(200)
        return {"count": len(items), "items": items}

    return router
