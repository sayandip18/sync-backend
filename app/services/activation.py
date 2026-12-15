"""Zero-downtime version switching (DESIGN 13): activate a version, or roll back to the previous one.

Readers (the default GET rows, join defaults, and anything reading clean.cv_<dataset id>) move in ONE
transaction: lock the dataset row, drop and re-create the view, update the pointers. Before that, the
new version is built if needed, and two guards must pass against the version readers see now:
  1. no row that version loaded is rejected by the new one (matched on raw_record_id), and
  2. over the rows both loaded, the sum of every integer/decimal column present in both (same meaning)
     is equal.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any, TypeVar
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool

from app.api.errors import Busy, ProblemError, not_found
from app.db.locks import with_short_locks
from app.db.pool import prepare_aggregate
from app.db.repositories import builds, raw, versions
from app.db.sql import view_sql
from app.db.util import row, rows
from app.services.builds import BuildService
from app.services.limits import Limits
from app.tenancy import TenantContext

POLL_SECONDS = 0.25
T = TypeVar("T")
NUMERIC = ("integer", "decimal")
SWITCH_TRIES = 5  # about 12 s of waiting for readers, then the caller is told to retry


def _refused(detail: str) -> ProblemError:
    return ProblemError(409, "activation_refused", detail)


def _body(dataset: str, version: int) -> dict[str, Any]:
    return {"dataset": dataset, "active_version": version}


class ActivationService:
    def __init__(
        self,
        pool: ConnectionPool,
        build_service: BuildService,
        limits: Limits,
        wait_seconds: float,
        guard_timeout_seconds: int,
    ) -> None:
        self.pool, self.builds, self.limits = pool, build_service, limits
        self.wait_seconds, self.guard_timeout_seconds = wait_seconds, guard_timeout_seconds

    # -- activate -----------------------------------------------------------------------------------
    def activate(self, ctx: TenantContext, dataset: str, version: int) -> dict[str, Any]:
        with self.pool.connection() as conn:
            self._require_version(conn, ctx, dataset, version)
            state = self._dataset_state(conn, ctx, dataset)
            if state["active_version"] == version:
                return _body(dataset, version)  # already active: a no-op, built or not

        self._ensure_built(ctx, dataset, version)  # readers keep the old version meanwhile

        with self.pool.connection() as conn:
            current = self._baseline(conn, ctx, dataset, version)
        if current is not None:
            with self.limits.aggregates.slot(ctx.tenant_id), self.pool.connection() as conn:
                prepare_aggregate(conn, self.guard_timeout_seconds)
                self._check_guards(conn, ctx, dataset, current, version)
        return self._switch(ctx, dataset, version, expect_guarded_against=current)

    # -- rollback -----------------------------------------------------------------------------------
    def rollback(self, ctx: TenantContext, dataset: str, version: int) -> dict[str, Any]:
        with self.pool.connection() as conn:
            self._require_version(conn, ctx, dataset, version)

            def switch_back() -> int:
                ds = self._lock_dataset(conn, ctx, dataset)
                if ds["active_version"] != version:
                    raise _refused(
                        f"Version {version} is not the active version"
                        + (
                            f" (version {ds['active_version']} is)."
                            if ds["active_version"]
                            else " (none is)."
                        )
                    )
                prev = ds["previous_active_version"]
                if prev is None:
                    raise _refused(
                        f"There is no earlier active version to roll back to from version {version}."
                    )
                ct = builds.clean_table(conn, ctx, dataset, prev)
                if ct is None or ct["status"] != "ready":
                    raise _refused(f"The previous active version {prev} no longer has a completed build.")
                self._point_view(conn, ds["id"], ct)
                conn.execute(
                    "UPDATE registry.datasets SET active_version = %s, previous_active_version = NULL "
                    "WHERE tenant_id = %s AND dataset = %s",
                    (prev, ctx.tenant_id, dataset),
                )
                return prev

            return _body(dataset, self._locked(conn, switch_back))

    @staticmethod
    def _locked(conn: psycopg.Connection, change: Callable[[], T]) -> T:
        try:
            return with_short_locks(conn, change, SWITCH_TRIES)
        except psycopg.errors.LockNotAvailable:
            raise Busy(
                "The data readers see is in use by long-running reads, so it was not switched. Nothing "
                "changed; try again shortly."
            ) from None

    # -- pieces -------------------------------------------------------------------------------------
    def _require_version(
        self, conn: psycopg.Connection, ctx: TenantContext, dataset: str, version: int
    ) -> None:
        if not raw.dataset_exists(conn, ctx, dataset):
            raise not_found(f"Dataset '{dataset}'")
        if versions.get_version(conn, ctx, dataset, version) is None:
            raise not_found(f"Version {version} of dataset '{dataset}'")

    def _dataset_state(self, conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> dict[str, Any]:
        r = row(
            conn,
            "SELECT id, active_version, previous_active_version FROM registry.datasets "
            "WHERE tenant_id = %s AND dataset = %s",
            (ctx.tenant_id, dataset),
        )
        assert r is not None  # a saved version implies the dataset row
        return r

    def _lock_dataset(self, conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> dict[str, Any]:
        r = row(
            conn,
            "SELECT id, active_version, previous_active_version FROM registry.datasets "
            "WHERE tenant_id = %s AND dataset = %s FOR UPDATE",
            (ctx.tenant_id, dataset),
        )
        assert r is not None
        return r

    def _baseline(self, conn: psycopg.Connection, ctx: TenantContext, dataset: str, new: int) -> int | None:
        """The version the new one is compared with: what readers saw before it.

        That is the active version if there is one; otherwise the highest completed build other than
        `new` itself (before any activation, readers see the highest build, and building `new` must not
        become its own baseline).
        """
        ds = row(
            conn,
            "SELECT active_version FROM registry.datasets WHERE tenant_id = %s AND dataset = %s",
            (ctx.tenant_id, dataset),
        )
        if ds is not None and ds["active_version"] is not None:
            return ds["active_version"]
        r = row(
            conn,
            "SELECT max(version) AS v FROM registry.clean_tables "
            "WHERE tenant_id = %s AND dataset = %s AND status = 'ready' AND version <> %s",
            (ctx.tenant_id, dataset, new),
        )
        return None if r is None else r["v"]

    def _ensure_built(self, ctx: TenantContext, dataset: str, version: int) -> None:
        """Build the version if it has no completed build, and wait (synchronously, DESIGN 13)."""
        with self.pool.connection() as conn:
            ct = builds.clean_table(conn, ctx, dataset, version)
            if ct is not None and ct["status"] == "ready":
                return
            inflight = row(
                conn,
                "SELECT id FROM registry.build_jobs WHERE tenant_id = %s AND dataset = %s AND version = %s "
                "AND status IN ('queued', 'running') ORDER BY created_at DESC LIMIT 1",
                (ctx.tenant_id, dataset, version),
            )
            job_id = inflight["id"] if inflight else builds.enqueue_job(conn, ctx, dataset, version)[0]
        self.builds.wake()
        with self.limits.activations.slot(ctx.tenant_id):
            self._wait_for(ctx, version, job_id)

    def _wait_for(self, ctx: TenantContext, version: int, job_id: UUID) -> None:
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            with self.pool.connection() as conn:
                job = builds.get_job(conn, ctx, job_id)
            assert job is not None
            if job["status"] == "succeeded":
                return
            if job["status"] == "failed":
                raise _refused(
                    f"Version {version} could not be built, so it was not activated: {job['error']}"
                )
            time.sleep(POLL_SECONDS)
        raise ProblemError(
            409,
            "build_in_progress",
            f"Version {version} is still building, and the build continues. Nothing changed; try "
            "activating it again shortly.",
        )

    def _check_guards(
        self, conn: psycopg.Connection, ctx: TenantContext, dataset: str, current: int, new: int
    ) -> None:
        cur = builds.clean_table(conn, ctx, dataset, current)
        nxt = builds.clean_table(conn, ctx, dataset, new)
        assert cur is not None and nxt is not None
        ct, nt = sql.Identifier(f"ct_{cur['id']}"), sql.Identifier(f"ct_{nxt['id']}")
        new_by_meaning = {m["meaning"]: m for m in nxt["column_map"]}
        shared = [
            (m, new_by_meaning[m["meaning"]])
            for m in cur["column_map"]
            if m["type"] in NUMERIC
            and m["meaning"] in new_by_meaning
            and new_by_meaning[m["meaning"]]["type"] in NUMERIC
        ]
        sums = [
            sql.SQL(
                "COALESCE(sum(c.{cc}) FILTER (WHERE n.raw_record_id IS NOT NULL), 0) AS {a}, "
                "COALESCE(sum(n.{nc}), 0) AS {b}"
            ).format(
                cc=sql.Identifier(c["physical"]),
                nc=sql.Identifier(n["physical"]),
                a=sql.Identifier(f"cur{i}"),
                b=sql.Identifier(f"new{i}"),
            )
            for i, (c, n) in enumerate(shared)
        ]
        q = sql.SQL(
            "SELECT count(*) FILTER (WHERE n.raw_record_id IS NULL) AS lost{sep}{sums} "
            "FROM clean.{ct} c LEFT JOIN clean.{nt} n ON n.raw_record_id = c.raw_record_id"
        ).format(sep=sql.SQL(", " if sums else ""), sums=sql.SQL(", ").join(sums), ct=ct, nt=nt)
        r = row(conn, q)
        assert r is not None

        problems: list[str] = []
        if r["lost"]:
            sample = rows(
                conn,
                sql.SQL(
                    "SELECT c.source_file, c.source_row FROM clean.{ct} c WHERE NOT EXISTS "
                    "(SELECT 1 FROM clean.{nt} n WHERE n.raw_record_id = c.raw_record_id) "
                    'ORDER BY c.source_file COLLATE "C", c.source_row LIMIT 3'
                ).format(ct=ct, nt=nt),
            )
            where = ", ".join(f"{s['source_file']} row {s['source_row']}" for s in sample)
            problems.append(
                f"version {new} rejects {r['lost']} row(s) that version {current} loaded (first: {where})"
            )
        for i, (c, _n) in enumerate(shared):
            a, b = Decimal(r[f"cur{i}"]), Decimal(r[f"new{i}"])
            if a != b:
                problems.append(
                    f"the total of '{c['meaning']}' over rows both versions loaded is {a} in version "
                    f"{current} but {b} in version {new}"
                )
        if problems:
            raise _refused(
                f"Version {new} was not activated; readers still see version {current}: "
                + "; ".join(problems)
                + "."
            )

    def _point_view(self, conn: psycopg.Connection, dataset_id: int, ct: dict[str, Any]) -> None:
        conn.execute(view_sql.drop_view(dataset_id))
        conn.execute(view_sql.create_view(dataset_id, ct["id"], ct["column_map"]))

    def _switch(
        self, ctx: TenantContext, dataset: str, version: int, expect_guarded_against: int | None
    ) -> dict[str, Any]:
        def switch() -> None:
            ds = self._lock_dataset(conn, ctx, dataset)
            if ds["active_version"] == version:
                return  # a concurrent request got there first
            ct = builds.clean_table(conn, ctx, dataset, version)
            if ct is None or ct["status"] != "ready":
                raise _refused(f"Version {version} has no completed build, so it was not activated.")
            if self._baseline(conn, ctx, dataset, version) != expect_guarded_against:
                # What readers see changed (another activation or a new build) after the guards ran.
                raise _refused(
                    "Another change to this dataset's active version happened while this one was being "
                    "checked. Nothing changed; try again."
                )
            self._point_view(conn, ds["id"], ct)
            conn.execute(
                "UPDATE registry.datasets SET previous_active_version = %s, active_version = %s "
                "WHERE tenant_id = %s AND dataset = %s",
                (ds["active_version"], version, ctx.tenant_id, dataset),
            )

        with self.pool.connection() as conn:
            self._locked(conn, switch)
        return _body(dataset, version)
