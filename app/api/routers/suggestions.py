from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.api.deps import Tenant
from app.api.schemas import ApprovalIn, SuggestionIn
from app.services.suggestions import SuggestionService

router = APIRouter(prefix="/v1/tenants/{tenant}", tags=["suggestions"])


def _svc(request: Request) -> SuggestionService:
    return request.app.state.suggestions


@router.post("/suggestions", status_code=201)
def create_suggestion(body: SuggestionIn, ctx: Tenant, request: Request) -> dict[str, Any]:
    return _svc(request).submit(ctx, body)


@router.get("/suggestions/{suggestion_id}")
def get_suggestion(suggestion_id: str, ctx: Tenant, request: Request) -> dict[str, Any]:
    return _svc(request).get(ctx, suggestion_id)


@router.post("/suggestions/{suggestion_id}/approve")
def approve_suggestion(suggestion_id: str, body: ApprovalIn, ctx: Tenant, request: Request) -> dict[str, Any]:
    return _svc(request).approve(ctx, suggestion_id, body)
