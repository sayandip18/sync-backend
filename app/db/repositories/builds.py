"""Build jobs, the clean-table catalog, and reads of clean rows and rejected values."""

from __future__ import annotations

import base64
import json
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from app.db.util import row, rows, scalar
from app.tenancy import TenantContext

CLAIM_LOCK_KEY = 7_265_002  # serialises job claiming so the per-tenant cap is exact


# -- jobs ------------------------------------------------------------------------------------------


def enqueue_job(
    conn: psycopg.Connection, ctx: TenantContext, dataset: str, version: int
) -> tuple[UUID, bool]:
    """Queue a build. If this version is already queued, return that job instead (DESIGN 8.5)."""
    r = row(
        conn,
        "INSERT INTO registry.build_jobs (tenant_id, dataset, version) VALUES (%s, %s, %s) "
        "ON CONFLICT (tenant_id, dataset, version) WHERE status = 'queued' DO NOTHING RETURNING id",
        (ctx.tenant_id, dataset, version),
    )
    if r is not None:
        return r["id"], True
    existing = row(
        conn,
        "SELECT id FROM registry.build_jobs WHERE tenant_id = %s AND dataset = %s AND version = %s "
        "AND status = 'queued'",
        (ctx.tenant_id, dataset, version),
    )
    assert existing is not None
    return existing["id"], False


def get_job(conn: psycopg.Connection, ctx: TenantContext, job_id: UUID) -> dict[str, Any] | None:
    return row(
        conn,
        "SELECT id, dataset, version, status, rows_received, rows_loaded, rows_rejected, error "
        "FROM registry.build_jobs WHERE tenant_id = %s AND id = %s",
        (ctx.tenant_id, job_id),
    )


def claim_job(conn: psycopg.Connection, per_tenant_cap: int) -> dict[str, Any] | None:
    """Take the next queued job, fairly across tenants, within the per-tenant running cap.

    Tenants with fewer running builds go first, so one school group's backlog cannot starve another.
    """
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (CLAIM_LOCK_KEY,))
    return row(
        conn,
        "WITH running AS (SELECT tenant_id, count(*) AS n FROM registry.build_jobs "
        "  WHERE status = 'running' GROUP BY tenant_id), "
        "next AS (SELECT j.id FROM registry.build_jobs j LEFT JOIN running r USING (tenant_id) "
        "  WHERE j.status = 'queued' AND COALESCE(r.n, 0) < %s "
        "  ORDER BY COALESCE(r.n, 0), j.created_at LIMIT 1 FOR UPDATE OF j SKIP LOCKED) "
        "UPDATE registry.build_jobs b SET status = 'running', started_at = now() FROM next "
        "WHERE b.id = next.id RETURNING b.id, b.tenant_id, b.dataset, b.version",
        (per_tenant_cap,),
    )


def fail_job(conn: psycopg.Connection, job_id: UUID, error: str) -> None:
    conn.execute(
        "UPDATE registry.build_jobs SET status = 'failed', error = %s, finished_at = now() WHERE id = %s",
        (error[:1000], job_id),
    )


def recover_interrupted(conn: psycopg.Connection) -> int:
    """After a crash no build is really running: fail those jobs with a message a person can act on."""
    cur = conn.execute(
        "UPDATE registry.build_jobs SET status = 'failed', finished_at = now(), "
        "error = 'The service restarted while this build was running. Start the build again.' "
        "WHERE status = 'running'"
    )
    return cur.rowcount


def orphaned_side_tables(conn: psycopg.Connection) -> list[str]:
    return [
        r["tablename"]
        for r in rows(
            conn,
            "SELECT tablename FROM pg_tables WHERE schemaname = 'clean' "
            "AND tablename ~ '^ct_[0-9]+_b[0-9a-f]{32}$'",
        )
    ]


# -- catalog ---------------------------------------------------------------------------------------


