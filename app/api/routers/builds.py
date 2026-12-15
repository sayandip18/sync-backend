from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request

from app.api.deps import Tenant
from app.api.schemas import BuildIn
from app.services.builds import BuildService
from app.services.clean_data import CleanDataService

router = APIRouter(prefix="/v1/tenants/{tenant}", tags=["builds"])


def _builds(request: Request) -> BuildService:
    return request.app.state.builds


def _data(request: Request) -> CleanDataService:
    return request.app.state.clean_data


@router.post("/datasets/{dataset}/builds", status_code=202)
def start_build(dataset: str, body: BuildIn, ctx: Tenant, request: Request) -> dict[str, Any]:
    return {"job_id": str(_builds(request).enqueue(ctx, dataset, body.version))}


@router.get("/jobs/{job_id}")
def get_job(job_id: str, ctx: Tenant, request: Request) -> dict[str, Any]:
    return _builds(request).get_job(ctx, job_id)


@router.get("/datasets/{dataset}/rows")
def get_rows(
    dataset: str,
    ctx: Tenant,
    request: Request,
    version: int | None = None,
    limit: Annotated[int, Query()] = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    return _data(request).rows(ctx, dataset, version, limit, cursor)


@router.get("/datasets/{dataset}/rejected")
def get_rejected(
    dataset: str,
    version: int,
    ctx: Tenant,
    request: Request,
    limit: Annotated[int, Query()] = 100,
    cursor: str | None = None,
) -> dict[str, Any]:
    return _data(request).rejected(ctx, dataset, version, limit, cursor)
