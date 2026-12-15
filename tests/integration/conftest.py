from __future__ import annotations

import os

import psycopg
import pytest

from app.db.migrate import migrate


@pytest.fixture(scope="session")
def test_dsn() -> str:
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("TEST_DATABASE_URL not set")
    # Tests must never touch the real database.
    assert dsn != os.environ.get("DATABASE_URL"), "TEST_DATABASE_URL must differ from DATABASE_URL"
    return dsn


@pytest.fixture(scope="session")
def migrated_dsn(test_dsn: str) -> str:
    """The test database with every migration applied (fresh schemas each session)."""
    with psycopg.connect(test_dsn, autocommit=True) as conn:
        conn.execute("DROP SCHEMA IF EXISTS registry CASCADE")
        conn.execute("DROP SCHEMA IF EXISTS clean CASCADE")
    migrate(test_dsn)
    return test_dsn
