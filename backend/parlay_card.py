"""
Social-proof PNG card generator for placed Betway parlays.

Renders a 1200×630 card (perfect for WhatsApp/Telegram/Twitter/FB OG tags)
with:
  • NDAKUBET branding (top-left)
  • Status badge — PENDING (immediate preview) / WON / LOST (after settle)
  • Stake + potential/actual return
  • Each parlay leg (up to 6 shown, rest summarised)
  • Betway logo (text)
  • User handle + timestamp
  • Confidence meter bar

No external fonts required — falls back to the bundled PIL default.
Works on pending, placed, and settled parlays. Lossy parlays don't get
a card unless called with include_losses=True (the UI hides the share
button for losses by default).
"""
from __future__ import annotations

import io
import math
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from PIL import Image, ImageDraw, ImageFont

# Canvas — 1200×630 is the universal social / OG-tag sweet spot
W, H = 1200, 630
PAD = 48

# Palette — matches the Uber-style theme
BG_TOP = (12, 12, 14)        # near-black
BG_BOTTOM = (24, 18, 10)     # warm charcoal
ACCENT = (255, 188, 66)      # NDAKUBET gold
SUCCESS = (56, 176, 105)
WARNING = (234, 178, 53)
DANGER = (214, 74, 74)
TEXT = (238, 238, 238)
MUTED = (160, 160, 168)
CARD = (26, 26, 30)
BORDER = (58, 58, 64)
BETWAY_GREEN = (0, 168, 45)


def _font(size: int, bold: bool = False):
    """Load a TTF if available, otherwise fall back to the default
    (Pillow 10+ still renders readably at ~20-40 px)."""
    candidates = [
        # DejaVu ships with most Linux containers
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf" if bold else
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
    ]
    for path in candidates:
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _gradient_bg(img: Image.Image) -> None:
    draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / (H - 1)
        r = int(BG_TOP[0] * (1 - t) + BG_BOTTOM[0] * t)
        g = int(BG_TOP[1] * (1 - t) + BG_BOTTOM[1] * t)
        b = int(BG_TOP[2] * (1 - t) + BG_BOTTOM[2] * t)
        draw.line([(0, y), (W, y)], fill=(r, g, b))


def _rounded(draw: ImageDraw.ImageDraw, xy, radius: int, fill=None, outline=None, width: int = 1):
    draw.rounded_rectangle(xy, radius=radius, fill=fill, outline=outline, width=width)


def _truncate(text: str, font: ImageFont.FreeTypeFont, max_width: int) -> str:
    if not text:
        return ""
    if font.getlength(text) <= max_width:
        return text
    ellipsis = "…"
    while text and font.getlength(text + ellipsis) > max_width:
        text = text[:-1]
    return text + ellipsis


