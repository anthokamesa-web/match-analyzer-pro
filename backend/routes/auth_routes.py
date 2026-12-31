"""
Auth routes: register, login, me.

Iter 107 hardening:
  - Stricter password policy (≥10 chars, must include letter+digit).
  - IP-level rate-limit on /login + /register (`security_limits.login_ip_limiter`).
  - Per-account brute-force lockout (5 fails / 15 min → 15 min lock).
  - Generic 401 on bad credentials (no email-existence leak).
  - No password / token logging anywhere in the stack.

Collection: users { id, email, password_hash, created_at, failed_logins, locked_until }
"""
from __future__ import annotations

import logging
import re
from typing import Dict, Any

from billing import user_tier as _user_tier
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, EmailStr, Field, field_validator

from auth import (
    TokenResponse,
    UserPublic,
    build_auth_deps,
    create_access_token,
    new_user_doc,
    verify_password,
)
from security_limits import (
    check_login_lockout,
    login_ip_limiter,
    record_failed_login,
    record_successful_login,
)

logger = logging.getLogger(__name__)


def _password_ok(pw: str) -> bool:
    """Iter 107 — minimum-viable strong-password rule.
    ≥ 10 chars, at least one letter and one digit.  We deliberately
    do NOT require special chars (UX), but block the worst offenders."""
    if len(pw) < 10 or len(pw) > 128:
        return False
    if not re.search(r"[A-Za-z]", pw):
        return False
    if not re.search(r"\d", pw):
        return False
    return True


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)

    @field_validator("password")
    @classmethod
    def _strong_pw(cls, v: str) -> str:
        if not _password_ok(v):
            raise ValueError(
                "Password must be at least 10 characters and include a letter and a digit."
            )
        return v


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


async def _user_to_public(db, user: Dict[str, Any]) -> UserPublic:
    has_betway = await db.betway_accounts.count_documents({"user_id": user["id"]}) > 0
    return UserPublic(
        id=user["id"],
        email=user["email"],
        created_at=user["created_at"],
        has_betway_account=has_betway,
        is_admin=bool(user.get("is_admin")),
        is_gold=bool(user.get("is_gold")),
        plan_tier=user.get("plan_tier"),
        member_tier=_user_tier(user),
        language=(user.get("language") or "en"),
        currency=(user.get("currency") or "USD").upper(),
        tv_country=(user.get("tv_country") or None),
    )


def build_auth_router(db) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])
    get_current_user = build_auth_deps(db)

    @router.post("/register", response_model=TokenResponse)
    async def register(payload: RegisterRequest, request: Request):
        login_ip_limiter.check(request)
        email = payload.email.lower().strip()
        existing = await db.users.find_one({"email": email}, {"_id": 0, "id": 1})
        if existing:
            # Generic message — don't leak account existence
            raise HTTPException(status_code=400, detail="Could not create account")
        doc = new_user_doc(email, payload.password)
        await db.users.insert_one(doc)
        token = create_access_token(doc["id"], doc["email"])
        pub = await _user_to_public(db, doc)
        return TokenResponse(access_token=token, user=pub)

    @router.post("/login", response_model=TokenResponse)
    async def login(payload: LoginRequest, request: Request):
        login_ip_limiter.check(request)
        email = payload.email.lower().strip()
        # Lockout check FIRST — before any password work — so an attacker
        # can't fish for whether an account exists by timing responses.
        await check_login_lockout(db, email)

        user = await db.users.find_one({"email": email}, {"_id": 0})
        bad_credentials = (
            not user
            or not verify_password(payload.password, user.get("password_hash", ""))
        )
        if bad_credentials:
            if user:
                await record_failed_login(db, email)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid email or password",
            )

        await record_successful_login(db, email)

        # Iter 234 — an admin may have flagged this account as disabled
        # via /api/admin/users.  Reject *after* a valid password check
        # so failed-login telemetry stays accurate, but BEFORE issuing
        # a JWT so the user can't slip past the gate.
        if user.get("disabled"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This account has been disabled. Contact support.",
            )

        token = create_access_token(user["id"], user["email"])
        pub = await _user_to_public(db, user)
        return TokenResponse(access_token=token, user=pub)

    @router.get("/me", response_model=UserPublic)
    async def me(current=Depends(get_current_user)):
        return await _user_to_public(db, current)

    return router
