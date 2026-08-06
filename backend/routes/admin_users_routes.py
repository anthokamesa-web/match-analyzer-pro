"""
Iter 234 — Admin user-management routes.

Mounted at ``/api/admin/users/*``.  Lets an admin (``is_admin=true``)
list, search, inspect, modify, disable/enable, reset-password, and
hard-delete any registered user.

Security
--------
* Every endpoint is gated by ``build_admin_dep(db)`` — non-admin
  callers receive 403.
* An admin can never demote / disable / delete themselves to avoid
  accidental lockouts (a project with one admin is a one-deploy-away
  from being unmanageable).
* Password resets return the new password ONCE in the response so the
  admin can hand it to the user out-of-band.  We never log it.
* Login enforcement: ``disabled=true`` users are rejected at login
  with HTTP 403.  See `auth_routes.login` patch.

Endpoints
---------
* ``GET    /admin/users``                   — paginated list + search
* ``GET    /admin/users/stats``             — counts: total / admin /
                                              disabled / Betway-connected
* ``GET    /admin/users/{user_id}``         — single user detail
* ``PATCH  /admin/users/{user_id}``         — partial update (admin
                                              flag, disabled flag,
                                              language, currency,
                                              tv_country)
* ``POST   /admin/users/{user_id}/reset-password``
                                            — generate a new random
                                              password, hash & store it,
                                              return the plaintext ONCE
* ``DELETE /admin/users/{user_id}``         — hard delete user + all
                                              owned artefacts
                                              (betway_bets, slip
                                              ledger, snapshots, etc.)
"""
from __future__ import annotations

import logging
import secrets
import string
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, EmailStr

from auth import build_admin_dep, hash_password, is_admin_email

logger = logging.getLogger(__name__)

USERS_COL = "users"

# Collections that store per-user data we should clean up on hard
# delete.  All keyed by a string field that equals the user's ``id``
# (NOT their email).  The list is intentionally short — only collections
# we know exist; missing ones are no-ops thanks to ``delete_many``.
_PER_USER_COLLECTIONS = [
    ("betway_bets",                 "user_id"),
    ("betway_accounts",             "user_id"),
    ("betway_coach_active_slips",   "user_id"),
    ("daily_slips",                 "user_id"),
    ("daily_slip_archive",          "user_id"),
    ("progressive_strategy_runs",   "user_id"),
    ("progressive_strategy_configs","user_id"),
    ("user_alerts",                 "user_id"),
    ("user_email_subscriptions",    "user_id"),
    ("user_team_follows",           "user_id"),
    ("login_attempts",              "email"),  # keyed by email, not id
]


# ── Pydantic ───────────────────────────────────────────────────────────


class UserListRow(BaseModel):
    id: str
    email: EmailStr
    is_admin: bool = False
    is_gold: bool = False
    disabled: bool = False
    language: str = "en"
    currency: str = "USD"
    tv_country: Optional[str] = None
    has_betway_account: bool = False
    created_at: Optional[str] = None
    last_login_at: Optional[str] = None
    failed_login_count: int = 0


class UserListResponse(BaseModel):
    users: List[UserListRow]
    total: int
    limit: int
    skip: int


class UserStats(BaseModel):
    total: int
    admins: int
    disabled: int
    betway_connected: int
    gold: int = 0


class UserPatch(BaseModel):
    is_admin: Optional[bool] = None
    is_gold: Optional[bool] = None
    disabled: Optional[bool] = None
    language: Optional[str] = None
    currency: Optional[str] = None
    tv_country: Optional[str] = None


class ResetPasswordResponse(BaseModel):
    user_id: str
    email: EmailStr
    new_password: str


# ── helpers ────────────────────────────────────────────────────────────


