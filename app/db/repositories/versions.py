"""Versions: list, read, and the one-transaction save (DESIGN 8.3). Callers own the transaction."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from app.db.util import row, rows
from app.domain.diff import design_hash, diff
from app.domain.models import Column
from app.tenancy import TenantContext


@dataclass(frozen=True)
class SavedVersion:
    version: int
    change_type: str | None  # None when the design equals the latest version (nothing saved)
    created_at: datetime
    is_new: bool


def _columns(design: Any) -> list[Column]:
    data = design if isinstance(design, list) else json.loads(design)
    return [Column.from_dict(d) for d in data]


def latest_columns(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> list[Column] | None:
    r = row(
        conn,
        "SELECT v.design FROM registry.datasets d "
        "JOIN registry.dataset_versions v USING (tenant_id, dataset) "
        "WHERE d.tenant_id = %s AND d.dataset = %s AND v.version = d.latest_version",
        (ctx.tenant_id, dataset),
    )
    return None if r is None else _columns(r["design"])


def list_versions(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> list[dict[str, Any]]:
    return rows(
        conn,
        "SELECT version, change_type, created_at FROM registry.dataset_versions "
        "WHERE tenant_id = %s AND dataset = %s ORDER BY version",
        (ctx.tenant_id, dataset),
    )


def get_version(
    conn: psycopg.Connection, ctx: TenantContext, dataset: str, version: int
) -> dict[str, Any] | None:
    return row(
        conn,
        "SELECT version, change_type, design, created_at FROM registry.dataset_versions "
        "WHERE tenant_id = %s AND dataset = %s AND version = %s",
        (ctx.tenant_id, dataset, version),
    )


def version_columns(
    conn: psycopg.Connection, ctx: TenantContext, dataset: str, version: int
) -> list[Column] | None:
    r = get_version(conn, ctx, dataset, version)
    return None if r is None else _columns(r["design"])


def save_version(
    conn: psycopg.Connection,
    ctx: TenantContext,
    dataset: str,
    columns: list[Column],
    source_suggestion_id: UUID,
    allow_person_change: bool,
) -> SavedVersion | None:
    """Save `columns` as the next version, or return the identical latest one (R8).

    Returns None if the change needs a person and `allow_person_change` is False: the design moved
    between the caller's decision and this lock (the automatic path must never save it).
    """
    t = ctx.tenant_id
    # 1. Lock the dataset row (creating it if needed): this serialises version numbering.
    conn.execute(
        "INSERT INTO registry.datasets (tenant_id, dataset) VALUES (%s, %s) ON CONFLICT DO NOTHING",
        (t, dataset),
    )
    ds = row(
        conn,
        "SELECT latest_version FROM registry.datasets WHERE tenant_id = %s AND dataset = %s FOR UPDATE",
        (t, dataset),
    )
    assert ds is not None
    latest = ds["latest_version"]
    new_hash = design_hash(columns)

    previous: list[Column] | None = None
    if latest:
        cur = row(
            conn,
            "SELECT design, design_hash, created_at FROM registry.dataset_versions "
            "WHERE tenant_id = %s AND dataset = %s AND version = %s",
            (t, dataset, latest),
        )
        assert cur is not None
        # 2. Same design as the latest version: no new version. (Only the latest is compared, so
        #    going back to an older design is a new version.)
        if cur["design_hash"] == new_hash:
            return SavedVersion(latest, None, cur["created_at"], False)
        previous = _columns(cur["design"])

    # 3. Diff, 4. insert the next number, update the counter.
    change = diff(previous, columns)
    assert change.change_type is not None, "different hash must mean a different design"
    if change.needs_person and not allow_person_change:
        return None
    version = latest + 1
    created = row(
        conn,
        "INSERT INTO registry.dataset_versions (tenant_id, dataset, version, design, design_hash, "
        "change_type, changes, source_suggestion_id) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
        "RETURNING created_at",
        (
            t,
            dataset,
            version,
            Jsonb([c.to_dict() for c in columns]),
            new_hash,
            change.change_type,
            Jsonb(change.to_dict()),
            source_suggestion_id,
        ),
    )
    assert created is not None
    conn.execute(
        "UPDATE registry.datasets SET latest_version = %s WHERE tenant_id = %s AND dataset = %s",
        (version, t, dataset),
    )
    return SavedVersion(version, change.change_type, created["created_at"], True)
