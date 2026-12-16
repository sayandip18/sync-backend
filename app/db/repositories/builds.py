"""Build jobs, the clean-table catalog, and reads of clean rows and rejected values."""

from __future__ import annotations

import base64
import json
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from app.db.locks import with_short_locks
from app.db.util import row, rows, scalar
from app.tenancy import TenantContext

CLAIM_LOCK_KEY = 7_265_002  # serialises claiming and recovery, so the per-tenant cap is exact
MAX_ATTEMPTS = 2  # a job whose worker died is tried once more, then failed
INTERRUPTED = "The service stopped while this build was running. Start the build again."
# Held by the worker's session for as long as it runs the job. PostgreSQL releases it when that session
# ends for any reason, so "running, but the lock is free" means nobody is working on the job.
_JOB_LOCK = "hashtextextended('build_job|' || %s::text, 0)"


# -- jobs ------------------------------------------------------------------------------------------


def enqueue_job(
    conn: psycopg.Connection, ctx: TenantContext, dataset: str, version: int
) -> tuple[UUID, bool]:
    """Queue a build. If this version is already queued, return that job instead (DESIGN 8.5)."""
    while True:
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
        if existing is not None:
            return existing["id"], False
        # A worker claimed the queued job between the two statements: there is room to queue again.


def get_job(conn: psycopg.Connection, ctx: TenantContext, job_id: UUID) -> dict[str, Any] | None:
    return row(
        conn,
        "SELECT id, dataset, version, status, rows_received, rows_loaded, rows_rejected, error "
        "FROM registry.build_jobs WHERE tenant_id = %s AND id = %s",
        (ctx.tenant_id, job_id),
    )


def claim_job(conn: psycopg.Connection, per_tenant_cap: int) -> dict[str, Any] | None:
    """Take the next queued job for this session, in turn across tenants, within the per-tenant cap.

    Fewest running builds first, then the tenant whose last build started longest ago, then the oldest
    job. Without the middle rule a tenant at zero running builds would always win on age, so one backlog
    would run to its end before anyone else. A version already being built is skipped: the job would
    only hold a worker while it waits.

    The caller's session holds the job's lock until `release_job` (or until the session ends).
    """
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (CLAIM_LOCK_KEY,))
        job = row(
            conn,
            "WITH running AS (SELECT tenant_id, count(*) AS n FROM registry.build_jobs "
            "  WHERE status = 'running' GROUP BY tenant_id), "
            "next AS (SELECT j.id FROM registry.build_jobs j LEFT JOIN running r USING (tenant_id) "
            "  CROSS JOIN LATERAL (SELECT max(t.started_at) AS at FROM registry.build_jobs t "
            "    WHERE t.tenant_id = j.tenant_id) last_turn "
            "  WHERE j.status = 'queued' AND COALESCE(r.n, 0) < %s "
            "  AND NOT EXISTS (SELECT 1 FROM registry.build_jobs s WHERE s.status = 'running' "
            "    AND (s.tenant_id, s.dataset, s.version) = (j.tenant_id, j.dataset, j.version)) "
            "  ORDER BY COALESCE(r.n, 0), last_turn.at NULLS FIRST, j.created_at LIMIT 1 "
            "  FOR UPDATE OF j SKIP LOCKED) "
            "UPDATE registry.build_jobs b SET status = 'running', started_at = clock_timestamp(), "
            "attempts = attempts + 1 FROM next "
            "WHERE b.id = next.id RETURNING b.id, b.tenant_id, b.dataset, b.version",
            (per_tenant_cap,),
        )
        if job is not None:
            # Before the commit: nobody may ever see the job running with its lock free.
            conn.execute("SELECT pg_advisory_lock(" + _JOB_LOCK + ")", (job["id"],))
    return job


def release_job(conn: psycopg.Connection, job_id: UUID) -> None:
    conn.execute("SELECT pg_advisory_unlock(" + _JOB_LOCK + ")", (job_id,))


def fail_job(conn: psycopg.Connection, job_id: UUID, error: str) -> None:
    conn.execute(
        "UPDATE registry.build_jobs SET status = 'failed', error = %s, finished_at = now() "
        "WHERE id = %s AND status = 'running'",
        (error[:1000], job_id),
    )


def requeue_job(conn: psycopg.Connection, job_id: UUID, count_attempt: bool) -> None:
    """Put an interrupted job back in the queue. If its version was queued again meanwhile, that newer
    job does the work and this one is failed (one queued job per version)."""
    try:
        with conn.transaction():
            conn.execute(
                "UPDATE registry.build_jobs SET status = 'queued', attempts = attempts - %s "
                "WHERE id = %s AND status = 'running'",
                (0 if count_attempt else 1, job_id),
            )
    except psycopg.errors.UniqueViolation:
        fail_job(conn, job_id, "This build was interrupted; a newer build of this version replaces it.")