def _sanitise(user: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a Mongo user doc → public dict (no password_hash, no _id)."""
    return {
        "id": user.get("id"),
        "email": user.get("email"),
        "is_admin": bool(user.get("is_admin", False)),
        "is_gold": bool(user.get("is_gold", False)),
        "disabled": bool(user.get("disabled", False)),
        "language": user.get("language") or "en",
        "currency": user.get("currency") or "USD",
        "tv_country": user.get("tv_country"),
        "has_betway_account": bool(user.get("betway_username_enc")),
        "created_at": user.get("created_at"),
        "last_login_at": user.get("last_login_at"),
        "failed_login_count": int(user.get("failed_login_count") or 0),
    }


def _gen_password(length: int = 14) -> str:
    """Generate a memorable-ish random password: 4 word-shaped chunks
    separated by dashes, plus two digits.  Uses `secrets` for entropy."""
    alphabet = string.ascii_letters + string.digits
    return "-".join(
        "".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)
    ) + "-" + "".join(secrets.choice(string.digits) for _ in range(2))


# ── Router ─────────────────────────────────────────────────────────────


def build_admin_users_router(db) -> APIRouter:
    router = APIRouter(prefix="/admin/users", tags=["admin-users"])
    require_admin = build_admin_dep(db)

    @router.get("", response_model=UserListResponse)
    async def list_users(
        q: Optional[str] = Query(None, description="Substring email search"),
        is_admin: Optional[bool] = Query(None),
        disabled: Optional[bool] = Query(None),
        limit: int = Query(50, ge=1, le=200),
        skip: int = Query(0, ge=0),
        _admin=Depends(require_admin),
    ) -> UserListResponse:
        filt: Dict[str, Any] = {}
        if q:
            # Substring search on email, case-insensitive.  $regex without
            # an index — fine at the current scale (~hundreds of users),
            # would need a text/Atlas Search index at scale.
            filt["email"] = {"$regex": q.strip(), "$options": "i"}
        if is_admin is not None:
            filt["is_admin"] = is_admin
        if disabled is not None:
            # `disabled` may be unset on legacy rows — treat absent as False
            if disabled:
                filt["disabled"] = True
            else:
                filt["$or"] = [{"disabled": False}, {"disabled": {"$exists": False}}]

        total = await db[USERS_COL].count_documents(filt)
        cursor = (
            db[USERS_COL]
            .find(filt, {"_id": 0, "password_hash": 0})
            .sort("created_at", -1)
            .skip(skip)
            .limit(limit)
        )
        users = [UserListRow(**_sanitise(u)) async for u in cursor]
        return UserListResponse(users=users, total=total, limit=limit, skip=skip)

    @router.get("/stats", response_model=UserStats)
    async def user_stats(_admin=Depends(require_admin)) -> UserStats:
        total = await db[USERS_COL].count_documents({})
        admins = await db[USERS_COL].count_documents({"is_admin": True})
        disabled = await db[USERS_COL].count_documents({"disabled": True})
        betway = await db[USERS_COL].count_documents({"betway_username_enc": {"$exists": True, "$ne": None}})
        gold = await db[USERS_COL].count_documents({"is_gold": True})
        return UserStats(total=total, admins=admins, disabled=disabled, betway_connected=betway, gold=gold)

    @router.get("/{user_id}", response_model=UserListRow)
    async def get_user(user_id: str, _admin=Depends(require_admin)) -> UserListRow:
        user = await db[USERS_COL].find_one(
            {"id": user_id}, {"_id": 0, "password_hash": 0}
        )
        if not user:
            raise HTTPException(404, "User not found")
        return UserListRow(**_sanitise(user))

    @router.patch("/{user_id}", response_model=UserListRow)
    async def patch_user(
        user_id: str,
        body: UserPatch,
        admin=Depends(require_admin),
    ) -> UserListRow:
        if not any(v is not None for v in body.model_dump().values()):
            raise HTTPException(400, "No fields to update")

        # Self-protection: an admin cannot demote or disable themselves.
        if user_id == admin.get("id"):
            if body.is_admin is False:
                raise HTTPException(400, "You cannot remove your own admin flag — ask another admin to do it.")
            if body.disabled is True:
                raise HTTPException(400, "You cannot disable your own account.")

        existing = await db[USERS_COL].find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
        if not existing:
            raise HTTPException(404, "User not found")

        # If the target email is in ADMIN_EMAILS (env-baked admin), block
        # demotion — the next startup ``promote_admin_emails`` would just
        # flip it back, which is confusing.
        if body.is_admin is False and is_admin_email(existing.get("email", "")):
            raise HTTPException(
                400,
                f"{existing['email']} is in ADMIN_EMAILS — remove it from "
                "the env var before demoting, otherwise the next deploy "
                "will re-promote them.",
            )

        update: Dict[str, Any] = {
            k: v for k, v in body.model_dump().items() if v is not None
        }
        update["updated_at"] = datetime.now(timezone.utc).isoformat()
        if "disabled" in update and update["disabled"]:
            update["disabled_at"] = datetime.now(timezone.utc).isoformat()
            update["disabled_by"] = admin.get("id")
        await db[USERS_COL].update_one({"id": user_id}, {"$set": update})

        fresh = await db[USERS_COL].find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
        logger.info(
            "[admin-users] %s patched %s — %s",
            admin.get("email"), existing.get("email"), list(update.keys()),
        )
        return UserListRow(**_sanitise(fresh))

    @router.post("/{user_id}/reset-password", response_model=ResetPasswordResponse)
    async def reset_password(
        user_id: str, admin=Depends(require_admin)
    ) -> ResetPasswordResponse:
        user = await db[USERS_COL].find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
        if not user:
            raise HTTPException(404, "User not found")

        new_pw = _gen_password()
        await db[USERS_COL].update_one(
            {"id": user_id},
            {"$set": {
                "password_hash": hash_password(new_pw),
                "password_reset_at": datetime.now(timezone.utc).isoformat(),
                "password_reset_by": admin.get("id"),
                # Clear any active lockout / failed-login state so the
                # user can sign in immediately with the new password.
                "failed_login_count": 0,
                "locked_until": None,
            }},
        )
        logger.info("[admin-users] %s reset password for %s", admin.get("email"), user.get("email"))
        return ResetPasswordResponse(
            user_id=user_id, email=user["email"], new_password=new_pw
        )

    @router.delete("/{user_id}")
    async def delete_user(user_id: str, admin=Depends(require_admin)) -> Dict[str, Any]:
        if user_id == admin.get("id"):
            raise HTTPException(400, "You cannot delete your own account.")

        user = await db[USERS_COL].find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
        if not user:
            raise HTTPException(404, "User not found")

        email = user.get("email")
        # Cascade delete per-user artefacts.  Missing collections are
        # silently no-ops.
        cascade_counts: Dict[str, int] = {}
        for col, key in _PER_USER_COLLECTIONS:
            try:
                lookup_val = email if key == "email" else user_id
                r = await db[col].delete_many({key: lookup_val})
                cascade_counts[col] = r.deleted_count
            except Exception as e:
                logger.warning(f"[admin-users] cascade delete on '{col}' failed: {e}")
                cascade_counts[col] = -1

        del_res = await db[USERS_COL].delete_one({"id": user_id})
        logger.info(
            "[admin-users] %s DELETED user %s (cascades=%s)",
            admin.get("email"), email, cascade_counts,
        )
        return {
            "deleted": del_res.deleted_count == 1,
            "email": email,
            "cascade": cascade_counts,
        }

    return router