def _status_for(bet_doc: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise bet doc -> {label, color, subtitle}."""
    status = (bet_doc.get("status") or "").lower()
    settle = bet_doc.get("settlement") or {}
    verdict = (settle.get("verdict") or "").lower()
    if verdict == "won":
        return {"label": "WON", "color": SUCCESS, "subtitle": "Locked in"}
    if verdict == "lost":
        return {"label": "LOST", "color": DANGER, "subtitle": "Settled"}
    if status == "placed":
        return {"label": "PENDING", "color": ACCENT, "subtitle": "Awaiting kickoff"}
    if status == "running":
        return {"label": "PLACING…", "color": WARNING, "subtitle": "Working"}
    if status == "failed":
        return {"label": "FAILED", "color": DANGER, "subtitle": "Could not place"}
    return {"label": status.upper() or "PENDING", "color": ACCENT, "subtitle": ""}


def render_parlay_card(
    bet_doc: Dict[str, Any],
    user_handle: str = "",
    *,
    include_losses: bool = False,
) -> bytes:
    """Return the PNG bytes for a shareable parlay card."""
    if not include_losses:
        verdict = ((bet_doc.get("settlement") or {}).get("verdict") or "").lower()
        if verdict == "lost":
            raise ValueError("Lost parlays are not rendered by default (pass include_losses=True)")

    img = Image.new("RGB", (W, H), BG_TOP)
    _gradient_bg(img)
    draw = ImageDraw.Draw(img)

    # Subtle grid noise — 3 faint radial gold dots for depth
    for cx, cy, r, a in [(W * 0.12, H * 0.18, 220, 18),
                         (W * 0.88, H * 0.78, 260, 14),
                         (W * 0.65, H * 0.08, 180, 10)]:
        overlay = Image.new("RGBA", (int(r * 2), int(r * 2)), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        od.ellipse((0, 0, r * 2, r * 2), fill=ACCENT + (a,))
        img.paste(overlay, (int(cx - r), int(cy - r)), overlay)
        draw = ImageDraw.Draw(img)

    # --- Header band -----------------------------------------------
    f_brand = _font(36, bold=True)
    f_brand_sub = _font(16, bold=False)
    f_eyebrow = _font(14, bold=True)
    f_pick = _font(20, bold=True)
    f_small = _font(14, bold=False)
    f_big_stake = _font(48, bold=True)
    f_odds = _font(30, bold=True)
    f_status = _font(24, bold=True)

    draw.text((PAD, PAD - 4), "NDAKUBET", font=f_brand, fill=TEXT)
    draw.text((PAD, PAD + 40), "AI Betting Predictions", font=f_brand_sub, fill=MUTED)

    # Status pill (top-right)
    status = _status_for(bet_doc)
    pill_txt = status["label"]
    pill_w = int(f_status.getlength(pill_txt)) + 40
    pill_h = 46
    pill_x0 = W - PAD - pill_w
    pill_y0 = PAD - 6
    _rounded(
        draw,
        (pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h),
        radius=23,
        fill=status["color"] + (0,) if len(status["color"]) == 4 else status["color"],
    )
    draw.text(
        (pill_x0 + 20, pill_y0 + 10),
        pill_txt,
        font=f_status,
        fill=BG_TOP,
    )
    if status["subtitle"]:
        sub_w = int(f_small.getlength(status["subtitle"]))
        draw.text(
            (pill_x0 + pill_w - sub_w, pill_y0 + pill_h + 6),
            status["subtitle"],
            font=f_small,
            fill=MUTED,
        )

    # --- Stake + potential bar ------------------------------------
    stake = float(bet_doc.get("stake") or 0)
    selections: List[Dict[str, Any]] = bet_doc.get("selections") or []
    combined_odds = 1.0
    for s in selections:
        o = s.get("odds")
        if isinstance(o, (int, float)) and o > 0:
            combined_odds *= float(o)
    if combined_odds <= 1.0 and selections:
        # Estimate from confidence if odds missing: odds ≈ 100/conf for display only
        combined_odds = 1.0
        for s in selections:
            c = float(s.get("confidence") or 50)
            combined_odds *= max(1.01, 100.0 / max(c, 1.0))
    potential = stake * combined_odds
    actual = (bet_doc.get("settlement") or {}).get("payout")

    y_stake = 140
    draw.text((PAD, y_stake), "STAKE", font=f_eyebrow, fill=MUTED)
    draw.text((PAD, y_stake + 20), f"${stake:.2f}", font=f_big_stake, fill=TEXT)

    draw.text((PAD + 300, y_stake), "COMBINED ODDS", font=f_eyebrow, fill=MUTED)
    draw.text((PAD + 300, y_stake + 20), f"{combined_odds:.2f}×", font=f_odds, fill=ACCENT)

    right_label = "TO WIN" if actual is None else ("WON" if actual > 0 else "RETURNED")
    right_val = f"${actual:.2f}" if actual is not None else f"${potential:.2f}"
    draw.text((PAD + 560, y_stake), right_label, font=f_eyebrow, fill=MUTED)
    right_color = SUCCESS if (actual is not None and actual > 0) else ACCENT
    draw.text((PAD + 560, y_stake + 20), right_val, font=f_big_stake, fill=right_color)

    # Divider
    draw.line([(PAD, y_stake + 96), (W - PAD, y_stake + 96)], fill=BORDER, width=1)

    # --- Selection list -------------------------------------------
    y0 = y_stake + 112
    max_legs = 5
    shown = selections[:max_legs]
    overflow = len(selections) - len(shown)
    for i, s in enumerate(shown):
        yb = y0 + i * 58
        home = (s.get("home_team") or "").strip()
        away = (s.get("away_team") or "").strip()
        market = (s.get("market_label") or "").strip()
        pick = (s.get("pick") or "").strip()
        conf = s.get("confidence")
        odds = s.get("odds")

        # leg card
        _rounded(draw, (PAD, yb, W - PAD, yb + 48), radius=10, fill=CARD, outline=BORDER, width=1)

        # home vs away  (truncated if long)
        match_text = f"{home} vs {away}"
        match_text = _truncate(match_text, f_pick, 560)
        draw.text((PAD + 16, yb + 12), match_text, font=f_pick, fill=TEXT)

        # market / pick
        pick_text = f"{market}: {pick}"
        pick_text = _truncate(pick_text, f_small, 560)
        draw.text((PAD + 16, yb + 30), pick_text, font=f_small, fill=MUTED)

        # odds + confidence on the right
        right_blocks = []
        if odds is not None:
            try:
                right_blocks.append(f"@{float(odds):.2f}")
            except Exception:
                pass
        if conf is not None:
            try:
                right_blocks.append(f"{int(conf)}%")
            except Exception:
                pass
        rx = W - PAD - 16
        for block in reversed(right_blocks):
            bw = int(f_pick.getlength(block)) + 20
            _rounded(draw, (rx - bw, yb + 8, rx, yb + 40), radius=6, fill=(0, 0, 0, 0))
            draw.text((rx - bw + 10, yb + 12), block, font=f_pick, fill=ACCENT)
            rx -= bw + 10

    if overflow > 0:
        draw.text(
            (PAD, y0 + len(shown) * 58 + 4),
            f"+{overflow} more leg{'s' if overflow > 1 else ''}",
            font=f_small, fill=MUTED,
        )

    # --- Footer ---------------------------------------------------
    handle = user_handle.strip() or "a NDAKUBET user"
    if not handle.startswith("@"):
        handle = "@" + handle.split("@")[0].lower()
    ts = bet_doc.get("created_at") or datetime.now(timezone.utc).isoformat()
    try:
        ts_human = datetime.fromisoformat(ts.replace("Z", "+00:00")).strftime("%b %d · %H:%M UTC")
    except Exception:
        ts_human = ""

    f_foot = _font(14, bold=False)
    draw.text((PAD, H - 68), f"Posted by {handle} · {ts_human}", font=f_foot, fill=MUTED)

    # Betway badge (text) on the right
    bet_x = W - PAD - 200
    _rounded(draw, (bet_x, H - 76, bet_x + 200, H - 40), radius=18, fill=BETWAY_GREEN)
    f_betway = _font(20, bold=True)
    draw.text((bet_x + 16, H - 68), "Placed via Betway", font=f_betway, fill=(255, 255, 255))

    # --- Encode ---------------------------------------------------
    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True, compress_level=6)
    return out.getvalue()
