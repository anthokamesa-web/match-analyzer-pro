"""Membership gating + Stripe subscription mapping (no Stripe calls)."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import billing
from auth import create_access_token
from gold_routes import _require_gold


@pytest.mark.parametrize("path,tier", [
    ("/api/predictions/top15", "basic"), ("/api/match/123", "basic"), ("/api/matches/today", "basic"),
    ("/api/halftime-betslip/today", "plus"), ("/api/double-chance/week", "plus"),
    ("/api/daily-double/today", "plus"), ("/api/weekend/big-slate", "plus"),
    ("/api/live/next-goal/1", "pro"), ("/api/asian-handicap/today", "pro"),
    ("/api/goal-timing/x", "pro"), ("/api/exports/predictions", "pro"),
    ("/api/gold/layer/3/team/1", "gold"), ("/api/gold-finland/today", "gold"),
    ("/api/gold/miss-analyzer/list", "elite"), ("/api/autopilot/bets", "elite"),
    ("/api/betway/parlay", "elite"), ("/api/analytics/confidence-trend", "elite"),
    ("/api/gold/status", None), ("/api/betway-leagues/x", None), ("/api/elite-leagues/week", None),
    ("/api/auth/me", None), ("/api/billing/me", None), ("/api/stripe/webhook", None),
    ("/api/public/featured-match", None), ("/api/predictions/admin/compile", None),
])
def test_feature_gates(path, tier):
    assert billing.required_tier(path) == tier


def test_user_tier_rules():
    assert billing.user_tier({"is_admin": True}) == "elite"
    assert billing.user_tier({"is_gold": True}) == "gold"                      # legacy Gold kept free
    assert billing.user_tier({"is_gold": True, "plan_tier": "elite"}) == "elite"
    assert billing.user_tier({"is_gold": True, "plan_tier": "plus"}) == "gold"
    assert billing.user_tier({"plan_tier": "pro"}) == "pro"
    assert billing.user_tier({}) is None
    assert billing.has_tier({"plan_tier": "gold"}, "pro") and not billing.has_tier({"plan_tier": "plus"}, "pro")


def test_gold_guard_accepts_paid_gold_and_legacy():
    for u in ({"plan_tier": "gold"}, {"plan_tier": "elite"}, {"is_gold": True}, {"is_admin": True}):
        assert _require_gold(u) is u
    with pytest.raises(Exception):
        _require_gold({"plan_tier": "pro"})


def test_subscription_fields_new_api_shape():
    sub = {"id": "sub_1", "customer": "cus_1", "status": "trialing", "trial_end": 1798000000,
           "cancel_at_period_end": False, "metadata": {"user_id": "u1"},
           "items": {"data": [{"current_period_end": 1798000000,
                               "price": {"lookup_key": "ndaku_pro_30d", "unit_amount": 3900}}]}}
    f = billing._sub_fields(sub)
    assert (f["tier"], f["status"], f["amount_cents"]) == ("pro", "trialing", 3900)
    assert f["current_period_end"].startswith("2026-")
    sub["items"]["data"][0]["price"]["lookup_key"] = "ndaku_elite_abc"
    assert billing._sub_fields(sub)["tier"] == "elite"


class _Users:
    def __init__(self, docs):
        self.docs = docs

    async def find_one(self, q, proj=None):
        return self.docs.get(q.get("id"))


class _DB:
    def __init__(self, docs):
        self.users = _Users(docs)


@pytest.fixture
def client():
    docs = {"basic": {"plan_tier": "basic"}, "gold": {"is_gold": True}, "admin": {"is_admin": True},
            "none": {}}
    app = FastAPI()
    billing.install_access_middleware(app, _DB(docs))

    @app.get("/api/predictions/top15")
    async def p():
        return {"ok": True}

    @app.get("/api/halftime/today")
    async def ht():
        return {"ok": True}

    @app.get("/api/gold/status")
    async def gs():
        return {"ok": True}

    def call(path, who=None):
        hdr = {"Authorization": f"Bearer {create_access_token(who, who + '@x.com')}"} if who else {}
        return TestClient(app).get(path, headers=hdr)
    return call


def test_nothing_gated_while_billing_is_off(client, monkeypatch):
    monkeypatch.delenv("BILLING_ENABLED", raising=False)
    assert client("/api/halftime/today").status_code == 200
    assert client("/api/predictions/top15", "none").status_code == 200


def test_server_enforces_plans_when_billing_is_on(client, monkeypatch):
    monkeypatch.setenv("BILLING_ENABLED", "true")
    r = client("/api/predictions/top15")
    assert r.status_code == 402 and r.json()["detail"]["code"] == "sign_in_required"
    r = client("/api/predictions/top15", "none")
    assert r.status_code == 402 and r.json()["detail"]["required_tier"] == "basic"
    assert client("/api/predictions/top15", "basic").status_code == 200
    r = client("/api/halftime/today", "basic")
    assert r.status_code == 402 and r.json()["detail"] == {
        "code": "plan_required", "required_tier": "plus", "current_tier": "basic"}
    assert client("/api/halftime/today", "gold").status_code == 200      # legacy Gold includes Plus
    assert client("/api/halftime/today", "admin").status_code == 200
    assert client("/api/gold/status", "none").status_code == 200        # status stays open
