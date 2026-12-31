"""NDAKUBET paid memberships on Stripe hosted checkout.

Plans renew every 30 days; each includes the ones below it.  Access comes
only from Stripe webhooks (active / trialing subscription), plus legacy
Gold members (``is_gold``) and admins.  Enforcement is server-side
(``install_access_middleware``) and only switches on when the owner sets
BILLING_ENABLED=true; until then nothing is gated and only admins can
open test checkouts.  No card data is stored; keys come from the env.
"""
from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from auth import build_admin_dep, build_auth_deps, decode_access_token

logger = logging.getLogger("billing")

TAX_MODE = "full"
TRIAL_DAYS = 5
PERIOD = {"interval": "day", "interval_count": 30}
TIERS = ["basic", "plus", "pro", "gold", "elite"]
RANK = {t: i + 1 for i, t in enumerate(TIERS)}
ACTIVE = ("active", "trialing")
ELITE_MIN_CENTS = 14900

PLANS: List[Dict[str, Any]] = [
    {"tier": "basic", "name": "Basic", "amount": 900, "lookup_key": "ndaku_basic_30d",
     "trial_days": TRIAL_DAYS, "tagline": "Essential predictions to get started.",
     "features": ["Daily predictions", "Match analysis", "Fixture schedules"]},
    {"tier": "plus", "name": "Plus", "amount": 1900, "lookup_key": "ndaku_plus_30d",
     "tagline": "More picks and added value.",
     "features": ["Everything in Basic", "Halftime picks", "Double Chance", "Daily doubles",
                  "Weekend slate"]},
    {"tier": "pro", "name": "Pro", "amount": 3900, "lookup_key": "ndaku_pro_30d",
     "recommended": True, "tagline": "Advanced analysis for serious bettors.",
     "features": ["Everything in Plus", "Live next-goal analysis", "Asian handicap",
                  "Goal timing", "Prediction exports"]},
    {"tier": "gold", "name": "Gold", "amount": 6900, "lookup_key": "ndaku_gold_30d",
     "tagline": "Premium picks and deeper insights.",
     "features": ["Everything in Pro", "Gold daily picks", "Match dossiers",
                  "Intelligence layers", "Accuracy by team & league"]},
    {"tier": "elite", "name": "Élite", "amount": ELITE_MIN_CENTS, "lookup_key": None,
     "quote": True, "tagline": "The complete professional experience.",
     "features": ["Everything in Gold", "Miss Analyzer", "Diagnostics & investigations",
                  "Trend reports", "Autopilot & bet slips"]},
]
PLAN_BY_TIER = {p["tier"]: p for p in PLANS}
TIER_BY_LOOKUP = {p["lookup_key"]: p["tier"] for p in PLANS if p["lookup_key"]}
PRODUCT_IDS = {f"ndaku_member_{p['tier']}" for p in PLANS}

# Server-side feature gates: path prefix → lowest tier that may use it.
GATES = [
    (r"^/api/gold/miss-analyzer", "elite"),
    (r"^/api/analytics/confidence-trend", "elite"),
    (r"^/api/(fixture-)?diagnostic", "elite"),
    (r"^/api/(autopilot|auto-bet|auto-parlay|x5-rollover|t20-rollover|strategy|target-payout|coach)(/|$)", "elite"),
    (r"^/api/betway(/|$)", "elite"),
    (r"^/api/gold(?!/status)(/|$)", "gold"),
    (r"^/api/gold-(finland|sweden|norway)", "gold"),
    (r"^/api/schedule/league-accuracy", "gold"),
    (r"^/api/calibration/team", "gold"),
    (r"^/api/live/next-goal", "pro"),
    (r"^/api/(asian-handicap|goal-timing|exports)(/|$)", "pro"),
    (r"^/api/(halftime|halftime-live|halftime-betslip|double-chance|daily-double|weekend)(/|$)", "plus"),
    (r"^/api/acca/ht-btts", "plus"),
    (r"^/api/(predictions|matches|match|h2h|analyze|preview)(/|$)", "basic"),
    (r"^/api/fixtures/feed", "basic"),
]
_GATES = [(re.compile(p), t) for p, t in GATES]
OPEN_SUBPATH = re.compile(r"/admin(/|$)|/_internal/")


