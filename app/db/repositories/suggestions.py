"""Stored suggestions and their latest check result."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app.db.util import row
from app.tenancy import TenantContext


def insert(
    conn: psycopg.Connection,
    ctx: TenantContext,
    suggestion_id: UUID,
    dataset: str,
    payload: dict[str, Any],
    decision: str,
    change_type: str | None,
    checks: list[dict[str, Any]],
    status: str,
) -> None:
    conn.execute(
        "INSERT INTO registry.suggestions (id, tenant_id, dataset, payload, decision, change_type, checks, "
        "status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
        (
            suggestion_id,
            ctx.tenant_id,
            dataset,
            Jsonb(payload),
            decision,
            change_type,
            Jsonb(checks),
            status,
        ),
    )


def get(
    conn: psycopg.Connection, ctx: TenantContext, suggestion_id: UUID, lock: bool = False
) -> dict[str, Any] | None:
    return row(
        conn,
        "SELECT id, dataset, payload, decision, change_type, checks, status, resulting_version "
        "FROM registry.suggestions WHERE tenant_id = %s AND id = %s" + (" FOR UPDATE" if lock else ""),
        (ctx.tenant_id, suggestion_id),
    )


def mark_decided(
    conn: psycopg.Connection,
    ctx: TenantContext,
    suggestion_id: UUID,
    decision: str,
    status: str,
    resulting_version: int | None,
    change_type: str | None,
    checks: list[dict[str, Any]],
    overrides: list[dict[str, Any]] | None = None,
    decided_by: str | None = None,
) -> None:
    conn.execute(
        "UPDATE registry.suggestions SET decision = %s, status = %s, resulting_version = %s, "
        "change_type = %s, checks = %s, overrides = %s, decided_by = %s, decided_at = %s "
        "WHERE tenant_id = %s AND id = %s",
        (
            decision,
            status,
            resulting_version,
            change_type,
            Jsonb(checks),
            None if overrides is None else Jsonb(overrides),
            decided_by,
            datetime.now(UTC),
            ctx.tenant_id,
            suggestion_id,
        ),
    )
