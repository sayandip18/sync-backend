"""Join safety (DESIGN 8.7). Decided from the data in the clean tables, never from column names (R15).

SQL produces the aggregates; app.domain.joins interprets them. Values are compared as the clean
tables store them (typed), so text IDs compare as text: `000123` is not `123`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import psycopg
from psycopg import sql
from psycopg_pool import ConnectionPool

from app.api.api_types import SideSpec
from app.api.errors import ProblemError, not_found
from app.db.pool import prepare_aggregate
from app.db.repositories import builds, raw, versions
from app.db.util import row
from app.domain import joins as dj
from app.infra.cache import ResultCache, digest
from app.services.limits import Limits
from app.tenancy import TenantContext


@dataclass(frozen=True)
class _Side:
    dataset: str
    column: str  # the meaning
    type: str
    version: int
    clean_table_id: int | None  # None until we know it is built
    physical: str | None
    built_at: str | None = None  # when the table was last built: part of the cache key


def _not_built(dataset: str, version: int | None) -> ProblemError:
    which = f"version {version} of dataset '{dataset}'" if version else f"dataset '{dataset}'"
    return ProblemError(
        409,
        "not_built",
        f"No completed build exists for {which}. Start one with POST /datasets/{dataset}/builds.",
    )


def _stamp(ct: dict[str, Any]) -> str:
    """The build time to the microsecond. A rebuild replaces a version's table, so this is what tells a
    cached answer that the table it was computed from is gone."""
    return str(int(ct["built_at"].timestamp() * 1_000_000))


class JoinService:
    def __init__(
        self, pool: ConnectionPool, limits: Limits, timeout_seconds: int, cache: ResultCache | None = None
    ) -> None:
        self.pool, self.limits, self.timeout_seconds, self.cache = pool, limits, timeout_seconds, cache

    def _cache_key(self, ctx: TenantContext, lt: _Side, rt: _Side) -> str:
        sides = [[s.clean_table_id, s.built_at, s.physical] for s in (lt, rt)]
        return self.cache.key("join", ctx.tenant_id, digest(ctx.tenant_id, sides))  # type: ignore[union-attr]

    def _resolve(self, conn: psycopg.Connection, ctx: TenantContext, s: SideSpec) -> _Side:
        if not raw.dataset_exists(conn, ctx, s.dataset):
            raise not_found(f"Dataset '{s.dataset}'")
        if s.version is None:
            # Same default as GET rows: the active version, else the highest completed build.
            ct = builds.default_clean_table(conn, ctx, s.dataset)
            if ct is None:
                raise _not_built(s.dataset, None)
            version, cmap, ct_id = ct["version"], ct["column_map"], ct["id"]
            hit = next((m for m in cmap if m["meaning"] == s.column), None)
            if hit is None:
                raise _missing_column(s, version)
            return _Side(s.dataset, s.column, hit["type"], version, ct_id, hit["physical"], _stamp(ct))
        columns = versions.version_columns(conn, ctx, s.dataset, s.version)
        if columns is None:
            raise not_found(f"Version {s.version} of dataset '{s.dataset}'")
        col = next((c for c in columns if c.meaning == s.column), None)
        if col is None:
            raise _missing_column(s, s.version)
        return _Side(s.dataset, s.column, col.type, s.version, None, None)

    def _ready(self, conn: psycopg.Connection, ctx: TenantContext, side: _Side) -> _Side:
        if side.clean_table_id is not None:
            return side
        ct = builds.clean_table(conn, ctx, side.dataset, side.version)
        if ct is None or ct["status"] != "ready":
            raise _not_built(side.dataset, side.version)
        phys = next(m["physical"] for m in ct["column_map"] if m["meaning"] == side.column)
        return _Side(side.dataset, side.column, side.type, side.version, ct["id"], phys, _stamp(ct))

    def check(self, ctx: TenantContext, left: SideSpec, right: SideSpec) -> dict[str, Any]:
        with self.pool.connection() as conn:
            lt, rt = self._resolve(conn, ctx, left), self._resolve(conn, ctx, right)
            if lt.type != rt.type:
                raise ProblemError(
                    422,
                    "type_mismatch",
                    f"'{lt.dataset}.{lt.column}' is {lt.type} but '{rt.dataset}.{rt.column}' is "
                    f"{rt.type}; only columns of the same type can be joined.",
                )
            lt, rt = self._ready(conn, ctx, lt), self._ready(conn, ctx, rt)
        # A table never changes until it is rebuilt, and a rebuild changes `built_at`: same tables, same
        # answer. A hit skips the scan, the slot and the connection.
        key = self._cache_key(ctx, lt, rt) if self.cache else None
        stats = self._cached_stats(key) if key else None
        if stats is None:
            # Both tables are read in full, so this part takes its turn; the answers above never wait.
            with self.limits.aggregates.slot(ctx.tenant_id), self.pool.connection() as conn:
                prepare_aggregate(conn, self.timeout_seconds)
                stats = _stats(conn, lt, rt)
            if key:
                self.cache.set(key, asdict(stats))  # type: ignore[union-attr]
        v = dj.classify(stats)
        return {
            "left_rows": v.left_rows,
            "right_rows": v.right_rows,
            "left_unique": v.left_unique,
            "right_unique": v.right_unique,
            "match_rate": v.match_rate,
            "kind": v.kind,
            "double_counts": v.double_counts,
            "decision": v.decision,
        }

    def _cached_stats(self, key: str) -> dj.JoinStats | None:
        found = self.cache.get(key)  # type: ignore[union-attr]
        if found is None:
            return None
        try:
            return dj.JoinStats(**found)
        except TypeError:
            return None  # an entry of another shape: a miss


def _missing_column(s: SideSpec, version: int) -> ProblemError:
    return ProblemError(
        422,
        "unknown_column",
        f"Version {version} of dataset '{s.dataset}' has no column with meaning '{s.column}'.",
    )


def _stats(conn: psycopg.Connection, left: _Side, right: _Side) -> dj.JoinStats:
    assert left.physical and right.physical and left.clean_table_id and right.clean_table_id
    # One join of the two grouped sides answers both "how many left rows match" and "does any match more
    # than once". Asking the second with its own EXISTS let the planner pick a nested loop, which is
    # quadratic when the right side repeats and nothing matches (24 s at 10,000 values a side).
    q = sql.SQL(
        "WITH lc AS (SELECT {lc} AS v, count(*) AS n FROM clean.{lt} WHERE {lc} IS NOT NULL GROUP BY 1), "
        "rc AS (SELECT {rc} AS v, count(*) AS n FROM clean.{rt} WHERE {rc} IS NOT NULL GROUP BY 1), "
        "m AS (SELECT sum(lc.n) AS matched, bool_or(rc.n > 1) AS doubled FROM lc JOIN rc USING (v)) "
        "SELECT (SELECT count(*) FROM clean.{lt}) AS left_rows, "
        "(SELECT count(*) FROM clean.{rt}) AS right_rows, "
        "NOT EXISTS (SELECT 1 FROM lc WHERE n > 1) AS left_unique, "
        "NOT EXISTS (SELECT 1 FROM rc WHERE n > 1) AS right_unique, "
        "COALESCE((SELECT sum(n) FROM lc), 0)::bigint AS left_non_empty, "
        "COALESCE((SELECT matched FROM m), 0)::bigint AS left_matched, "
        "COALESCE((SELECT doubled FROM m), false) AS double_counts"
    ).format(
        lc=sql.Identifier(left.physical),
        rc=sql.Identifier(right.physical),
        lt=sql.Identifier(f"ct_{left.clean_table_id}"),
        rt=sql.Identifier(f"ct_{right.clean_table_id}"),
    )
    r = row(conn, q)
    assert r is not None
    return dj.JoinStats(**r)