def billing_enabled() -> bool:
    return os.environ.get("BILLING_ENABLED", "").strip().lower() == "true"


def required_tier(path: str) -> Optional[str]:
    if OPEN_SUBPATH.search(path):
        return None
    for rx, tier in _GATES:
        if rx.search(path):
            return tier
    return None


def user_tier(user: Dict[str, Any]) -> Optional[str]:
    """Highest tier the user may use right now."""
    if user.get("is_admin"):
        return "elite"
    best = user.get("plan_tier") if user.get("plan_tier") in RANK else None
    if user.get("is_gold") and RANK.get(best or "", 0) < RANK["gold"]:
        best = "gold"          # legacy Gold members keep Gold free
    return best


def has_tier(user: Dict[str, Any], tier: str) -> bool:
    return RANK.get(user_tier(user) or "", 0) >= RANK[tier]


def now() -> datetime:
    return datetime.now(timezone.utc)


def _ts(v) -> Optional[str]:
    return datetime.fromtimestamp(int(v), tz=timezone.utc).isoformat() if v else None


def stripe_ready() -> None:
    key = os.environ.get("STRIPE_SECRET_KEY")
    if not key:
        raise HTTPException(503, "Payments are not configured yet")
    stripe.api_key = key


# ─── Stripe catalog ──────────────────────────────────────────────
def _products() -> Dict[str, Any]:
    return {p.to_dict().get("metadata", {}).get("emergent_product_id"): p
            for p in stripe.Product.list(active=True, limit=100).auto_paging_iter()}


def _ensure_product(products, tier: str):
    pid = f"ndaku_member_{tier}"
    return products.get(pid) or stripe.Product.create(
        name=f"NDAKUBET {PLAN_BY_TIER[tier]['name']}", tax_code="txcd_10103001",
        metadata={"managed_by": "emergent", "emergent_product_id": pid})


def _ensure_price(product, lookup_key: str, amount: int) -> None:
    found = stripe.Price.list(lookup_keys=[lookup_key], active=True, limit=1).data
    if found and found[0].product != product.id:
        logger.error("lookup_key %s held by another product", lookup_key)
        return
    if found and (found[0].unit_amount != amount or found[0].currency != "usd"
                  or (found[0].recurring or {}).get("interval_count") != PERIOD["interval_count"]):
        stripe.Price.modify(found[0].id, active=False)
        found = []
    if not found:
        stripe.Price.create(product=product.id, unit_amount=amount, currency="usd",
                            lookup_key=lookup_key, transfer_lookup_key=True, recurring=PERIOD)


def sync_catalog() -> None:
    products = _products()
    for p in PLANS:
        product = _ensure_product(products, p["tier"])
        if p["lookup_key"]:
            _ensure_price(product, p["lookup_key"], p["amount"])


async def sync_catalog_on_startup() -> None:
    if os.environ.get("STRIPE_MODE") == "live" or not os.environ.get("STRIPE_SECRET_KEY"):
        return
    stripe_ready()
    try:
        await run_in_threadpool(sync_catalog)
    except stripe.StripeError as e:
        logger.error("Stripe catalog sync failed: %s", e)


def create_session(kwargs: dict):
    if TAX_MODE == "full":
        try:
            return stripe.checkout.Session.create(**kwargs, managed_payments={"enabled": True})
        except stripe.InvalidRequestError as e:
            logger.info("managed payments unavailable for this session: %s", e)
    if TAX_MODE != "diy":
        try:
            if stripe.tax.Settings.retrieve().status == "active":
                return stripe.checkout.Session.create(**kwargs, automatic_tax={"enabled": True},
                                                      billing_address_collection="required")
        except stripe.StripeError as e:
            logger.info("Stripe Tax settings unavailable: %s", e)
        logger.warning("Stripe Tax is not set up; no tax charged")
    return stripe.checkout.Session.create(**kwargs)


