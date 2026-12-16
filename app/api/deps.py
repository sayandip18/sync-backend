"""Tenant resolution: the single enforcement point for isolation (R17, DESIGN 9.2).

A missing or unknown key is 401. A valid key on another tenant's path is 404, the same answer as a
tenant that does not exist, so existence is never confirmed.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Request
from psycopg_pool import ConnectionPool

from app.api.errors import ProblemError, not_found
from app.logging import tenant_var
from app.tenancy import TenantContext, TenantDirectory


async def tenant_context(
    tenant: str,
    request: Request,
    x_api_key: Annotated[str | None, Header()] = None,
) -> TenantContext:
    directory: TenantDirectory = request.app.state.tenants
    owner = directory.tenant_for(x_api_key)
    if owner is None:
        raise ProblemError(
            401,
            "unauthorized",
            "Send a valid X-Api-Key header for your school group.",
        )
    if owner != tenant:
        raise not_found("The school group")
    tenant_var.set(owner)  # async dependency: runs in the request task, so later code sees it
    return TenantContext(owner)


Tenant = Annotated[TenantContext, Depends(tenant_context)]


def get_pool(request: Request) -> ConnectionPool:
    return request.app.state.pool
