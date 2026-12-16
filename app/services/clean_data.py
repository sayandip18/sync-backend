"""Read clean rows and rejected values (DESIGN 8.6)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from psycopg_pool import ConnectionPool

from app.api.errors import ProblemError, not_found
from app.db.repositories import builds, raw, versions
from app.tenancy import TenantContext

MAX_LIMIT = 1000


def _json_value(v: Any) -> Any:
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, date):
        return v.isoformat()
    return v


def _not_built(dataset: str, version: int | None) -> ProblemError:
    which = f"version {version} of dataset '{dataset}'" if version else f"dataset '{dataset}'"
    return ProblemError(
        409,
        "not_built",
        f"No completed build exists for {which}. Start one with POST /datasets/{dataset}/builds.",
    )


def _check_limit(limit: int) -> None:
    if not 1 <= limit <= MAX_LIMIT:
        raise ProblemError(422, "invalid_request", f"limit must be between 1 and {MAX_LIMIT}.")


class CleanDataService:
    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool

    def _resolve(self, conn: Any, ctx: TenantContext, dataset: str, version: int | None) -> dict[str, Any]:
        """The ready clean table to read: the given version, else active, else highest built."""
        if not raw.dataset_exists(conn, ctx, dataset):
            raise not_found(f"Dataset '{dataset}'")
        if version is None:
            ct = builds.default_clean_table(conn, ctx, dataset)
            if ct is None:
                raise _not_built(dataset, None)
            return ct
        if versions.get_version(conn, ctx, dataset, version) is None:
            raise not_found(f"Version {version} of dataset '{dataset}'")
        ct = builds.clean_table(conn, ctx, dataset, version)
        if ct is None or ct["status"] != "ready":
            raise _not_built(dataset, version)
        return ct

    def rows(
        self, ctx: TenantContext, dataset: str, version: int | None, limit: int, cursor: str | None
    ) -> dict[str, Any]:
        _check_limit(limit)
        try:
            after = builds.decode_cursor(cursor, (str, int)) if cursor else None
        except builds.BadCursor as e:
            raise ProblemError(422, "invalid_cursor", str(e)) from None
        with self.pool.connection() as conn:
            ct = self._resolve(conn, ctx, dataset, version)
            cmap = ct["column_map"]
            page = builds.rows_page(conn, ct["id"], cmap, limit, after)
        more = len(page) > limit
        page = page[:limit]
        out = []
        for r in page:
            item: dict[str, Any] = {"source_file": r["source_file"], "source_row": r["source_row"]}
            for m in cmap:
                item[m["meaning"]] = _json_value(r[m["physical"]])
            out.append(item)
        nxt = builds.encode_cursor([page[-1]["source_file"], page[-1]["source_row"]]) if more else None
        return {"dataset": dataset, "version": ct["version"], "rows": out, "next_cursor": nxt}

    def rejected(
        self, ctx: TenantContext, dataset: str, version: int, limit: int, cursor: str | None
    ) -> dict[str, Any]:
        _check_limit(limit)
        try:
            after = builds.decode_cursor(cursor, (str, int, bool, str)) if cursor else None
        except builds.BadCursor as e:
            raise ProblemError(422, "invalid_cursor", str(e)) from None
        with self.pool.connection() as conn:
            ct = self._resolve(conn, ctx, dataset, version)
            page = builds.rejected_page(conn, ct["id"], limit, after)
        more = len(page) > limit
        page = page[:limit]
        items = [
            {
                "source_file": r["source_file"],
                "source_row": r["source_row"],
                "column": r["column_name"],
                "value": r["value"],
                "reason": r["reason"],
            }
            for r in page
        ]
        nxt = None
        if more:
            last = page[-1]
            nxt = builds.encode_cursor(
                [
                    last["source_file"],
                    last["source_row"],
                    last["column_name"] is None,
                    last["column_name"] or "",
                ]
            )
        return {"dataset": dataset, "version": version, "items": items, "next_cursor": nxt}