# ─── membership state from Stripe objects ───────────────────────
def _sub_fields(sub: Dict[str, Any]) -> Dict[str, Any]:
    item = ((sub.get("items") or {}).get("data") or [{}])[0]
    price = item.get("price") or {}
    lk = price.get("lookup_key") or ""
    tier = TIER_BY_LOOKUP.get(lk) or ("elite" if lk.startswith("ndaku_elite_") else None)
    end = sub.get("current_period_end") or item.get("current_period_end")
    return {"tier": tier, "status": sub.get("status"), "lookup_key": lk,
            "amount_cents": price.get("unit_amount"),
            "stripe_subscription_id": sub.get("id"), "stripe_customer_id": sub.get("customer"),
            "current_period_end": _ts(end), "trial_end": _ts(sub.get("trial_end")),
            "cancel_at_period_end": bool(sub.get("cancel_at_period_end")),
            "updated_at": now().isoformat()}


class CheckoutIn(BaseModel):
    tier: str
    origin_url: str
    accept_terms: bool = False


class ChangeIn(BaseModel):
    tier: str


class PortalIn(BaseModel):
    origin_url: str


class EliteIn(BaseModel):
    message: str = Field("", max_length=2000)


class ApproveIn(BaseModel):
    price_cents: int = Field(..., ge=ELITE_MIN_CENTS, le=10_000_000)


class RefundIn(BaseModel):
    user_id: str


