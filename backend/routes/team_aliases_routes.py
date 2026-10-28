"""Team-name alias admin routes.

Mounted at ``/api/team-aliases/*``.  All endpoints are JWT-protected.
Entries are shared across every user (the user explicitly asked for
this on 2026-10-28), but every write stamps the acting user into
``created_by`` / ``updated_by`` for traceability.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import build_auth_deps
from team_name_aliases import (
    delete_alias,
    list_aliases,
    update_alias,
    upsert_alias,
)

logger = logging.getLogger(__name__)


class AliasIn(BaseModel):
    our_name: str = Field(min_length=1, max_length=128)
    betway_name: str = Field(min_length=1, max_length=128)


class AliasPatchIn(BaseModel):
    our_name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    betway_name: Optional[str] = Field(default=None, min_length=1, max_length=128)


def build_team_aliases_router(db) -> APIRouter:
    router = APIRouter(prefix="/team-aliases", tags=["team-aliases"])
    get_current_user = build_auth_deps(db)

    @router.get("")
    async def list_all(user=Depends(get_current_user)) -> Dict[str, Any]:
        items = await list_aliases(db)
        return {"items": items, "count": len(items)}

    @router.post("")
    async def create(body: AliasIn, user=Depends(get_current_user)) -> Dict[str, Any]:
        try:
            doc = await upsert_alias(
                db,
                our_name=body.our_name,
                betway_name=body.betway_name,
                created_by=user["id"],
                source="manual",
            )
            return doc
        except ValueError as e:
            raise HTTPException(400, str(e))

    @router.patch("/{alias_id}")
    async def patch(alias_id: str, body: AliasPatchIn,
                    user=Depends(get_current_user)) -> Dict[str, Any]:
        doc = await update_alias(
            db, alias_id,
            our_name=body.our_name,
            betway_name=body.betway_name,
            updated_by=user["id"],
        )
        if not doc:
            raise HTTPException(404, "alias not found")
        return doc

    @router.delete("/{alias_id}")
    async def delete(alias_id: str, user=Depends(get_current_user)) -> Dict[str, Any]:
        ok = await delete_alias(db, alias_id)
        if not ok:
            raise HTTPException(404, "alias not found")
        return {"ok": True, "id": alias_id}

    return router
