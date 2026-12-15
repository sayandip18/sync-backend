"""Connection pool. Services borrow a connection per use-case and own the transaction."""

from __future__ import annotations

import psycopg
from psycopg_pool import ConnectionPool


def create_pool(
    dsn: str,
    min_size: int = 2,
    max_size: int = 10,
    timeout: float = 5,
    statement_timeout_seconds: int | None = None,
) -> ConnectionPool:
    """timeout: how long a request waits for a connection before it is told to retry (503)."""

    def configure(conn: psycopg.Connection) -> None:
        if statement_timeout_seconds is not None:
            limit_statements(conn, statement_timeout_seconds, for_transaction=False)
            conn.commit()

    # open=False: the app opens it in its lifespan so import has no side effects.
    return ConnectionPool(
        dsn, min_size=min_size, max_size=max_size, timeout=timeout, configure=configure, open=False
    )


def limit_statements(conn: psycopg.Connection, seconds: int, for_transaction: bool = True) -> None:
    """Stop any statement that runs longer. The caller gets a 503, not a connection held for hours."""
    conn.execute("SELECT set_config('statement_timeout', %s, %s)", (f"{seconds}s", for_transaction))


def prepare_aggregate(conn: psycopg.Connection, seconds: int) -> None:
    """For this transaction: a query that reads whole clean tables. The default 4 MB work_mem would spill
    its hash tables to disk at millions of rows."""
    limit_statements(conn, seconds)
    conn.execute("SELECT set_config('work_mem', '64MB', true)")