def build_billing(db):
    router = APIRouter(prefix="/api")
    current_user = build_auth_deps(db)
    current_admin = build_admin_dep(db)

    async def _user_id_for(sub: Dict[str, Any]) -> Optional[str]:
        uid = (sub.get("metadata") or {}).get("user_id")
        if uid:
            return uid
        m = await db.memberships.find_one({"stripe_customer_id": sub.get("customer")}, {"user_id": 1})
        return m and m["user_id"]

    async def apply_subscription(sub: Dict[str, Any]) -> None:
        uid = await _user_id_for(sub)
        if not uid:
            logger.warning("subscription %s has no NDAKUBET user", sub.get("id"))
            return
        f = _sub_fields(sub)
        m = await db.memberships.find_one({"user_id": uid}) or {}
        if m.get("access_revoked") and m.get("stripe_subscription_id") == f["stripe_subscription_id"]:
            f["status"] = "refunded"          # a refunded subscription never regains access
        await db.memberships.update_one({"user_id": uid}, {"$set": {"user_id": uid, **f}}, upsert=True)
        tier = f["tier"] if f["status"] in ACTIVE else None
        await db.users.update_one({"id": uid}, {"$set": {"plan_tier": tier}})
        if f["status"] in ACTIVE and f["trial_end"]:
            await db.users.update_one({"id": uid}, {"$set": {"billing_trial.state": "used"}})

    async def _customer_for(user) -> str:
        m = await db.memberships.find_one({"user_id": user["id"]}) or {}
        if m.get("stripe_customer_id"):
            return m["stripe_customer_id"]
        c = await run_in_threadpool(stripe.Customer.create, email=user.get("email"),
                                    metadata={"user_id": user["id"]})
        await db.memberships.update_one({"user_id": user["id"]},
                                        {"$set": {"user_id": user["id"], "stripe_customer_id": c.id}},
                                        upsert=True)
        return c.id

    def _guard_origin(origin_url: str, request: Request) -> None:
        hosts = {request.url.hostname}
        for h in (request.headers.get("x-forwarded-host"), request.headers.get("host")):
            if h:
                hosts.add(h.split(",")[0].strip().split(":")[0])
        if urlparse(origin_url).scheme not in ("http", "https") or urlparse(origin_url).hostname not in hosts:
            raise HTTPException(400, "Invalid origin_url")

    def _may_buy(user) -> None:
        if not billing_enabled() and not user.get("is_admin"):
            raise HTTPException(409, "Memberships open soon — billing hasn't launched yet.")

    async def _elite_app(uid: str) -> Optional[Dict[str, Any]]:
        return await db.elite_applications.find_one({"user_id": uid}, {"_id": 0},
                                                    sort=[("created_at", -1)])

    # ── public ─────────────────────────────────────────────────
    @router.get("/billing/plans")
    async def plans():
        return {"billing_enabled": billing_enabled(), "trial_days": TRIAL_DAYS,
                "period_days": PERIOD["interval_count"], "currency": "usd",
                "plans": [{k: v for k, v in p.items() if k != "lookup_key"} for p in PLANS]}

    @router.get("/public/featured-match")
    async def featured_match():
        big = [39, 140, 135, 78, 61, 2, 3, 94, 88, 203, 253, 71, 262]
        q = {"status": "NS", "timestamp": {"$gte": int(now().timestamp())}}
        proj = {"_id": 0, "home_team.name": 1, "away_team.name": 1, "league.name": 1,
                "home_team.logo": 1, "away_team.logo": 1,
                "league.country": 1, "date": 1, "timestamp": 1, "league.id": 1}
        doc = await db.matches.find_one({**q, "league.id": {"$in": big}}, proj, sort=[("timestamp", 1)])
        doc = doc or await db.matches.find_one(q, proj, sort=[("timestamp", 1)])
        if not doc:
            return {"match": None}
        return {"match": {"home": doc["home_team"]["name"], "away": doc["away_team"]["name"],
                          "home_logo": doc["home_team"].get("logo"),
                          "away_logo": doc["away_team"].get("logo"),
                          "league": (doc.get("league") or {}).get("name"),
                          "country": (doc.get("league") or {}).get("country"),
                          "kickoff": doc.get("date")}}

    @router.get("/billing/status/{session_id}")
    async def session_status(session_id: str):
        rec = await db.payment_transactions.find_one({"session_id": session_id}, {"_id": 0})
        if not rec:
            raise HTTPException(404, "Payment not found")
        if rec["payment_status"] in ("pending", "failed", "expired"):
            stripe_ready()
            try:
                s = (await run_in_threadpool(stripe.checkout.Session.retrieve, session_id)).to_dict()
                if s.get("status") == "complete":
                    await _complete_session(s)
                    rec = await db.payment_transactions.find_one({"session_id": session_id}, {"_id": 0})
            except stripe.StripeError:
                pass
        return {k: rec.get(k) for k in ("session_id", "status", "payment_status")}

    # ── signed-in member ───────────────────────────────────────
    @router.get("/billing/me")
    async def me(user=Depends(current_user)):
        m = await db.memberships.find_one({"user_id": user["id"]}, {"_id": 0}) or {}
        tier = user_tier(user)
        source = ("admin" if user.get("is_admin") else
                  "subscription" if user.get("plan_tier") and tier == user.get("plan_tier") else
                  "legacy_gold" if user.get("is_gold") else None)
        app = await _elite_app(user["id"])
        return {"billing_enabled": billing_enabled(), "tier": tier, "source": source,
                "trial_available": (user.get("billing_trial") or {}).get("state", "pending") == "pending",
                "subscription": {k: m.get(k) for k in (
                    "tier", "status", "current_period_end", "trial_end", "cancel_at_period_end",
                    "amount_cents")} if m.get("stripe_subscription_id") else None,
                "elite_application": app and {k: app.get(k) for k in (
                    "id", "status", "price_cents", "created_at", "decided_at")}}


    async def _complete_session(s: Dict[str, Any]) -> None:
        res = await db.payment_transactions.update_one(
            {"session_id": s["id"], "payment_status": {"$in": ["pending", "failed", "expired"]}},
            {"$set": {"status": "completed",
                      "payment_status": s.get("payment_status") or "paid",
                      "stripe_subscription_id": s.get("subscription"),
                      "updated_at": now().isoformat()}})
        if res.modified_count and s.get("subscription"):
            sub = await run_in_threadpool(stripe.Subscription.retrieve, s["subscription"])
            await apply_subscription(sub.to_dict())

    @router.post("/billing/checkout")
    async def checkout(body: CheckoutIn, request: Request, user=Depends(current_user)):
        _guard_origin(body.origin_url, request)
        _may_buy(user)
        if body.tier not in RANK:
            raise HTTPException(400, "Unknown plan")
        m = await db.memberships.find_one({"user_id": user["id"]}) or {}
        if m.get("status") in ACTIVE + ("past_due", "incomplete"):
            raise HTTPException(409, "You already have a membership — change plan from your account.")
        stripe_ready()
        if body.tier == "elite":
            app = await _elite_app(user["id"])
            if not app or app.get("status") != "approved":
                raise HTTPException(409, "Élite needs an approved quote first.")
            lookup_key = app["lookup_key"]
        else:
            lookup_key = PLAN_BY_TIER[body.tier]["lookup_key"]
        prices = (await run_in_threadpool(stripe.Price.list, lookup_keys=[lookup_key], active=True,
                                          limit=1, expand=["data.product"])).data
        if not prices or prices[0].product.metadata.get("emergent_product_id") not in PRODUCT_IDS:
            raise HTTPException(400, "Unknown plan")
        price = prices[0]

        trial = False
        if body.tier == "basic":
            claimed = await db.users.update_one(
                {"id": user["id"], "billing_trial": {"$exists": False}},
                {"$set": {"billing_trial": {"state": "pending", "at": now().isoformat()}}})
            trial = bool(claimed.modified_count)
            if not trial:   # an unfinished earlier checkout holds the claim: hand it over
                prev = ((await db.users.find_one({"id": user["id"]}, {"billing_trial": 1})) or {}).get("billing_trial") or {}
                if prev.get("state") == "pending":
                    if prev.get("session_id"):
                        try:
                            await run_in_threadpool(stripe.checkout.Session.expire, prev["session_id"])
                        except stripe.StripeError:
                            pass
                    retake = await db.users.update_one(
                        {"id": user["id"], "billing_trial.state": "pending",
                         "billing_trial.session_id": prev.get("session_id")},
                        {"$set": {"billing_trial.session_id": None}})
                    trial = bool(retake.modified_count)
            if trial and not body.accept_terms:
                await db.users.update_one({"id": user["id"]}, {"$unset": {"billing_trial": ""}})
                raise HTTPException(400, "Please confirm the trial terms first.")
        cid = await _customer_for(user)
        sub_data: Dict[str, Any] = {"metadata": {"user_id": user["id"], "tier": body.tier}}
        if trial:
            sub_data["trial_period_days"] = TRIAL_DAYS
            sub_data["trial_settings"] = {"end_behavior": {"missing_payment_method": "cancel"}}
        kwargs = dict(
            customer=cid, mode="subscription", payment_method_collection="always",
            line_items=[{"price": price.id, "quantity": 1}], subscription_data=sub_data,
            success_url=f"{body.origin_url}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{body.origin_url}/payment/cancel",
            metadata={"user_id": user["id"], "tier": body.tier, "trial": "1" if trial else "0"})
        try:
            session = await run_in_threadpool(create_session, kwargs)
        except stripe.StripeError:
            if trial:
                await db.users.update_one({"id": user["id"]}, {"$unset": {"billing_trial": ""}})
            raise
        if trial:
            await db.users.update_one({"id": user["id"]},
                                      {"$set": {"billing_trial.session_id": session.id}})
        await db.payment_transactions.insert_one({
            "session_id": session.id, "user_id": user["id"], "tier": body.tier,
            "lookup_key": lookup_key, "amount_cents": price.unit_amount, "currency": price.currency,
            "trial": trial, "status": "initiated", "payment_status": "pending",
            "created_at": now().isoformat(), "updated_at": now().isoformat()})
        return {"checkout_url": session.url, "session_id": session.id, "trial": trial}


    async def _active_sub(user) -> Dict[str, Any]:
        m = await db.memberships.find_one({"user_id": user["id"]}) or {}
        if m.get("status") not in ACTIVE or not m.get("stripe_subscription_id"):
            raise HTTPException(409, "No active membership")
        return m

    @router.post("/billing/change-plan")
    async def change_plan(body: ChangeIn, user=Depends(current_user)):
        _may_buy(user)
        if body.tier not in RANK or body.tier == "elite":
            raise HTTPException(400, "Unknown plan")
        m = await _active_sub(user)
        stripe_ready()
        price = (await run_in_threadpool(stripe.Price.list, lookup_keys=[PLAN_BY_TIER[body.tier]["lookup_key"]],
                                         active=True, limit=1)).data[0]
        sub = await run_in_threadpool(stripe.Subscription.retrieve, m["stripe_subscription_id"])
        item_id = sub.to_dict()["items"]["data"][0]["id"]
        kw: Dict[str, Any] = dict(items=[{"id": item_id, "price": price.id}],
                                  proration_behavior="always_invoice",
                                  payment_behavior="pending_if_incomplete")
        if m.get("status") == "trialing":
            kw["trial_end"] = "now"      # the free trial is Basic only
        try:
            sub = await run_in_threadpool(stripe.Subscription.modify, m["stripe_subscription_id"], **kw)
        except stripe.CardError as e:
            raise HTTPException(402, e.user_message or "Payment failed")
        await apply_subscription(sub.to_dict())
        return {"ok": True, "pending_update": bool(sub.to_dict().get("pending_update"))}

    async def _set_cancel(user, flag: bool):
        m = await _active_sub(user)
        stripe_ready()
        sub = await run_in_threadpool(stripe.Subscription.modify, m["stripe_subscription_id"],
                                      cancel_at_period_end=flag)
        await apply_subscription(sub.to_dict())
        return {"ok": True, "cancel_at_period_end": flag}

    @router.post("/billing/cancel")
    async def cancel(user=Depends(current_user)):
        return await _set_cancel(user, True)

    @router.post("/billing/resume")
    async def resume(user=Depends(current_user)):
        return await _set_cancel(user, False)

    @router.get("/billing/invoices")
    async def invoices(user=Depends(current_user)):
        m = await db.memberships.find_one({"user_id": user["id"]}) or {}
        if not m.get("stripe_customer_id"):
            return {"invoices": []}
        stripe_ready()
        inv = await run_in_threadpool(stripe.Invoice.list, customer=m["stripe_customer_id"], limit=24)
        return {"invoices": [{
            "id": i.id, "number": i.number, "created": _ts(i.created), "status": i.status,
            "amount_paid": i.amount_paid, "amount_due": i.amount_due, "currency": i.currency,
            "hosted_invoice_url": i.hosted_invoice_url, "invoice_pdf": i.invoice_pdf} for i in inv.data]}


    @router.post("/billing/portal")
    async def portal(body: PortalIn, request: Request, user=Depends(current_user)):
        _guard_origin(body.origin_url, request)
        m = await db.memberships.find_one({"user_id": user["id"]}) or {}
        if not m.get("stripe_customer_id"):
            raise HTTPException(409, "No billing account yet")
        stripe_ready()
        s = await run_in_threadpool(stripe.billing_portal.Session.create,
                                    customer=m["stripe_customer_id"], return_url=f"{body.origin_url}/account")
        return {"url": s.url}


    @router.post("/billing/elite/apply")
    async def elite_apply(body: EliteIn, user=Depends(current_user)):
        _may_buy(user)
        app = await _elite_app(user["id"])
        if app and app["status"] in ("pending", "approved"):
            raise HTTPException(409, "You already have an Élite request.")
        doc = {"id": str(uuid.uuid4()), "user_id": user["id"], "email": user.get("email"),
               "message": body.message.strip(), "status": "pending", "created_at": now().isoformat()}
        await db.elite_applications.insert_one(doc)
        return {k: doc[k] for k in ("id", "status", "created_at")}

    # ── admin ─────────────────────────────────────────────────
    @router.get("/billing/admin/elite")
    async def admin_elite(admin=Depends(current_admin)):
        rows = await db.elite_applications.find({}, {"_id": 0}).sort("created_at", -1).to_list(200)
        return {"applications": rows}


    @router.post("/billing/admin/elite/{app_id}/approve")
    async def admin_elite_approve(app_id: str, body: ApproveIn, admin=Depends(current_admin)):
        app = await db.elite_applications.find_one({"id": app_id})
        if not app or app["status"] != "pending":
            raise HTTPException(409, "Not a pending request")
        stripe_ready()
        lookup_key = f"ndaku_elite_{app_id.replace('-', '')}"

        def make():
            product = _ensure_product(_products(), "elite")
            _ensure_price(product, lookup_key, body.price_cents)
        await run_in_threadpool(make)
        await db.elite_applications.update_one({"id": app_id}, {"$set": {
            "status": "approved", "price_cents": body.price_cents, "lookup_key": lookup_key,
            "decided_at": now().isoformat(), "decided_by": admin.get("email")}})
        return {"ok": True}

    @router.post("/billing/admin/elite/{app_id}/reject")
    async def admin_elite_reject(app_id: str, admin=Depends(current_admin)):
        res = await db.elite_applications.update_one({"id": app_id, "status": "pending"}, {"$set": {
            "status": "rejected", "decided_at": now().isoformat(), "decided_by": admin.get("email")}})
        if not res.modified_count:
            raise HTTPException(409, "Not a pending request")
        return {"ok": True}

    @router.get("/billing/admin/members")
    async def admin_members(admin=Depends(current_admin)):
        rows = await db.memberships.find({"stripe_subscription_id": {"$exists": True}},
                                         {"_id": 0}).sort("updated_at", -1).to_list(500)
        ids = [r["user_id"] for r in rows]
        emails = {u["id"]: u.get("email") async for u in db.users.find({"id": {"$in": ids}}, {"id": 1, "email": 1})}
        return {"billing_enabled": billing_enabled(),
                "members": [{**r, "email": emails.get(r["user_id"])} for r in rows]}


    @router.post("/billing/admin/refund")
    async def admin_refund(body: RefundIn, admin=Depends(current_admin)):
        m = await db.memberships.find_one({"user_id": body.user_id}) or {}
        if not m.get("stripe_customer_id"):
            raise HTTPException(404, "No billing account")
        stripe_ready()
        charges = (await run_in_threadpool(stripe.Charge.list, customer=m["stripe_customer_id"], limit=1)).data
        if not charges or charges[0].refunded or not charges[0].paid:
            raise HTTPException(409, "No refundable payment")
        await run_in_threadpool(stripe.Refund.create, charge=charges[0].id,
                                metadata={"by": admin.get("email") or "", "user_id": body.user_id})
        await _revoke(body.user_id, "admin refund")
        return {"ok": True}

    async def _revoke(uid: str, why: str) -> None:
        """Refund: access ends straight away and the subscription stops."""
        m = await db.memberships.find_one({"user_id": uid}) or {}
        await db.memberships.update_one({"user_id": uid}, {"$set": {
            "access_revoked": True, "status": "refunded", "refunded_at": now().isoformat()}})
        await db.users.update_one({"id": uid}, {"$set": {"plan_tier": None}})
        sid = m.get("stripe_subscription_id")
        if sid:
            try:
                await run_in_threadpool(stripe.Subscription.cancel, sid)
            except stripe.InvalidRequestError:
                pass   # already canceled
        logger.info("membership revoked user=%s (%s)", uid, why)

    # ── webhook ───────────────────────────────────────────────
    @router.post("/stripe/webhook")
    async def stripe_webhook(request: Request):
        stripe_ready()
        payload, secret = await request.body(), os.environ.get("STRIPE_WEBHOOK_SECRET")
        try:
            if secret:
                event = stripe.Webhook.construct_event(payload, request.headers.get("stripe-signature", ""), secret)
            else:
                event = await run_in_threadpool(stripe.Event.retrieve, json.loads(payload)["id"])
        except (ValueError, KeyError, TypeError, stripe.SignatureVerificationError, stripe.InvalidRequestError):
            raise HTTPException(400, "Invalid event")
        event = event.to_dict()
        claim = await db.billing_events.find_one_and_update(
            {"_id": event["id"], "status": {"$ne": "done"}},
            {"$set": {"type": event["type"], "status": "processing", "at": now().isoformat()}},
            upsert=False)
        if claim is None:
            try:
                await db.billing_events.insert_one({"_id": event["id"], "type": event["type"],
                                                    "status": "processing", "at": now().isoformat()})
            except Exception:
                return {"received": True, "duplicate": True}
        obj, t = event["data"]["object"], event["type"]
        try:
            await _handle(t, obj)
        except Exception:
            await db.billing_events.update_one({"_id": event["id"]}, {"$set": {"status": "failed"}})
            logger.exception("webhook %s failed", t)
            raise HTTPException(500, "Webhook handling failed")
        await db.billing_events.update_one({"_id": event["id"]}, {"$set": {"status": "done"}})
        return {"received": True}

    async def _handle(t: str, obj: Dict[str, Any]) -> None:
        if t == "checkout.session.completed" and obj.get("mode") == "subscription":
            await _complete_session(obj)
        elif t == "checkout.session.expired":
            await db.payment_transactions.update_one(
                {"session_id": obj["id"], "payment_status": {"$ne": "paid"}},
                {"$set": {"status": "expired", "payment_status": "expired", "updated_at": now().isoformat()}})
            await db.users.update_one(   # release an unused trial claim
                {"billing_trial.session_id": obj["id"], "billing_trial.state": "pending"},
                {"$unset": {"billing_trial": ""}})
        elif t.startswith("customer.subscription."):
            await apply_subscription(obj)
        elif t in ("invoice.paid", "invoice.payment_failed"):
            sid = obj.get("subscription") or (((obj.get("parent") or {}).get("subscription_details") or {})
                                              .get("subscription"))
            if sid:
                sub = await run_in_threadpool(stripe.Subscription.retrieve, sid)
                await apply_subscription(sub.to_dict())
        elif t == "charge.refunded":
            m = await db.memberships.find_one({"stripe_customer_id": obj.get("customer")})
            if m:
                await _revoke(m["user_id"], "charge.refunded")

    return router


def install_access_middleware(app, db) -> None:
    @app.middleware("http")
    async def plan_gate(request: Request, call_next):
        tier = required_tier(request.url.path) if billing_enabled() else None
        if tier is None or request.method == "OPTIONS":
            return await call_next(request)
        auth = request.headers.get("authorization", "")
        payload = decode_access_token(auth[7:]) if auth.lower().startswith("bearer ") else None
        user = payload and await db.users.find_one(
            {"id": payload.get("sub")}, {"_id": 0, "is_admin": 1, "is_gold": 1, "plan_tier": 1})
        if not user:
            return JSONResponse({"detail": {"code": "sign_in_required", "required_tier": tier}},
                                status_code=402)
        if not has_tier(user, tier):
            return JSONResponse({"detail": {"code": "plan_required", "required_tier": tier,
                                            "current_tier": user_tier(user)}}, status_code=402)
        return await call_next(request)
