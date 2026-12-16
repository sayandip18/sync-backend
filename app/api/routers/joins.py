from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.api.api_types import SideSpec
from app.api.deps import Tenant
from app.api.schemas import JoinIn
from app.services.joins import JoinService

router = APIRouter(prefix="/v1/tenants/{tenant}", tags=["joins"])


@router.post("/joins/check")
def check_join(body: JoinIn, ctx: Tenant, request: Request) -> dict[str, Any]:
    svc: JoinService = request.app.state.joins
    return svc.check(
        ctx,
        SideSpec(body.left.dataset, body.left.column, body.left.version),
        SideSpec(body.right.dataset, body.right.column, body.right.version),
    )
