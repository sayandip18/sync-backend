"""Reads of raw_records, which the seed script owns. Tolerates it not existing yet."""

from __future__ import annotations

import psycopg

from app.db.util import scalar
from app.tenancy import TenantContext


def dataset_exists(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> bool:
    """A dataset exists for a tenant when it has at least one raw row.

    Before `make seed` the table is missing; that is a plain "no" (404), never a 500.

    The ORDER BY matches the index, so the first index entry answers. With a bare EXISTS the planner may
    prefer a sequential scan for a group that owns much of the table, and read other groups' rows first.
    """
    if scalar(conn, "SELECT to_regclass('raw_records')") is None:
        return False
    found = scalar(
        conn,
        "SELECT 1 FROM raw_records WHERE tenant_id = %s AND dataset = %s "
        "ORDER BY source_file, source_row LIMIT 1",
        (ctx.tenant_id, dataset),
    )
    return found is not None


def profile_fingerprint(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> str:
    """A short string that changes whenever a profile of this dataset could change.

    Rows are loaded by deleting and re-inserting, and ids come from a sequence, so a reload or a new file
    moves `max(id)` (and usually the count and `max(received_at)`). The newest migration is included
    because the conversion rules are SQL functions that a migration may replace. Rows edited in place
    would not be noticed; nothing in the service or the seed loader does that.

    One pass over the dataset's rows: milliseconds at 250k, against minutes for the profile it can skip.
    """
    r = conn.execute(
        "SELECT count(*), max(id), max(received_at) FROM raw_records WHERE tenant_id = %s AND dataset = %s",
        (ctx.tenant_id, dataset),
    ).fetchone()
    assert r is not None
    count, max_id, max_at = r
    stamp = int(max_at.timestamp() * 1_000_000) if max_at is not None else 0
    migration = scalar(conn, "SELECT max(filename) FROM registry.schema_migrations") or ""
    return f"{migration}.{count}.{max_id}.{stamp}"
