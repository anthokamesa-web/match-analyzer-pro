"""
JWT + bcrypt auth utilities for NDAKUBET.

Exposes:
  - hash_password / verify_password
  - create_access_token / decode_access_token
  - get_current_user (FastAPI dependency)

Users are stored in MongoDB `users` collection with string UUID `id`.
"""
from __future__ import annotations

import hashlib
import logging
import os
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any

import bcrypt
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel, EmailStr, Field

logger = logging.getLogger(__name__)

JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_ALGO = "HS256"
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "43200"))  # 30 days (Iter 113)

# Iter 141 — log a SHA-256 fingerprint of JWT_SECRET at module load so we
# can confirm in production logs that all replicas share the same secret
# (and that it persists across redeploys).  Only the first 12 hex chars
# are logged — they're cryptographically useless for forging tokens but
# unique enough to spot a mismatch.  Empty secret is loudly flagged.
if JWT_SECRET:
    _jwt_secret_fp = hashlib.sha256(JWT_SECRET.encode("utf-8")).hexdigest()[:12]
    logger.info(
        "[auth] JWT_SECRET loaded — sha256 fingerprint=%s, expiry=%dm",
        _jwt_secret_fp, JWT_EXPIRE_MINUTES,
    )
else:
    logger.error(
        "[auth] JWT_SECRET is EMPTY — all tokens will validate against '' and "
        "any pod restart that re-reads .env can invalidate sessions. SET A REAL SECRET."
    )

# Hard-coded baseline admins — these emails are ALWAYS admin regardless
# of the ADMIN_EMAILS env var.  Bootstrapping a new environment (preview,
# staging, prod) requires zero deploy-config to get admin access for
# trusted operators.  Additional admins can still be added via the
# ADMIN_EMAILS env var.
BASELINE_ADMIN_EMAILS = {
    "admin@ndakubet.com",
    "nzomatankama@yahoo.com",
}

# Union of baseline + env-var-configured admins.  Auto-promotes on
# register/login + via the startup task in `promote_admin_emails`.
ADMIN_EMAILS = BASELINE_ADMIN_EMAILS | {
    e.strip().lower()
    for e in (os.environ.get("ADMIN_EMAILS", "") or "").split(",")
    if e.strip()
}

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login", auto_error=False)


def is_admin_email(email: str) -> bool:
    return (email or "").lower().strip() in ADMIN_EMAILS


class UserPublic(BaseModel):
    id: str
    email: EmailStr
    created_at: str
    has_betway_account: bool = False
    is_admin: bool = False
    is_gold: bool = False   # Iter 251 — GOLD Membership premium tier
    plan_tier: Optional[str] = None   # paid membership tier (Stripe webhooks)
    member_tier: Optional[str] = None  # effective tier incl. admin / legacy Gold
    language: str = "en"
    currency: str = "USD"
    # Iter 136 — preferred country for "Where to Watch" TV broadcaster
    # highlighting.  ISO-style code; None until the user picks one.
    tv_country: Optional[str] = None


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserPublic


def hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except Exception:
        return False


def create_access_token(user_id: str, email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,
        "email": email,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=JWT_EXPIRE_MINUTES)).timestamp()),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


def decode_access_token(token: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except jwt.ExpiredSignatureError:
        logger.info("[auth] decode rejected: token-expired")
        return None
    except jwt.InvalidTokenError as exc:
        # Most common signature mismatches end up here.  Logging the
        # exception class (NOT the token) lets us spot "secret mismatch"
        # vs "malformed token" without leaking credentials.
        logger.info("[auth] decode rejected: %s", exc.__class__.__name__)
        return None


def build_auth_deps(db):
    """Return a `get_current_user` FastAPI dependency bound to the
    given Motor db.  See `build_admin_dep` for an admin-only variant."""

    async def get_current_user(token: Optional[str] = Depends(oauth2_scheme)) -> Dict[str, Any]:
        if not token:
            # Don't log on every anonymous request — the OAuth2 dependency
            # passes `None` whenever a route is hit without a Bearer header,
            # which is fine for public endpoints.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
        payload = decode_access_token(token)
        if not payload or "sub" not in payload:
            # decode_access_token has already logged WHY.
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
        try:
            user = await db.users.find_one(
                {"id": payload["sub"]}, {"_id": 0, "password_hash": 0}
            )
        except Exception as exc:
            # Mongo blip — return 503 so the frontend doesn't auto-logout
            # (it only clears the session on 401/403).
            logger.warning("[auth] users.find_one failed for sub=%s: %s", payload.get("sub"), exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Auth backend temporarily unavailable",
            )
        if not user:
            logger.warning("[auth] 401 reason=user-not-found sub=%s", payload.get("sub"))
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
        # Auto-promote env-listed admins on read so changes to ADMIN_EMAILS
        # take effect without a separate migration.
        if is_admin_email(user.get("email", "")) and not user.get("is_admin"):
            try:
                await db.users.update_one(
                    {"id": user["id"]}, {"$set": {"is_admin": True}}
                )
                user["is_admin"] = True
            except Exception:
                pass
        return user

    return get_current_user


async def promote_admin_emails(db) -> dict:
    """Iter 145be — Walk ADMIN_EMAILS and flip is_admin=true on every
    matching user row in the DB.  Runs at app startup so promotions
    take effect even before the user next logs in.

    Returns {scanned, promoted, missing} for logging.  Idempotent.
    """
    if not ADMIN_EMAILS:
        return {"scanned": 0, "promoted": 0, "missing": 0}
    promoted = 0
    missing_emails = []
    for email in ADMIN_EMAILS:
        user = await db.users.find_one({"email": email}, {"_id": 0, "id": 1, "is_admin": 1})
        if not user:
            missing_emails.append(email)
            continue
        if not user.get("is_admin"):
            try:
                res = await db.users.update_one(
                    {"id": user["id"]},
                    {"$set": {"is_admin": True}},
                )
                if res.modified_count == 1:
                    promoted += 1
            except Exception as exc:
                logger.warning("[admin-promote] %s failed: %s", email, exc)
    return {
        "scanned": len(ADMIN_EMAILS),
        "promoted": promoted,
        "missing": len(missing_emails),
        "missing_emails": missing_emails,
    }


def build_admin_dep(db):
    """Return a `get_current_admin` FastAPI dependency that requires
    `is_admin=True` on the resolved user."""
    get_current_user = build_auth_deps(db)

    async def get_current_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
        if not user.get("is_admin"):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
        return user

    return get_current_admin


def new_user_doc(email: str, password: str) -> Dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "email": email.lower().strip(),
        "password_hash": hash_password(password),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "is_admin": is_admin_email(email),
    }
