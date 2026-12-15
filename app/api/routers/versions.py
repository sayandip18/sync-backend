from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from app.api.deps import Tenant
from app.services.versions import VersionService

router = APIRouter(prefix="/v1/tenants/{tenant}", tags=["versions"])


def _svc(request: Request) -> VersionService:
    return request.app.state.versions


@router.get("/datasets/{dataset}/versions")
def list_versions(dataset: str, ctx: Tenant, request: Request) -> dict[str, Any]:
    return _svc(request).list(ctx, dataset)


@router.get("/datasets/{dataset}/versions/{version}")
def get_version(dataset: str, version: int, ctx: Tenant, request: Request) -> dict[str, Any]:
    return _svc(request).get(ctx, dataset, version)


@router.post("/datasets/{dataset}/versions/{version}/activate")
def activate_version(dataset: str, version: int, ctx: Tenant, request: Request) -> dict[str, Any]:
    return request.app.state.activation.activate(ctx, dataset, version)


@router.post("/datasets/{dataset}/versions/{version}/rollback")
def rollback_version(dataset: str, version: int, ctx: Tenant, request: Request) -> dict[str, Any]:
    return request.app.state.activation.rollback(ctx, dataset, version)
