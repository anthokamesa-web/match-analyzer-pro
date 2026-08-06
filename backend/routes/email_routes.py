"""
Iter 119 — Email digest subscription + unsubscribe routes.

Endpoints:
  GET  /api/me/email-subscriptions          → current opt-in flags
  PATCH /api/me/email-subscriptions          → toggle individual flags
  GET  /api/email/unsubscribe?u=&k=&t=        → one-click unsubscribe (no auth)
  POST /api/admin/email-digest/test           → send a single test email (admin)
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

logger = logging.getLogger(__name__)


class EmailSubscriptionsPatch(BaseModel):
    # Iter 134g — 3 fine-grained channels (replaces single curated_slips toggle).
    morning_curated: Optional[bool] = None
    smart_slip:      Optional[bool] = None
    evening_bonus:   Optional[bool] = None
    featured_picks:  Optional[bool] = None
    # Legacy alias (still accepted; sets both morning_curated AND evening_bonus).
    curated_slips:   Optional[bool] = None


def build_router(db, get_current_user):
    router = APIRouter()

    @router.get("/me/email-subscriptions")
    async def get_email_subscriptions(current=Depends(get_current_user)):
        """Return current opt-in flags for the authenticated user.

        Iter 134g — defaults: any user without explicit values for the
        new fine-grained keys inherits TRUE for morning_curated AND
        evening_bonus (back-compat with legacy curated_slips=true), and
        TRUE for smart_slip (new default-on channel).  Featured picks
        remains opt-in only.
        """
        user = await db.users.find_one(
            {"id": current["id"]}, {"_id": 0, "email_subscriptions": 1, "email": 1}
        )
        subs = (user or {}).get("email_subscriptions") or {}
        legacy_curated = bool(subs.get("curated_slips", False))
        # New users / users without explicit fine-grained values inherit
        # ON unless they've explicitly opted out (value === False).
        def _resolve(key: str, default: bool) -> bool:
            if key in subs:
                return bool(subs[key])
            # Iter 134g — Any legacy `curated_slips=true` user inherits
            # ON for all three slip channels (morning, smart, evening).
            if key in ("morning_curated", "evening_bonus", "smart_slip") and legacy_curated:
                return True
            return default
        return {
            "email":           (user or {}).get("email"),
            "morning_curated": _resolve("morning_curated", True),
            "smart_slip":      _resolve("smart_slip",      True),
            "evening_bonus":   _resolve("evening_bonus",   True),
            "featured_picks":  bool(subs.get("featured_picks", False)),
            # Back-compat: clients still reading `curated_slips`.
            "curated_slips":   _resolve("morning_curated", True) or _resolve("evening_bonus", True),
        }

    @router.patch("/me/email-subscriptions")
    async def patch_email_subscriptions(
        body: EmailSubscriptionsPatch,
        current=Depends(get_current_user),
    ):
        update = {}
        if body.morning_curated is not None:
            update["email_subscriptions.morning_curated"] = bool(body.morning_curated)
        if body.smart_slip is not None:
            update["email_subscriptions.smart_slip"] = bool(body.smart_slip)
        if body.evening_bonus is not None:
            update["email_subscriptions.evening_bonus"] = bool(body.evening_bonus)
        if body.featured_picks is not None:
            update["email_subscriptions.featured_picks"] = bool(body.featured_picks)
        # Legacy alias — toggles both morning AND evening.
        if body.curated_slips is not None:
            v = bool(body.curated_slips)
            update["email_subscriptions.morning_curated"] = v
            update["email_subscriptions.evening_bonus"] = v
            update["email_subscriptions.curated_slips"] = v  # keep legacy in sync
        if not update:
            raise HTTPException(status_code=400, detail="No fields to update")
        await db.users.update_one({"id": current["id"]}, {"$set": update})
        return await get_email_subscriptions(current=current)

    @router.get("/email/unsubscribe", response_class=HTMLResponse)
    async def email_unsubscribe(
        u: str = Query(..., description="User id"),
        k: str = Query(..., description="Subscription key (curated_slips | featured_picks)"),
        t: str = Query(..., description="Signed token"),
    ):
        """One-click unsubscribe — no auth required, validated via HMAC token.
        Returns a tiny HTML confirmation page that's safe to render in
        Gmail / Apple Mail's preview pane.
        """
        from email_service import verify_unsubscribe_token, unsubscribe_user
        # Iter 134g — accept new fine-grained keys + legacy aliases.
        valid_keys = {
            "morning_curated", "smart_slip", "evening_bonus",
            "featured_picks", "curated_slips",
        }
        if k not in valid_keys:
            raise HTTPException(status_code=400, detail="Unknown subscription key")
        if not verify_unsubscribe_token(u, k, t):
            return HTMLResponse(
                "<html><body style='font-family:sans-serif;padding:32px;color:#444'>"
                "<h2>Invalid unsubscribe link</h2>"
                "<p>This link is no longer valid. Manage preferences from your account page.</p>"
                "</body></html>",
                status_code=400,
            )
        ok = await unsubscribe_user(db, u, k)
        labels = {
            "morning_curated": "morning 20-leg curated slip digests",
            "smart_slip":      "Smart 5-Leg slip digests",
            "evening_bonus":   "evening bonus slip digests",
            "featured_picks":  "featured picks digests",
            "curated_slips":   "all curated slip digests",
        }
        label = labels.get(k, k)
        msg = "You're unsubscribed from " + label + "." if ok else "You were already unsubscribed."
        return HTMLResponse(
            f"<html><body style='font-family:sans-serif;padding:32px;color:#1f2937;background:#fafafa'>"
            f"<h2 style='margin:0 0 8px 0'>NDAKUBET</h2>"
            f"<p style='color:#374151;font-size:15px'>{msg}</p>"
            f"<p style='margin-top:20px;font-size:13px;color:#6b7280'>"
            f"Changed your mind? <a href='/account' style='color:#2563eb'>Re-subscribe in your account</a>."
            f"</p></body></html>"
        )

    @router.get("/email/view", response_class=HTMLResponse)
    async def email_view(
        s: str = Query(..., description="Slip id"),
        slot: str = Query("morning", description="morning | evening"),
        t: str = Query(..., description="HMAC token"),
    ):
        """Public 'view this email as a web page' endpoint.
        Re-renders the curated-slip email HTML, no auth required.
        Token prevents enumeration (HMAC over slip_id+slot).
        """
        from email_service import (
            verify_web_view_token, render_curated_slip_email,
        )
        from daily_slip_compiler import get_daily_slip
        if not verify_web_view_token(s, slot, t):
            return HTMLResponse(
                "<html><body style='font-family:sans-serif;padding:32px;color:#444'>"
                "<h2>Invalid link</h2><p>This view link is no longer valid.</p>"
                "</body></html>",
                status_code=400,
            )
        slip = await get_daily_slip(db, slot=slot)
        if not slip or (slip.get("slip_id") and slip["slip_id"] != s):
            # Slip rotated — still try to load by id directly.
            slip = await db.daily_slips.find_one({"slip_id": s}, {"_id": 0})
        if not slip:
            return HTMLResponse(
                "<html><body style='font-family:sans-serif;padding:32px;color:#444'>"
                "<h2>Slip not found</h2><p>This slip may have expired.</p>"
                "</body></html>",
                status_code=404,
            )
        # Anonymous render — no user-specific unsubscribe/referral codes.
        rendered = render_curated_slip_email(slip, {"id": "", "email": ""}, slot)
        return HTMLResponse(rendered["html"])

    @router.post("/admin/email-digest/test")
    async def admin_send_test(
        body: dict, current=Depends(get_current_user)
    ):
        """Admin-only — send a one-off test email to verify SendGrid wiring.
        Body: { to: 'recipient@example.com', kind: 'curated_morning' | 'curated_evening' | 'featured' }
        """
        from email_service import (
            render_curated_slip_email, render_featured_picks_email,
            send_email,
            _featured_section_today_top, _featured_section_halftime,
        )
        from daily_slip_compiler import get_daily_slip
        from auth import is_admin_email
        if not is_admin_email(current.get("email")):
            raise HTTPException(status_code=403, detail="Admin only")
        to = (body or {}).get("to")
        kind = (body or {}).get("kind", "curated_morning")
        if not to:
            raise HTTPException(status_code=400, detail="`to` required")
        if kind in ("curated_morning", "curated_evening", "curated_smart"):
            slot = (
                "smart"   if kind == "curated_smart"
                else "evening" if kind == "curated_evening"
                else "morning"
            )
            slip = await get_daily_slip(db, slot=slot)
            if not slip or not (slip.get("legs") or []):
                raise HTTPException(status_code=404, detail=f"No {slot} slip available")
            rendered = render_curated_slip_email(slip, {"id": "test", "email": to}, slot)
        elif kind == "featured":
            top = await _featured_section_today_top(db)
            ht = await _featured_section_halftime(db)
            rendered = render_featured_picks_email(
                {"id": "test", "email": to},
                today_top=top, htbtts_acca=[], weekend_slate=[], elite_week=[], halftime=ht,
            )
        else:
            raise HTTPException(status_code=400, detail="Unknown `kind`")
        status = await send_email(to, rendered["subject"], rendered["html"])
        return {"status_code": status, "to": to, "kind": kind}

    return router
