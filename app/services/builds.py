"""Clean-table builds: enqueue (API side) and run (worker side). DESIGN 8.5.

Run order, for one job:
  advisory lock on (tenant, dataset, version)      same-version builds take turns
  side table clean.ct_<id>_b<job>, no indexes      nothing readable is touched
  stage typed values + flags (one set-based pass)  rows_received counted here
  insert loaded rows, add keys, ANALYZE            indexes after the bulk load
  swap in ONE transaction                          rejected values and catalog, then the rename
Readers therefore see the previous complete build, or `not_built`, never a half-built table.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.api.errors import not_found
from app.db.locks import with_short_locks
from app.db.repositories import builds, raw, versions
from app.db.sql import build_sql as bsql
from app.db.sql import view_sql
from app.db.util import row
from app.domain.models import Column
from app.tenancy import TenantContext

log = logging.getLogger(__name__)
SWAP_TRIES = 40  # about 100 s: longer than any read the service itself allows


class _StepTimer:
    """Logs how long each build step took, so a slow build says where the time went."""

    def __init__(self, job_id: UUID) -> None:
        self.job_id, self.t = job_id, time.perf_counter()

    def __call__(self, name: str) -> None:
        now = time.perf_counter()
        log.info(
            "build step",
            extra={"fields": {"job_id": str(self.job_id), "step": name, "seconds": round(now - self.t, 2)}},
        )
        self.t = now


class BuildFailed(Exception):
    pass


@dataclass
class _State:
    """What cleanup needs to know if a build dies part-way."""

    clean_table_id: int | None = None
    side: str | None = None


def job_body(j: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": str(j["id"]),
        "dataset": j["dataset"],
        "version": j["version"],
        "status": j["status"],
        "rows_received": j["rows_received"],
        "rows_loaded": j["rows_loaded"],
        "rows_rejected": j["rows_rejected"],
        "error": j["error"],
    }


class BuildService:
    def __init__(self, pool: ConnectionPool, dsn: str, wake: Any = lambda: None) -> None:
        self.pool, self.dsn, self.wake = pool, dsn, wake

    # -- API side ------------------------------------------------------------------------------
    def enqueue(self, ctx: TenantContext, dataset: str, version: int) -> UUID:
        with self.pool.connection() as conn:
            if not raw.dataset_exists(conn, ctx, dataset):
                raise not_found(f"Dataset '{dataset}'")
            if versions.get_version(conn, ctx, dataset, version) is None:
                raise not_found(f"Version {version} of dataset '{dataset}'")
            job_id, _ = builds.enqueue_job(conn, ctx, dataset, version)
        self.wake()
        return job_id

    def get_job(self, ctx: TenantContext, job_id: str) -> dict[str, Any]:
        try:
            jid = UUID(job_id)
        except ValueError:
            raise not_found("The job") from None
        with self.pool.connection() as conn:
            j = builds.get_job(conn, ctx, jid)
        if j is None:
            raise not_found("The job")
        return job_body(j)

    # -- worker side ---------------------------------------------------------------------------
    def connect(self) -> psycopg.Connection:
        """A worker's own connection, kept for its life and separate from the API's pool: the job lock and
        the TEMP staging table belong to the session, and a busy API must not stop builds."""
        conn = psycopg.connect(self.dsn, autocommit=True)
        # The duplicate-ID window sorts the whole dataset, and the keys/indexes sort it again.
        conn.execute("SET work_mem = '128MB'")
        conn.execute("SET maintenance_work_mem = '256MB'")
        # If this machine vanishes, the server should notice in minutes (not hours) and free the job.
        conn.execute("SET tcp_keepalives_idle = 60")
        conn.execute("SET tcp_keepalives_interval = 10")
        return conn

    def recover(self, conn: psycopg.Connection) -> None:
        """Pick up what dead workers left: their jobs and their half-built tables. Safe at any time, with
        any number of processes, because a live worker holds its job's lock."""
        n, tables = builds.recover_interrupted(conn), builds.drop_orphaned_side_tables(conn)
        if n or tables:
            log.warning("recovered interrupted builds", extra={"fields": {"jobs": n, "side_tables": tables}})

    def run_job(
        self, conn: psycopg.Connection, job: dict[str, Any], stopping: Callable[[], bool] = lambda: False
    ) -> None:
        """Run one claimed job to completion; a failed build is recorded on the job, not raised.

        Raises only if the outcome could not be recorded. The caller must then close the connection,
        which frees the job's lock so `recover` can pick the job up.
        """
        started = time.perf_counter()
        job_id: UUID = job["id"]
        ctx = TenantContext(job["tenant_id"])
        log.info(
            "build started",
            extra={"fields": {"job_id": str(job_id), "dataset": job["dataset"], "version": job["version"]}},
        )
        state = _State()
        try:
            self._build(conn, ctx, job, state)
        except Exception as e:
            if conn.closed:
                raise
            if stopping() and isinstance(e, psycopg.errors.QueryCanceled):
                log.info(
                    "build stopped for shutdown, queued again", extra={"fields": {"job_id": str(job_id)}}
                )
                self._drop_side(conn, state)
                builds.requeue_job(conn, job_id, count_attempt=False)
            else:
                log.error("build failed", exc_info=e, extra={"fields": {"job_id": str(job_id)}})
                self._cleanup_failed(conn, job_id, state, e)
        else:
            log.info(
                "build finished",
                extra={"fields": {"job_id": str(job_id), "seconds": round(time.perf_counter() - started, 2)}},
            )
        builds.release_job(conn, job_id)

    def _drop_side(self, conn: psycopg.Connection, state: _State) -> None:
        if state.side:
            conn.execute(sql.SQL("DROP TABLE IF EXISTS clean.{t}").format(t=sql.Identifier(state.side)))

    def _cleanup_failed(self, conn: psycopg.Connection, job_id: UUID, state: _State, e: Exception) -> None:
        self._drop_side(conn, state)
        if state.clean_table_id is not None:
            builds.mark_clean_table_failed(conn, state.clean_table_id)
        message = str(e) if isinstance(e, BuildFailed) else f"Build failed: {type(e).__name__}: {e}"
        builds.fail_job(conn, job_id, message)

    def _build(
        self, conn: psycopg.Connection, ctx: TenantContext, job: dict[str, Any], state: _State
    ) -> None:
        dataset, version, job_id = job["dataset"], job["version"], job["id"]
        columns: list[Column] | None = versions.version_columns(conn, ctx, dataset, version)
        if columns is None:
            raise BuildFailed(f"Version {version} of dataset '{dataset}' no longer exists.")
        cmap = bsql.column_map(columns)
        params = bsql.build_params(ctx.tenant_id, dataset, columns)

        # Same-version builds take turns; a different version or dataset runs alongside.
        lock_name = builds.version_lock_name(ctx.tenant_id, dataset, version)
        conn.execute("SELECT pg_advisory_lock(hashtextextended(%s, 0))", (lock_name,))
        try:
            # Under the lock: pruning removes a version's catalog row only when nobody is building it.
            ct = builds.ensure_clean_table(conn, ctx, dataset, version, cmap)
            state.clean_table_id = ct
            side = f"ct_{ct}_b{job_id.hex}"
            state.side = side
            conn.execute("DROP TABLE IF EXISTS pg_temp.stg")
            step = _StepTimer(job_id)
            self._drop_side(conn, state)  # left by an earlier attempt at this same job
            conn.execute(bsql.create_side_table(side, columns))
            conn.execute(bsql.staging_query(columns), params)
            step("stage")
            counts = row(conn, bsql.counts_query())
            assert counts is not None
            received, loaded, rejected = counts["received"], counts["loaded"], counts["rejected"]
            # R11, checked before anything becomes visible.
            if received != loaded + rejected:
                raise BuildFailed(
                    f"Row accounting failed: received {received}, loaded {loaded}, rejected {rejected}."
                )
            conn.execute(bsql.insert_loaded(side, columns))
            step("insert")
            for stmt in bsql.add_keys(side, columns):
                conn.execute(stmt)
            step("keys")

            # The swap: one transaction, so readers see the old table or the new one, never neither. The
            # slow part (rejected values) comes first, while readers still use the old table and records;
            # the part that shuts readers out comes last and only renames things.
            with conn.transaction():
                conn.execute("DELETE FROM registry.rejected_values WHERE clean_table_id = %s", (ct,))
                if rejected:
                    conn.execute(bsql.insert_rejected(columns), {**params, "ct": ct, "version": version})
                conn.execute(
                    "UPDATE registry.clean_tables SET status = 'ready', column_map = %s, rows_received = %s, "
                    "rows_loaded = %s, rows_rejected = %s, built_at = now() WHERE id = %s",
                    (Jsonb(cmap), received, loaded, rejected, ct),
                )
                conn.execute(
                    "UPDATE registry.build_jobs SET status = 'succeeded', rows_received = %s, "
                    "rows_loaded = %s, rows_rejected = %s, finished_at = now() WHERE id = %s",
                    (received, loaded, rejected, job_id),
                )
                step("rejected")
                try:
                    with_short_locks(
                        conn,
                        lambda: self._swap_table(conn, ctx, dataset, version, ct, side, cmap),
                        SWAP_TRIES,
                    )
                except psycopg.errors.LockNotAvailable:
                    raise BuildFailed(
                        "The build was ready, but the table it replaces stayed in use. The previous build is "
                        "still readable; start the build again when fewer long reads are running."
                    ) from None
            step("swap")
            state.side = None  # renamed to ct_<id>: it is the live table now, not something to drop
        finally:
            conn.execute("DROP TABLE IF EXISTS pg_temp.stg")
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (lock_name,))

    def _swap_table(
        self,
        conn: psycopg.Connection,
        ctx: TenantContext,
        dataset: str,
        version: int,
        ct: int,
        side: str,
        cmap: list[dict[str, Any]],
    ) -> None:
        # If this version is the active one, a view depends on its table: it has to be dropped and
        # re-created around the swap, in this same transaction. The dataset row is locked so an
        # activation cannot interleave.
        ds = row(
            conn,
            "SELECT id, active_version FROM registry.datasets WHERE tenant_id = %s AND dataset = %s "
            "FOR UPDATE",
            (ctx.tenant_id, dataset),
        )
        is_active = ds is not None and ds["active_version"] == version
        table = sql.Identifier(f"ct_{ct}")
        if is_active:
            conn.execute(view_sql.drop_view(ds["id"]))
        conn.execute(sql.SQL("DROP TABLE IF EXISTS clean.{t}").format(t=table))
        conn.execute(sql.SQL("ALTER TABLE clean.{s} RENAME TO {t}").format(s=sql.Identifier(side), t=table))
        if is_active:
            conn.execute(view_sql.create_view(ds["id"], ct, cmap))