def ensure_clean_table(
    conn: psycopg.Connection,
    ctx: TenantContext,
    dataset: str,
    version: int,
    cmap: list[dict[str, Any]],
) -> int:
    """The catalog row (and so the physical name clean.ct_<id>) for a version, created once."""
    conn.execute(
        "INSERT INTO registry.clean_tables (tenant_id, dataset, version, column_map) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (tenant_id, dataset, version) DO NOTHING",
        (ctx.tenant_id, dataset, version, Jsonb(cmap)),
    )
    return scalar(
        conn,
        "SELECT id FROM registry.clean_tables WHERE tenant_id = %s AND dataset = %s AND version = %s",
        (ctx.tenant_id, dataset, version),
    )


def mark_clean_table_failed(conn: psycopg.Connection, clean_table_id: int) -> None:
    # A rebuild that fails leaves the previous complete build readable: only a never-built one fails.
    conn.execute(
        "UPDATE registry.clean_tables SET status = 'failed' WHERE id = %s AND status = 'building'",
        (clean_table_id,),
    )


def clean_table(
    conn: psycopg.Connection, ctx: TenantContext, dataset: str, version: int
) -> dict[str, Any] | None:
    return row(
        conn,
        "SELECT id, version, status, column_map FROM registry.clean_tables "
        "WHERE tenant_id = %s AND dataset = %s AND version = %s",
        (ctx.tenant_id, dataset, version),
    )


def default_clean_table(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> dict[str, Any] | None:
    """The active version if one was activated (bonus), else the highest completed build."""
    return row(
        conn,
        "SELECT c.id, c.version, c.status, c.column_map FROM registry.clean_tables c "
        "LEFT JOIN registry.datasets d ON d.tenant_id = c.tenant_id AND d.dataset = c.dataset "
        "WHERE c.tenant_id = %s AND c.dataset = %s AND c.status = 'ready' "
        "ORDER BY (c.version = d.active_version) DESC NULLS LAST, c.version DESC LIMIT 1",
        (ctx.tenant_id, dataset),
    )


# -- keyset pages ----------------------------------------------------------------------------------


class BadCursor(ValueError):
    pass


def encode_cursor(parts: list[Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(parts).encode()).decode().rstrip("=")


def decode_cursor(cursor: str, shape: tuple[type, ...]) -> list[Any]:
    try:
        parts = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, UnicodeDecodeError):
        raise BadCursor("cursor is not valid") from None
    ok = isinstance(parts, list) and len(parts) == len(shape)
    if not ok or not all(isinstance(p, t) for p, t in zip(parts, shape, strict=True)):
        raise BadCursor("cursor is not valid")
    return parts


def rows_page(
    conn: psycopg.Connection,
    clean_table_id: int,
    cmap: list[dict[str, Any]],
    limit: int,
    cursor: list[Any] | None,
) -> list[dict[str, Any]]:
    """limit + 1 rows after the cursor, ordered by (source_file, source_row). No OFFSET."""
    cols = sql.SQL(", ").join(sql.Identifier(m["physical"]) for m in cmap)
    q = sql.SQL("SELECT source_file, source_row{sep}{cols} FROM clean.{t}").format(
        sep=sql.SQL(", " if cmap else ""), cols=cols, t=sql.Identifier(f"ct_{clean_table_id}")
    )
    params: list[Any] = []
    if cursor is not None:
        q += sql.SQL(" WHERE (source_file, source_row) > (%s, %s)")
        params += cursor
    q += sql.SQL(" ORDER BY source_file, source_row LIMIT %s")
    params.append(limit + 1)
    return rows(conn, q, params)


def rejected_page(
    conn: psycopg.Connection, clean_table_id: int, limit: int, cursor: list[Any] | None
) -> list[dict[str, Any]]:
    """Ordered by source_file, source_row, column; duplicate_id (column NULL) sorts after named columns."""
    q = (
        "SELECT source_file, source_row, column_name, value, reason FROM registry.rejected_values "
        "WHERE clean_table_id = %s"
    )
    params: list[Any] = [clean_table_id]
    if cursor is not None:
        q += (
            " AND (source_file, source_row, (column_name IS NULL), COALESCE(column_name, '')) "
            "> (%s, %s, %s, %s)"
        )
        params += cursor
    q += " ORDER BY source_file, source_row, (column_name IS NULL), column_name LIMIT %s"
    params.append(limit + 1)
    return rows(conn, q, params)
