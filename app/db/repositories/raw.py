"""Reads of raw_records, which the seed script owns. Tolerates it not existing yet."""

from __future__ import annotations

import psycopg

from app.db.util import scalar
from app.tenancy import TenantContext


def dataset_exists(conn: psycopg.Connection, ctx: TenantContext, dataset: str) -> bool:
    """A dataset exists for a tenant when it has at least one raw row.

    Before `make seed` the table is missing; that is a plain "no" (404), never a 500.
    """
    if scalar(conn, "SELECT to_regclass('raw_records')") is None:
        return False
    return bool(
        scalar(
            conn,
            "SELECT EXISTS (SELECT 1 FROM raw_records WHERE tenant_id = %s AND dataset = %s)",
            (ctx.tenant_id, dataset),
        )
    )
