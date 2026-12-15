"""Connection pool. Services borrow a connection per use-case and own the transaction."""

from __future__ import annotations

from psycopg_pool import ConnectionPool


def create_pool(dsn: str, min_size: int = 2, max_size: int = 10) -> ConnectionPool:
    # open=False: the app opens it in its lifespan so import has no side effects.
    return ConnectionPool(dsn, min_size=min_size, max_size=max_size, open=False)
