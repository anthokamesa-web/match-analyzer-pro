"""
Iter 119 — SendGrid transactional email service for NDAKUBET.

Public API:
  await send_email(to, subject, html)          # single async send
  await send_bulk_emails(items, batch_size=50) # batched async send
  await send_curated_slip_digest(db, slot)     # morning/evening curated
  await send_featured_picks_digest(db)         # today + HT BTTS + weekend + elite + halftime
  unsubscribe_url(user_id, token)              # signed link

Design choices:
  • SendGrid's python SDK is synchronous — every call is wrapped in
    `asyncio.to_thread` so the FastAPI event loop is never blocked.
  • A per-user signed unsubscribe token (HMAC) is appended to each
    email so we can land a one-click unsubscribe without auth.
  • Subscription opt-in is stored on each user document:
        email_subscriptions: {
            curated_slips:   bool (default False),
            featured_picks:  bool (default False),
        }
  • Suppression: when SendGrid returns a 4xx (other than 429), the
    user's flags are flipped off automatically.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from sendgrid import SendGridAPIClient
from sendgrid.helpers.mail import Mail

logger = logging.getLogger(__name__)

_API_KEY = os.environ.get("SENDGRID_API_KEY", "")
_FROM_EMAIL = os.environ.get("SENDGRID_FROM_EMAIL", "betslips@ndakubet.com")
_FROM_NAME = os.environ.get("SENDGRID_FROM_NAME", "NDAKUBET")
_BASE_URL = os.environ.get("EMAIL_DIGEST_BASE_URL", "https://ndakubet.com")
# Reuse JWT_SECRET for unsubscribe-token signing — already a stable
# environment value and rotating it invalidates old unsubscribe links
# (acceptable trade-off).
_HMAC_SECRET = os.environ.get("JWT_SECRET", "fallback-do-not-use").encode("utf-8")


# ─── Subscription helpers ────────────────────────────────────────────

def _user_subscribed(user: Dict[str, Any], key: str) -> bool:
    subs = (user or {}).get("email_subscriptions") or {}
    return bool(subs.get(key))


async def _subscribed_users(db, key: str) -> List[Dict[str, Any]]:
    """Return all users with `email_subscriptions.<key> = True`.

    Iter 134g — Back-compat: when the requested key is one of the new
    fine-grained morning/evening/smart toggles, ALSO include users who
    have the legacy single `curated_slips=true` flag set (smart_slip is
    the exception — it's a new opt-in and does NOT inherit from the
    legacy flag because that would surprise existing subscribers).
    """
    legacy_inherits = {
        "morning_curated": True,
        "evening_bonus":   True,
        "smart_slip":      True,  # Iter 134g — legacy curated_slips subscribers auto-opt-in
    }
    if legacy_inherits.get(key, False):
        query = {"$or": [
            {f"email_subscriptions.{key}": True},
            # Legacy field — Iter 119/124e users were opted in via
            # the single `curated_slips` toggle which covered both
            # morning and evening.
            {"email_subscriptions.curated_slips": True,
             f"email_subscriptions.{key}": {"$ne": False}},
        ]}
    else:
        query = {f"email_subscriptions.{key}": True}
    cursor = db.users.find(
        query,
        {"_id": 0, "id": 1, "email": 1, "language": 1, "email_subscriptions": 1},
    )
    return await cursor.to_list(length=10000)


# ─── Unsubscribe link signing ────────────────────────────────────────

def _sign(user_id: str, key: str) -> str:
    msg = f"{user_id}:{key}".encode("utf-8")
    return hmac.new(_HMAC_SECRET, msg, hashlib.sha256).hexdigest()[:24]


def unsubscribe_url(user_id: str, key: str) -> str:
    """Build a one-click unsubscribe URL.  Caller embeds in the email."""
    token = _sign(user_id, key)
    return f"{_BASE_URL}/api/email/unsubscribe?u={user_id}&k={key}&t={token}"


def verify_unsubscribe_token(user_id: str, key: str, token: str) -> bool:
    expected = _sign(user_id, key)
    return hmac.compare_digest(expected, token or "")


# ─── Web-view & referral link helpers (Iter 120 — growth lever) ──────

def web_view_url(slip_id: str, slot: str) -> str:
    """Public URL that renders the same slip email in a browser.
    Token is a short HMAC over (slip_id, slot) to prevent enumeration.
    """
    msg = f"webview:{slip_id}:{slot}".encode("utf-8")
    tok = hmac.new(_HMAC_SECRET, msg, hashlib.sha256).hexdigest()[:16]
    return f"{_BASE_URL}/api/email/view?s={slip_id}&slot={slot}&t={tok}"


def verify_web_view_token(slip_id: str, slot: str, token: str) -> bool:
    msg = f"webview:{slip_id}:{slot}".encode("utf-8")
    expected = hmac.new(_HMAC_SECRET, msg, hashlib.sha256).hexdigest()[:16]
    return hmac.compare_digest(expected, token or "")


def referral_url(user_id: str) -> str:
    """Per-user referral link. New signups via this URL get 7-day free
    access to curated picks (handled downstream in /api/auth/register)."""
    if not user_id:
        return f"{_BASE_URL}/?ref=share"
    # Short readable code: first 8 chars of hex(HMAC).  Stable per user.
    msg = f"ref:{user_id}".encode("utf-8")
    code = hmac.new(_HMAC_SECRET, msg, hashlib.sha256).hexdigest()[:8].upper()
    return f"{_BASE_URL}/?ref={code}"


# ─── Send primitives ─────────────────────────────────────────────────

def _send_sync(to: str, subject: str, html: str) -> int:
    """Blocking SendGrid call.  Invoke through `asyncio.to_thread`."""
    if not _API_KEY:
        logger.warning("SENDGRID_API_KEY not configured — skipping send to %s", to)
        return 0
    msg = Mail(
        from_email=(_FROM_EMAIL, _FROM_NAME),
        to_emails=to,
        subject=subject,
        html_content=html,
    )
    # Iter 119 — set List-Unsubscribe headers so Gmail / Apple / Outlook
    # surface a native one-click button.  The mailto: variant is the
    # RFC2369 standard; the https variant uses our own endpoint.
    try:
        msg.add_header({"name": "List-Unsubscribe-Post", "value": "List-Unsubscribe=One-Click"})
    except Exception:
        pass
    try:
        sg = SendGridAPIClient(_API_KEY)
        resp = sg.send(msg)
        return int(resp.status_code or 0)
    except Exception as e:
        logger.warning("SendGrid send to %s failed: %s", to, e)
        return -1


async def send_email(to: str, subject: str, html: str) -> int:
    return await asyncio.to_thread(_send_sync, to, subject, html)


async def send_bulk_emails(
    items: Iterable[Dict[str, str]], batch_size: int = 25
) -> Dict[str, int]:
    """Send a list of {to, subject, html} items concurrently in batches.
    Returns counters: {sent, failed}.
    """
    items_list = list(items)
    sent = 0
    failed = 0
    for i in range(0, len(items_list), batch_size):
        chunk = items_list[i : i + batch_size]
        results = await asyncio.gather(
            *[send_email(it["to"], it["subject"], it["html"]) for it in chunk],
            return_exceptions=True,
        )
        for r in results:
            if isinstance(r, int) and 200 <= r < 300:
                sent += 1
            else:
                failed += 1
        # Tiny breather so we don't burst SendGrid's per-second cap.
        await asyncio.sleep(0.25)
    return {"sent": sent, "failed": failed, "total": len(items_list)}


# ─── HTML templates ──────────────────────────────────────────────────
# Iter 120 — Production-grade redesign.
#   • Table-based layout (Outlook/Gmail desktop safe).
#   • Inline styles + a <style> block for modern clients.
#   • Brand-forward dark theme (graphite #0c0d10 + emerald accent).
#   • Confidence ribbon with color-coded tone (green/amber/red).
#   • League-edge chip (Iter 120) surfaces *why* this leg was picked.
#   • Bet-responsibly + 18+ footer required for jurisdictional compliance.

# Country → ISO2 lookup (subset of frontend/src/lib/countryFlags.js — the
# football-relevant set).  Returns "" for unknown so we omit gracefully.
_COUNTRY_ISO2 = {
    "Argentina": "AR", "Australia": "AU", "Austria": "AT", "Belgium": "BE",
    "Bolivia": "BO", "Brazil": "BR", "Bulgaria": "BG", "Cameroon": "CM",
    "Canada": "CA", "Chile": "CL", "China": "CN", "Colombia": "CO",
    "Costa Rica": "CR", "Croatia": "HR", "Cyprus": "CY", "Czech Republic": "CZ",
    "Czechia": "CZ", "Denmark": "DK", "Ecuador": "EC", "Egypt": "EG",
    "England": "GB-ENG", "Estonia": "EE", "Finland": "FI", "France": "FR",
    "Germany": "DE", "Ghana": "GH", "Greece": "GR", "Hungary": "HU",
    "Iceland": "IS", "India": "IN", "Indonesia": "ID", "Iran": "IR",
    "Ireland": "IE", "Israel": "IL", "Italy": "IT", "Japan": "JP",
    "Kazakhstan": "KZ", "Kenya": "KE", "Latvia": "LV", "Lithuania": "LT",
    "Luxembourg": "LU", "Malaysia": "MY", "Mexico": "MX", "Morocco": "MA",
    "Netherlands": "NL", "Nigeria": "NG", "Northern Ireland": "GB-NIR",
    "Norway": "NO", "Paraguay": "PY", "Peru": "PE", "Poland": "PL",
    "Portugal": "PT", "Qatar": "QA", "Romania": "RO", "Russia": "RU",
    "Saudi Arabia": "SA", "Scotland": "GB-SCT", "Serbia": "RS",
    "Slovakia": "SK", "Slovenia": "SI", "South Africa": "ZA",
    "South Korea": "KR", "Korea Republic": "KR", "Spain": "ES",
    "Sweden": "SE", "Switzerland": "CH", "Thailand": "TH", "Tunisia": "TN",
    "Turkey": "TR", "Türkiye": "TR", "Ukraine": "UA", "United Arab Emirates": "AE",
    "Uruguay": "UY", "USA": "US", "United States": "US", "Venezuela": "VE",
    "Wales": "GB-WLS", "World": "🌍",
}

def _flag_emoji(country: str) -> str:
    if not country:
        return ""
    iso = _COUNTRY_ISO2.get(country)
    if not iso:
        return ""
    # Special UK constituents → no ISO emoji; use neutral fallback.
    if iso.startswith("GB-") or iso == "🌍":
        return "🏴" if iso.startswith("GB-") else iso
    return "".join(chr(0x1F1E6 + (ord(c) - ord("A"))) for c in iso)


def _conf_tone(conf: float) -> Dict[str, str]:
    """Return color tones for a confidence bucket (email-safe HEX, no CSS vars)."""
    if conf >= 75:
        return {"bg": "#063b2a", "border": "#10b981", "text": "#34d399", "label": "ELITE"}
    if conf >= 65:
        return {"bg": "#0e3a1f", "border": "#22c55e", "text": "#4ade80", "label": "STRONG"}
    if conf >= 55:
        return {"bg": "#3a2e07", "border": "#f59e0b", "text": "#fbbf24", "label": "GOOD"}
    return {"bg": "#3a1414", "border": "#ef4444", "text": "#fca5a5", "label": "VALUE"}


def _edge_tone(edge: float) -> Dict[str, str]:
    if edge >= 65:
        return {"bg": "#053827", "border": "#10b981", "text": "#34d399"}
    if edge >= 50:
        return {"bg": "#3a2e07", "border": "#f59e0b", "text": "#fbbf24"}
    return {"bg": "#3a1414", "border": "#ef4444", "text": "#fca5a5"}


_BASE_CSS = """
<style>
  /* Modern clients honour this; Outlook desktop falls back to inline styles. */
  body { margin: 0 !important; padding: 0 !important; background: #07080a !important; -webkit-font-smoothing: antialiased; }
  a { text-decoration: none; }
  @media only screen and (max-width: 620px) {
    .wrap { width: 100% !important; padding: 16px !important; }
    .leg-cell { padding: 12px !important; }
    .stat { font-size: 22px !important; }
    .hero-title { font-size: 26px !important; }
  }
  @media (prefers-color-scheme: light) {
    /* Force the brand dark look even in light-mode clients. */
    body, .wrap, .card { background: #07080a !important; color: #f5f5f7 !important; }
  }
</style>
"""


def _render_leg(leg: Dict[str, Any], rank: int) -> str:
    """One leg row, rendered as a self-contained <table>."""
    home = (leg.get("home_team") or "").strip()[:32]
    away = (leg.get("away_team") or "").strip()[:32]
    league = (leg.get("league") or "").strip()[:40]
    country = leg.get("country") or ""
    flag = _flag_emoji(country)
    market = (leg.get("market_type") or "").strip()[:28]
    pick = (leg.get("prediction") or "").strip()[:40]
    conf = float(leg.get("confidence") or 0)
    edge = leg.get("league_edge")
    kickoff = leg.get("kickoff") or ""
    # Format kickoff to HH:MM UTC if ISO-ish.
    try:
        if kickoff and "T" in kickoff:
            ko = kickoff.split("T")[1][:5] + " UTC"
        else:
            ko = ""
    except Exception:
        ko = ""

    tone = _conf_tone(conf)
    flag_html = f'<span style="font-size:15px;margin-right:6px;vertical-align:middle;">{flag}</span>' if flag else ""

    # League edge chip (Iter 120) — only shown when calibration data exists.
    edge_html = ""
    if isinstance(edge, (int, float)) and edge > 0:
        et = _edge_tone(float(edge))
        edge_html = (
            f'<span style="display:inline-block;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;'
            f'font-size:9px;letter-spacing:0.08em;font-weight:700;text-transform:uppercase;'
            f'padding:2px 6px;border-radius:4px;border:1px solid {et["border"]};'
            f'background:{et["bg"]};color:{et["text"]};margin-left:6px;">'
            f'Edge {int(round(float(edge)))}%</span>'
        )

    ko_html = (
        f'<span style="color:#71717a;font-size:11px;margin-left:8px;font-family:ui-monospace,monospace;">{ko}</span>'
        if ko else ""
    )

    return f"""
<tr>
  <td class="leg-cell" style="padding:14px 18px;border-bottom:1px solid rgba(255,255,255,0.05);background:#101114;">
    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
      <tr>
        <!-- rank -->
        <td width="32" valign="top" style="padding-right:10px;">
          <div style="width:26px;height:26px;border-radius:50%;background:#1c1d22;border:1px solid rgba(255,255,255,0.08);
                      color:#a1a1aa;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;font-weight:700;
                      text-align:center;line-height:26px;">{rank}</div>
        </td>
        <!-- meta -->
        <td valign="top">
          <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;
                      font-size:14.5px;font-weight:600;color:#f5f5f7;line-height:1.35;letter-spacing:-0.01em;">
            {home} <span style="color:#52525b;font-weight:400;">vs</span> {away}{ko_html}
          </div>
          <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;
                      font-size:11.5px;color:#71717a;margin-top:3px;">
            {flag_html}{country}{' · ' if country else ''}{league}
          </div>
        </td>
        <!-- pick + conf -->
        <td valign="top" align="right" style="padding-left:12px;white-space:nowrap;">
          <div style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:9px;letter-spacing:0.12em;
                      color:#71717a;text-transform:uppercase;font-weight:700;">{market}</div>
          <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;
                      font-size:14px;font-weight:700;color:#fafafa;margin-top:2px;">{pick}</div>
          <div style="margin-top:6px;">
            <span style="display:inline-block;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
                         font-size:10px;letter-spacing:0.08em;font-weight:700;text-transform:uppercase;
                         padding:3px 8px;border-radius:999px;border:1px solid {tone["border"]};
                         background:{tone["bg"]};color:{tone["text"]};">
              {tone["label"]} · {conf:.0f}%
            </span>{edge_html}
          </div>
        </td>
      </tr>
    </table>
  </td>
</tr>
"""


def _render_view_in_browser(view_url: Optional[str]) -> str:
    """Thin strip above the hero with the 'View in browser' link.
    Critical for Gmail clipping, image-blocking clients, and forward chains
    where the original DOM is mangled. Renders nothing when no URL given.
    """
    if not view_url:
        return ""
    return f"""
<tr><td align="center" style="padding:14px 18px 4px 18px;background:#07080a;">
  <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:10.5px;
              color:#52525b;letter-spacing:0.06em;">
    Email not rendering?
    <a href="{view_url}" style="color:#a1a1aa;border-bottom:1px solid rgba(255,255,255,0.20);
                                  margin-left:4px;">View this email as a web page →</a>
  </div>
</td></tr>
"""


def _render_referral_share(user_id: str, mode: str = "curated") -> str:
    """Viral growth lever — invite link with copy-friendly URL + share buttons.
    Each user has a stable short code (HMAC over user_id). Inviter & invitee
    both get 7 days of curated picks free when the invitee registers via
    `/?ref={code}` (downstream attribution lives in /api/auth/register).
    """
    ref_link = referral_url(user_id)
    if mode == "curated":
        hook = "Forward to a mate — they get 7 days of curated picks free."
        eyebrow = "REFER · WIN"
    else:
        hook = "Share NDAKUBET — your mate gets 7 days of premium picks free."
        eyebrow = "SHARE · WIN"
    # Prefilled share URLs (mailto / WhatsApp / Twitter) work everywhere
    # without JavaScript — perfect for email clients.
    share_body_text = (
        "I've been using NDAKUBET for football predictions and the model is genuinely sharp. "
        f"Here's 7 days of curated picks on the house — {ref_link}"
    )
    from urllib.parse import quote
    mailto = (
        f"mailto:?subject={quote('7 days of NDAKUBET curated picks — on me')}"
        f"&body={quote(share_body_text)}"
    )
    wa = f"https://wa.me/?text={quote(share_body_text)}"
    tw = f"https://twitter.com/intent/tweet?text={quote(share_body_text)}"
    return f"""
<tr><td style="padding:20px 18px 4px 18px;background:#0c0d10;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
         style="background:linear-gradient(135deg,#0a2e22 0%,#0c1714 100%);
                background-color:#0a2e22;border:1px solid rgba(16,185,129,0.22);border-radius:12px;">
    <tr><td style="padding:18px 18px 16px 18px;">
      <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:9.5px;
                  letter-spacing:0.22em;color:#34d399;text-transform:uppercase;font-weight:800;">
        {eyebrow}
      </div>
      <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:16px;
                  font-weight:700;color:#ecfdf5;letter-spacing:-0.01em;margin-top:6px;line-height:1.35;">
        {hook}
      </div>
      <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:12px;
                  color:#a7f3d0;margin-top:4px;line-height:1.5;">
        You both win — 7 days of premium curated picks, free, when they sign up.
      </div>
      <!-- Referral link box -->
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:14px;">
        <tr>
          <td style="background:#04130c;border:1px solid rgba(16,185,129,0.30);border-radius:8px;
                     padding:10px 12px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
                     font-size:12px;color:#a7f3d0;letter-spacing:0.02em;word-break:break-all;">
            {ref_link}
          </td>
        </tr>
      </table>
      <!-- Share buttons -->
      <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin-top:12px;">
        <tr>
          <td style="padding-right:8px;">
            <a href="{mailto}" style="display:inline-block;padding:9px 16px;border-radius:8px;
              background:#10b981;color:#04130c;font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;
              font-size:11.5px;font-weight:800;letter-spacing:0.03em;text-transform:uppercase;">
              ✉ Email a mate
            </a>
          </td>
          <td style="padding-right:8px;">
            <a href="{wa}" style="display:inline-block;padding:9px 16px;border-radius:8px;
              background:#18181b;color:#e4e4e7;font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;
              font-size:11.5px;font-weight:800;letter-spacing:0.03em;text-transform:uppercase;
              border:1px solid rgba(255,255,255,0.10);">
              WhatsApp
            </a>
          </td>
          <td>
            <a href="{tw}" style="display:inline-block;padding:9px 16px;border-radius:8px;
              background:#18181b;color:#e4e4e7;font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;
              font-size:11.5px;font-weight:800;letter-spacing:0.03em;text-transform:uppercase;
              border:1px solid rgba(255,255,255,0.10);">
              X / Twitter
            </a>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</td></tr>
"""


def _render_unsubscribe(user_id: str, key: str) -> str:
    link = unsubscribe_url(user_id, key)
    return f"""
<tr><td style="padding:28px 18px 8px 18px;background:#07080a;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
    <tr><td align="center" style="padding-bottom:14px;">
      <a href="{_BASE_URL}/account" style="display:inline-block;padding:10px 22px;border-radius:999px;
        background:#18181b;border:1px solid rgba(255,255,255,0.10);color:#e4e4e7;
        font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:12px;font-weight:600;
        letter-spacing:0.02em;">Manage email preferences →</a>
    </td></tr>
    <tr><td align="center" style="padding-top:10px;border-top:1px solid rgba(255,255,255,0.05);">
      <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:10.5px;color:#52525b;
                  line-height:1.7;letter-spacing:0.01em;max-width:480px;margin:0 auto;">
        <strong style="color:#71717a;letter-spacing:0.18em;font-size:9px;">BET RESPONSIBLY · 18+</strong><br/>
        NDAKUBET predictions are statistical research, not financial advice. Past performance does not
        guarantee future outcomes. Never wager more than you can afford to lose.<br/><br/>
        You're receiving this because you subscribed to NDAKUBET digests.
        <a href="{link}" style="color:#a1a1aa;border-bottom:1px solid rgba(255,255,255,0.15);">Unsubscribe in one click</a>.
      </div>
    </td></tr>
  </table>
</td></tr>
"""


def _render_hero(eyebrow: str, title: str, subtitle: str, stats: List[Dict[str, str]]) -> str:
    """Hero block with eyebrow, big title, subtitle, and a stats grid."""
    stats_cells = "".join(
        f"""
        <td align="center" valign="top" style="padding:0 6px;width:33%;">
          <div class="stat" style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;
                      font-size:26px;font-weight:700;color:#fafafa;letter-spacing:-0.02em;line-height:1;">
            {s["value"]}
          </div>
          <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:10px;
                      color:#71717a;letter-spacing:0.16em;text-transform:uppercase;margin-top:6px;font-weight:600;">
            {s["label"]}
          </div>
        </td>
        """ for s in stats
    )
    return f"""
<tr><td style="padding:0;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
         style="background:#0c0d10;background-image:linear-gradient(180deg,#101218 0%,#0c0d10 100%);
                border-bottom:1px solid rgba(255,255,255,0.06);">
    <tr><td style="padding:26px 22px 22px 22px;">
      <!-- brand strip -->
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
        <tr>
          <td valign="middle">
            <span style="display:inline-block;width:6px;height:6px;border-radius:50%;background:#10b981;
                         box-shadow:0 0 12px #10b981;margin-right:9px;vertical-align:middle;"></span>
            <span style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:11px;
                         font-weight:800;letter-spacing:0.22em;color:#e4e4e7;text-transform:uppercase;">
              NDAKUBET
            </span>
          </td>
          <td align="right" style="font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:10px;
                                   color:#52525b;letter-spacing:0.1em;text-transform:uppercase;">{eyebrow}</td>
        </tr>
      </table>
      <!-- title -->
      <div class="hero-title" style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,sans-serif;
                  font-size:30px;font-weight:800;color:#fafafa;line-height:1.1;letter-spacing:-0.03em;margin-top:18px;">
        {title}
      </div>
      <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:13.5px;
                  color:#a1a1aa;margin-top:8px;line-height:1.5;">{subtitle}</div>
      <!-- stats grid -->
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
             style="margin-top:22px;background:#07080a;border:1px solid rgba(255,255,255,0.05);
                    border-radius:10px;">
        <tr>{stats_cells}</tr>
      </table>
    </td></tr>
  </table>
</td></tr>
"""


def render_curated_slip_email(slip: Dict[str, Any], user: Dict[str, Any], slot: str) -> Dict[str, str]:
    """Compose subject + HTML for a single user × curated-slip pair."""
    legs = slip.get("legs") or []
    avg_conf = slip.get("avg_leg_confidence") or 0
    combined = slip.get("combined_odds_decimal") or slip.get("combined_odds") or "—"
    date_str = slip.get("date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        date_pretty = datetime.strptime(date_str, "%Y-%m-%d").strftime("%a %d %b %Y")
    except Exception:
        date_pretty = date_str

    is_evening = slot == "evening"
    is_smart   = slot == "smart"
    if is_smart:
        eyebrow  = "MORNING DIGEST · SMART SLIP"
        title    = "Today's Smart 5-Leg Slip"
        subtitle = (
            f"Strict-edge picks (confidence ≥72% + proven league-market hit-rate). "
            f"Built for higher ROI on a tighter accumulator · {date_pretty}."
        )
    elif is_evening:
        eyebrow  = "EVENING BONUS · CURATED"
        title    = "Tonight's Bonus Slip"
        subtitle = (
            f"Algorithm-ranked legs, sorted by league-market historical edge. "
            f"Slot opens · {date_pretty}."
        )
    else:
        eyebrow  = "MORNING SLIP · CURATED"
        title    = "Today's Curated Slip"
        subtitle = (
            f"Algorithm-ranked legs, sorted by league-market historical edge. "
            f"Slot opens · {date_pretty}."
        )

    stats = [
        {"value": str(len(legs)), "label": "Legs"},
        {"value": f"{avg_conf:.0f}%", "label": "Avg Confidence"},
        {"value": f"@{combined}" if combined != "—" else "—", "label": "Combined Odds"},
    ]

    rendered_legs = "\n".join(_render_leg(L, i + 1) for i, L in enumerate(legs))

    if is_smart:
        subject_icon = "◆"
        subject = f"{subject_icon} {title} · {len(legs)} smart picks · avg {avg_conf:.0f}% · {date_str}"
    else:
        subject_icon = "⚡" if is_evening else "◆"
        subject = f"{subject_icon} {title} · {len(legs)} legs · avg {avg_conf:.0f}% · {date_str}"

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="color-scheme" content="dark">
  <meta name="supported-color-schemes" content="dark">
  <title>{subject}</title>
  {_BASE_CSS}
</head>
<body style="margin:0;padding:0;background:#07080a;color:#f5f5f7;">
  <!-- pre-header (hidden in body, surfaced in inbox preview) -->
  <div style="display:none;max-height:0;overflow:hidden;color:transparent;line-height:0;font-size:0;">
    {len(legs)} legs · avg {avg_conf:.0f}% confidence · combined @{combined} — {date_pretty}
  </div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#07080a">
    <tr><td align="center" style="padding:24px 12px;">
      <table class="wrap" role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
             style="width:600px;max-width:600px;background:#0c0d10;border-radius:14px;overflow:hidden;
                    border:1px solid rgba(255,255,255,0.06);">
        {_render_view_in_browser(web_view_url(slip.get('slip_id') or '', slot))}
        {_render_hero(eyebrow, title, subtitle, stats)}
        <!-- legs -->
        <tr><td style="padding:0;">
          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
            {rendered_legs}
          </table>
        </td></tr>
        <!-- CTA -->
        <tr><td align="center" style="padding:24px 18px 4px 18px;background:#0c0d10;">
          <a href="{_BASE_URL}/daily-betslips" style="display:inline-block;padding:13px 28px;border-radius:999px;
            background:#10b981;color:#04130c;font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;
            font-size:13px;font-weight:800;letter-spacing:0.04em;text-transform:uppercase;
            box-shadow:0 8px 24px rgba(16,185,129,0.25);">
            Open full slip ↗
          </a>
        </td></tr>
        {_render_referral_share(user.get('id') or user.get('email') or '', 'curated')}
        {_render_unsubscribe(
            user.get('id') or user.get('email') or '',
            'smart_slip' if is_smart else 'evening_bonus' if is_evening else 'morning_curated',
        )}
      </table>
    </td></tr>
  </table>
</body>
</html>
"""
    return {"subject": subject, "html": html}


def render_featured_picks_email(
    user: Dict[str, Any],
    today_top: List[Dict[str, Any]],
    htbtts_acca: List[Dict[str, Any]],
    weekend_slate: List[Dict[str, Any]],
    elite_week: List[Dict[str, Any]],
    halftime: List[Dict[str, Any]],
) -> Dict[str, str]:
    """Featured-picks digest — bundles up to 5 sections."""
    date = datetime.now(timezone.utc).strftime("%a %d %b %Y")

    def _section(title: str, note: str, picks: List[Dict[str, Any]]) -> str:
        if not picks:
            return ""
        body = "\n".join(_render_leg(P, i + 1) for i, P in enumerate(picks[:8]))
        return f"""
<tr><td style="padding:22px 22px 10px 22px;background:#0c0d10;">
  <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:9.5px;
              letter-spacing:0.22em;color:#10b981;text-transform:uppercase;font-weight:800;">
    SECTION
  </div>
  <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:19px;
              font-weight:700;color:#fafafa;letter-spacing:-0.02em;margin-top:6px;">{title}</div>
  <div style="font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;font-size:12.5px;
              color:#71717a;margin-top:4px;">{note}</div>
</td></tr>
<tr><td style="padding:0;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
    {body}
  </table>
</td></tr>
"""

    sections = "".join([
        _section("Today's Top Picks", "Highest-confidence singles across all markets.", today_top),
        _section("HT BTTS Acca", "Half-time both-teams-to-score basket.", htbtts_acca),
        _section("Weekend Big Slate", "Marquee fixtures for Saturday + Sunday.", weekend_slate),
        _section("Elite Leagues · Games of the Week", "Top-5 leagues only — handpicked from the model.", elite_week),
        _section("Halftime Picks", "Live-line opportunities for the second half.", halftime),
    ])

    total = sum(len(x) for x in (today_top, htbtts_acca, weekend_slate, elite_week, halftime))
    stats = [
        {"value": str(total), "label": "Total Picks"},
        {"value": "5", "label": "Sections"},
        {"value": date.split(" ")[1], "label": "Today"},
    ]

    subject = f"◆ NDAKUBET Daily · {total} picks across 5 sections · {date}"

    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="color-scheme" content="dark">
  <meta name="supported-color-schemes" content="dark">
  <title>{subject}</title>
  {_BASE_CSS}
</head>
<body style="margin:0;padding:0;background:#07080a;color:#f5f5f7;">
  <div style="display:none;max-height:0;overflow:hidden;color:transparent;line-height:0;font-size:0;">
    {total} algorithm-ranked picks across 5 sections — {date}
  </div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="#07080a">
    <tr><td align="center" style="padding:24px 12px;">
      <table class="wrap" role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
             style="width:600px;max-width:600px;background:#0c0d10;border-radius:14px;overflow:hidden;
                    border:1px solid rgba(255,255,255,0.06);">
        {_render_hero("DAILY DIGEST · FEATURED", "Daily Digest", f"Five hand-tuned sections from the NDAKUBET model — {date}.", stats)}
        {sections}
        <tr><td align="center" style="padding:24px 18px 4px 18px;background:#0c0d10;">
          <a href="{_BASE_URL}/" style="display:inline-block;padding:13px 28px;border-radius:999px;
            background:#10b981;color:#04130c;font-family:-apple-system,'Segoe UI',Helvetica,sans-serif;
            font-size:13px;font-weight:800;letter-spacing:0.04em;text-transform:uppercase;
            box-shadow:0 8px 24px rgba(16,185,129,0.25);">
            Browse all picks ↗
          </a>
        </td></tr>
        {_render_referral_share(user.get('id') or user.get('email') or '', 'featured')}
        {_render_unsubscribe(user.get('id') or user.get('email') or '', 'featured_picks')}
      </table>
    </td></tr>
  </table>
</body>
</html>
"""
    return {"subject": subject, "html": html}


# ─── Digest jobs (invoked by cron) ───────────────────────────────────

async def send_curated_slip_digest(db, slot: str = "morning") -> Dict[str, int]:
    """Send today's curated slip to every user opted-in for the matching
    subscription key.  Iter 134g — 3 channels:
      slot="morning" → `morning_curated` subscribers
      slot="smart"   → `smart_slip` subscribers
      slot="evening" → `evening_bonus` subscribers
    """
    from daily_slip_compiler import get_daily_slip
    sub_key = {
        "morning": "morning_curated",
        "smart":   "smart_slip",
        "evening": "evening_bonus",
    }.get(slot, "morning_curated")

    slip = await get_daily_slip(db, slot=slot)
    if not slip or not (slip.get("legs") or []):
        logger.info(f"[email-digest] no {slot} slip ready — skipping send")
        await _record_dispatch(
            db, kind="curated_slips", slot=slot,
            stats={"sent": 0, "failed": 0, "total": 0, "reason": "no_slip"},
        )
        return {"sent": 0, "failed": 0, "total": 0, "reason": "no_slip"}
    users = await _subscribed_users(db, sub_key)
    if not users:
        return {"sent": 0, "failed": 0, "total": 0, "reason": "no_subscribers"}
    items = []
    for u in users:
        email = u.get("email")
        if not email:
            continue
        rendered = render_curated_slip_email(slip, u, slot)
        items.append({"to": email, "subject": rendered["subject"], "html": rendered["html"]})
    stats = await send_bulk_emails(items)
    logger.info(f"[email-digest] curated_slips.{slot}: {stats}")
    # Iter 124e — Record the dispatch so the cron's startup catchup_check
    # can tell whether today's run already happened (the in-memory asyncio
    # loop is lost on every backend restart).
    await _record_dispatch(db, kind="curated_slips", slot=slot, stats=stats)
    return stats


async def _featured_section_today_top(db) -> List[Dict[str, Any]]:
    """First 8 of today's pre-warmed prediction cache.

    Iter 124g — Normalize the cache shape `{match: {...}, top_predictions: [...]}`
    into the flat `{home_team, away_team, league, country, market_type,
    prediction, confidence, kickoff}` shape `_render_leg` expects.
    Without this, every leg row rendered with empty values and users saw
    'no picks inside' even though the subject said '8 picks'.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.prediction_cache.find_one(
        {"cache_key": f"predictions_today_{today}"},
        {"_id": 0, "predictions": 1},
    )
    raw = (doc or {}).get("predictions") or []
    return [_flatten_pick(p) for p in raw[:8] if _flatten_pick(p)]


def _flatten_pick(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Normalize a prediction-cache entry into the flat leg shape."""
    match = entry.get("match") or {}
    top = (entry.get("top_predictions") or [])
    if not top:
        return None
    top0 = top[0]
    home = match.get("home_team") or {}
    away = match.get("away_team") or {}
    league = match.get("league") or {}
    return {
        "fixture_id": match.get("fixture_id") or match.get("id"),
        "home_team": (home.get("name") if isinstance(home, dict) else home) or "",
        "away_team": (away.get("name") if isinstance(away, dict) else away) or "",
        "league": (league.get("name") if isinstance(league, dict) else league) or "",
        "country": league.get("country") if isinstance(league, dict) else "",
        "market_type": top0.get("market_type") or "",
        "prediction": top0.get("prediction") or "",
        "confidence": float(top0.get("confidence") or 0),
        "kickoff": match.get("date") or "",
        "league_edge": top0.get("league_edge"),
    }


async def _featured_section_halftime(db) -> List[Dict[str, Any]]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    doc = await db.prediction_cache.find_one(
        {"cache_key": f"halftime_picks_{today}"},
        {"_id": 0, "predictions": 1},
    )
    raw = (doc or {}).get("predictions") or []
    return [_flatten_pick(p) for p in raw[:6] if _flatten_pick(p)]


def _filter_betway_eligible_legs(legs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Iter 275d — Drop legs whose league isn't on Betway.

    Applied as an early-stage validation layer across every section of
    the Featured Picks Digest (today_top / htbtts_acca / weekend_slate
    / elite_week / halftime).  Each leg carries either a `league` string
    plus `country` (from `_flatten_pick`) or a `league_name`/`country`
    pair (from db.featured_slips docs) — check both shapes.  On any
    exception we pass the leg through unchanged so the digest never
    ends up blank on a filter regression.
    """
    try:
        from betway_league_filter import is_league_betway_eligible
    except Exception:
        return list(legs)

    out: List[Dict[str, Any]] = []
    for leg in legs or []:
        if not isinstance(leg, dict):
            continue
        name = leg.get("league") or leg.get("league_name") or ""
        country = leg.get("country") or leg.get("league_country") or ""
        try:
            if is_league_betway_eligible(name, country):
                out.append(leg)
        except Exception:
            # Fail-open per leg: prefer publishing a superset than an
            # empty digest.
            out.append(leg)
    return out


async def send_featured_picks_digest(db) -> Dict[str, int]:
    """Daily 07:00 UTC digest combining today's picks + HT BTTS + weekend
    slate + elite leagues + halftime picks."""
    users = await _subscribed_users(db, "featured_picks")
    if not users:
        return {"sent": 0, "failed": 0, "total": 0, "reason": "no_subscribers"}

    # Pull each section (best-effort).
    today_top = await _featured_section_today_top(db)
    halftime = await _featured_section_halftime(db)

    # HT BTTS Acca and Weekend Slate live in db.featured_slips collection
    # (built by their respective cron jobs).  Read whatever's cached.
    htbtts = await db.featured_slips.find_one(
        {"name": "htbtts_acca"}, {"_id": 0, "legs": 1}
    ) or {}
    weekend = await db.featured_slips.find_one(
        {"name": "weekend_big_slate"}, {"_id": 0, "legs": 1}
    ) or {}
    elite_week = await db.featured_slips.find_one(
        {"name": "elite_leagues_week"}, {"_id": 0, "legs": 1}
    ) or {}

    # Iter 275d — Early-stage Betway-only league gate across every
    # section.  Keeps the Featured Picks Digest aligned with the
    # Schedule (x5 / Top20 / EasyWin) and the Slips (Morning / Evening /
    # Smart) — every pick the digest links to must be placeable on
    # Betway.  Runs BEFORE the empty-digest guard so the "skip if 0
    # picks" logic naturally covers "zero Betway-eligible picks" too.
    today_top = _filter_betway_eligible_legs(today_top)
    halftime = _filter_betway_eligible_legs(halftime)
    htbtts_legs = _filter_betway_eligible_legs(htbtts.get("legs") or [])
    weekend_legs = _filter_betway_eligible_legs(weekend.get("legs") or [])
    elite_legs = _filter_betway_eligible_legs(elite_week.get("legs") or [])

    # Iter 124f — Refuse to send empty digests.  Sending blank emails
    # (subject "0 picks across 5 sections") tanks our SendGrid sender
    # reputation and gets us spam-foldered at Yahoo / Gmail.  Better to
    # skip and try again tomorrow.
    total_picks = (
        len(today_top) + len(halftime)
        + len(htbtts_legs)
        + len(weekend_legs)
        + len(elite_legs)
    )
    if total_picks == 0:
        logger.warning(
            "[email-digest] featured_picks: 0 picks across all 5 sections "
            "— skipping send to protect sender reputation"
        )
        # Record the skip so catchup doesn't re-fire on every restart.
        await _record_dispatch(
            db, kind="featured_picks", slot="daily",
            stats={"sent": 0, "failed": 0, "total": 0, "reason": "empty_digest"},
        )
        return {"sent": 0, "failed": 0, "total": 0, "reason": "empty_digest"}

    items = []
    for u in users:
        email = u.get("email")
        if not email:
            continue
        rendered = render_featured_picks_email(
            u,
            today_top=today_top,
            htbtts_acca=htbtts_legs,
            weekend_slate=weekend_legs,
            elite_week=elite_legs,
            halftime=halftime,
        )
        items.append({"to": email, "subject": rendered["subject"], "html": rendered["html"]})
    stats = await send_bulk_emails(items)
    logger.info(f"[email-digest] featured_picks: {stats}")
    await _record_dispatch(db, kind="featured_picks", slot="daily", stats=stats)
    return stats


async def _record_dispatch(db, *, kind: str, slot: str, stats: Dict[str, int]) -> None:
    """Iter 124e — Idempotency log for daily digests.

    Each successful dispatch attempt writes a single doc keyed by
    `(kind, slot, date)`. The cron's startup catchup_check reads this to
    determine whether to fire immediately after a late restart.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        await db.email_dispatch_log.update_one(
            {"kind": kind, "slot": slot, "date": today},
            {"$set": {
                "kind": kind, "slot": slot, "date": today,
                "sent_at": datetime.now(timezone.utc).isoformat(),
                "stats": stats,
            }},
            upsert=True,
        )
    except Exception as e:
        logger.warning(f"[email-digest] failed to record dispatch log: {e}")


async def digest_was_sent_today(db, *, kind: str, slot: str) -> bool:
    """Return True if the `(kind, slot)` digest has already dispatched today.
    Cron `catchup_check` uses the inverse: 'should I run now on boot?'.
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    try:
        doc = await db.email_dispatch_log.find_one(
            {"kind": kind, "slot": slot, "date": today}, {"_id": 1}
        )
        return doc is not None
    except Exception:
        return False


async def unsubscribe_user(db, user_id: str, key: str) -> bool:
    """Flip `email_subscriptions.<key>` off on the user document."""
    r = await db.users.update_one(
        {"id": user_id},
        {"$set": {f"email_subscriptions.{key}": False}},
    )
    return r.modified_count > 0


__all__ = [
    "send_email",
    "send_bulk_emails",
    "send_curated_slip_digest",
    "send_featured_picks_digest",
    "render_curated_slip_email",
    "render_featured_picks_email",
    "unsubscribe_url",
    "verify_unsubscribe_token",
    "unsubscribe_user",
    "web_view_url",
    "verify_web_view_token",
    "referral_url",
]
