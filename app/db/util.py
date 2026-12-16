"""Tiny query helpers. Repositories never commit: the service that owns the transaction does."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

Query = str | sql.Composable
Params = Sequence[Any] | Mapping[str, Any] | None


def rows(conn: psycopg.Connection, query: Query, params: Params = None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, params)  # type: ignore[arg-type]
        return cur.fetchall()


def row(conn: psycopg.Connection, query: Query, params: Params = None) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(query, params)  # type: ignore[arg-type]
        return cur.fetchone()


def scalar(conn: psycopg.Connection, query: Query, params: Params = None) -> Any:
    cur = conn.execute(query, params)  # type: ignore[arg-type]
    r = cur.fetchone()
    return None if r is None else r[0]