def recover_interrupted(conn: psycopg.Connection) -> int:
    """Queue again (or fail, after MAX_ATTEMPTS) the jobs whose worker is gone. Live ones are left alone."""
    n = 0
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (CLAIM_LOCK_KEY,))
        for j in rows(conn, "SELECT id, attempts FROM registry.build_jobs WHERE status = 'running'"):
            if not scalar(conn, "SELECT pg_try_advisory_xact_lock(" + _JOB_LOCK + ")", (j["id"],)):
                continue
            n += 1
            if j["attempts"] < MAX_ATTEMPTS:
                requeue_job(conn, j["id"], count_attempt=True)
            else:
                fail_job(conn, j["id"], INTERRUPTED)
    return n


def drop_orphaned_side_tables(conn: psycopg.Connection) -> int:
    """Half-built tables left by workers that are gone. The job id in the name says whose each one is."""
    found = rows(
        conn,
        "SELECT tablename, right(tablename, 32)::uuid AS job_id FROM pg_tables WHERE schemaname = 'clean' "
        "AND tablename ~ '^ct_[0-9]+_b[0-9a-f]{32}$'",
    )
    n = 0
    for t in found:
        with conn.transaction():
            if scalar(conn, "SELECT pg_try_advisory_xact_lock(" + _JOB_LOCK + ")", (t["job_id"],)):
                conn.execute(
                    sql.SQL("DROP TABLE IF EXISTS clean.{t}").format(t=sql.Identifier(t["tablename"]))
                )
                n += 1
    return n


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
        "SELECT id, version, status, column_map, built_at FROM registry.clean_tables "
        "WHERE tenant_id = %s AND dataset = %s AND version = %s",
        (ctx.tenant_id, dataset, version),
    )


def default_clean_table(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> dict[str, Any] | None:
    """The active version if one was activated (bonus), else the highest completed build."""
    return row(
        conn,
        "SELECT c.id, c.version, c.status, c.column_map, c.built_at FROM registry.clean_tables c "
        "LEFT JOIN registry.datasets d ON d.tenant_id = c.tenant_id AND d.dataset = c.dataset "
        "WHERE c.tenant_id = %s AND c.dataset = %s AND c.status = 'ready' "
        "ORDER BY (c.version = d.active_version) DESC NULLS LAST, c.version DESC LIMIT 1",
        (ctx.tenant_id, dataset),
    )


# -- pruning -----------------------------------------------------------------------------------------

_PRUNABLE = (
    "SELECT * FROM (SELECT c.id, c.tenant_id, c.dataset, c.version, "
    "COALESCE(pg_total_relation_size(to_regclass('clean.ct_' || c.id)), 0) AS bytes, "
    "row_number() OVER (PARTITION BY c.tenant_id, c.dataset ORDER BY c.version DESC) AS age, "
    "c.version IN (COALESCE(d.active_version, 0), COALESCE(d.previous_active_version, 0)) AS in_use "
    "FROM registry.clean_tables c JOIN registry.datasets d USING (tenant_id, dataset) "
    "WHERE c.status = 'ready') t WHERE age > %s AND NOT in_use"
)


def prunable_clean_tables(conn: psycopg.Connection, keep: int) -> list[dict[str, Any]]:
    """Completed builds that are neither active, nor the rollback target, nor among the newest `keep`."""
    return rows(conn, _PRUNABLE + " ORDER BY tenant_id, dataset, version", (keep,))


def drop_clean_table(conn: psycopg.Connection, clean_table_id: int, keep: int) -> bool:
    """Drop one old build with its rejected values. False if it is in use, being built or now kept."""

    def drop() -> bool:
        # Locking the dataset keeps activation and swaps out, so "not in use" stays true until commit.
        ds = row(
            conn,
            "SELECT c.tenant_id, c.dataset, c.version FROM registry.clean_tables c "
            "JOIN registry.datasets d USING (tenant_id, dataset) WHERE c.id = %s FOR UPDATE OF d",
            (clean_table_id,),
        )
        still = row(conn, _PRUNABLE + " AND id = %s", (keep, clean_table_id))
        if ds is None or still is None:
            return False
        name = version_lock_name(ds["tenant_id"], ds["dataset"], ds["version"])
        if not scalar(conn, "SELECT pg_try_advisory_xact_lock(hashtextextended(%s, 0))", (name,)):
            return False
        conn.execute(
            sql.SQL("DROP TABLE IF EXISTS clean.{t}").format(t=sql.Identifier(f"ct_{clean_table_id}"))
        )
        conn.execute("DELETE FROM registry.clean_tables WHERE id = %s", (clean_table_id,))
        return True

    try:
        return with_short_locks(conn, drop, attempts=3)
    except psycopg.errors.LockNotAvailable:
        return False


def version_lock_name(tenant_id: str, dataset: str, version: int) -> str:
    """A build holds the advisory lock with this name from start to swap."""
    return f"{tenant_id}|{dataset}|{version}"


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
