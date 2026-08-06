"""Iter 145m — Public sharable Track Record snapshot URLs.

GET /api/share/track-record/{date}        → JSON snapshot for the share page
GET /api/share/track-record/{date}/og.png → 1200×630 OG image for social

Anonymous-accessible (no auth) so the cards travel well in social feeds.
"""
import io
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Response
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger(__name__)


def _fmt_pct(n: Optional[float], digits: int = 1) -> str:
    if n is None:
        return "—"
    return f"{n:.{digits}f}%"


async def _load_share_snapshot(db, date_iso: str) -> Dict[str, Any]:
    """Compose the public snapshot doc for a given date.

    Pulls from `daily_archive` (auto-backfilled via Iter 145f/j) so we
    re-use the same data the History page renders.  Strips out PII
    risk: only league/team names + market predictions + hit/miss.
    """
    from daily_archive import get_archive_day
    doc = await get_archive_day(db, date_iso)
    if not doc or not doc.get("predictions"):
        raise HTTPException(status_code=404, detail=f"No predictions archived for {date_iso}")

    summary = doc.get("summary") or {}
    preds = doc.get("predictions") or []
    # Top 5 settled fixtures by hit rate.
    leaderboard: List[Dict[str, Any]] = []
    for p in preds:
        markets = p.get("markets") or []
        settled = sum(1 for m in markets if m.get("outcome") in (True, False))
        if settled == 0:
            continue
        won = sum(1 for m in markets if m.get("outcome") is True)
        leaderboard.append({
            "home": p.get("home_team"),
            "away": p.get("away_team"),
            "league": p.get("league_name"),
            "country": p.get("league_country"),
            "settled": settled,
            "won": won,
            "hit_rate": round(won * 100.0 / settled, 1) if settled else None,
            "markets": [
                {
                    "market_type": m.get("market_type"),
                    "prediction": m.get("prediction"),
                    "confidence": m.get("confidence"),
                    "outcome": m.get("outcome"),
                }
                for m in markets
                if m.get("outcome") in (True, False)
            ],
        })
    leaderboard.sort(key=lambda x: (-(x["hit_rate"] or 0), -x["settled"]))

    return {
        "date": date_iso,
        "summary": summary,
        "leaderboard": leaderboard[:5],
        "total_fixtures": summary.get("fixtures_total", len(preds)),
        "settled_fixtures": summary.get("fixtures_settled"),
        "markets_graded": summary.get("markets_graded"),
        "markets_correct": summary.get("markets_correct"),
        "hit_rate": summary.get("hit_rate"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _draw_og_image(snapshot: Dict[str, Any]) -> bytes:
    """Render a 1200×630 social card for the snapshot."""
    W, H = 1200, 630
    img = Image.new("RGB", (W, H), color=(13, 17, 23))
    draw = ImageDraw.Draw(img)

    # Fonts — fall back to PIL default if no system font.
    try:
        font_title = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 70)
        font_h2 = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 42)
        font_pct = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 180)
        font_body = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 30)
        font_small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 22)
    except OSError:
        font_title = ImageFont.load_default()
        font_h2 = ImageFont.load_default()
        font_pct = ImageFont.load_default()
        font_body = ImageFont.load_default()
        font_small = ImageFont.load_default()

    # Header
    draw.rectangle([0, 0, W, 90], fill=(20, 27, 38))
    draw.text((48, 18), "NDAKUBET", fill=(56, 189, 248), font=font_title)
    draw.text((48, 32), " · Track Record", fill=(148, 163, 184), font=font_h2)

    # Date
    try:
        d = datetime.fromisoformat(snapshot["date"]).strftime("%A, %B %d, %Y")
    except Exception:
        d = snapshot["date"]
    draw.text((48, 110), d, fill=(226, 232, 240), font=font_h2)

    # Big hit rate.
    hr = snapshot.get("hit_rate")
    hr_str = _fmt_pct(hr, 1) if hr is not None else "—"
    tone = (16, 185, 129) if (hr or 0) >= 65 else (250, 204, 21) if (hr or 0) >= 50 else (244, 63, 94)
    draw.text((48, 180), hr_str, fill=tone, font=font_pct)
    draw.text((48, 400), "hit rate", fill=(148, 163, 184), font=font_h2)

    # Right column stats
    sx = 700
    sy = 200
    stats = [
        ("FIXTURES", str(snapshot.get("total_fixtures") or 0)),
        ("SETTLED", str(snapshot.get("settled_fixtures") or 0)),
        ("MARKETS GRADED", str(snapshot.get("markets_graded") or 0)),
        ("CORRECT", str(snapshot.get("markets_correct") or 0)),
    ]
    for i, (label, value) in enumerate(stats):
        row_y = sy + i * 60
        draw.text((sx, row_y), label, fill=(148, 163, 184), font=font_small)
        draw.text((sx + 280, row_y - 6), value, fill=(226, 232, 240), font=font_h2)

    # Footer strip
    draw.rectangle([0, H - 60, W, H], fill=(20, 27, 38))
    draw.text((48, H - 48), "ndakubet.com/share/" + snapshot["date"], fill=(148, 163, 184), font=font_body)
    draw.text((W - 320, H - 48), "Proof, not promises.", fill=(56, 189, 248), font=font_body)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def build_share_router(db) -> APIRouter:
    router = APIRouter(prefix="/share", tags=["share"])

    @router.get("/track-record/{date}")
    async def track_record_snapshot(date: str):
        return await _load_share_snapshot(db, date)

    @router.get("/track-record/{date}/og.png")
    async def track_record_og(date: str):
        snapshot = await _load_share_snapshot(db, date)
        png_bytes = _draw_og_image(snapshot)
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={
                # 12h CDN cache — content is immutable for past dates;
                # for today it'll refresh as outcomes settle.
                "Cache-Control": "public, max-age=43200",
            },
        )

    return router
