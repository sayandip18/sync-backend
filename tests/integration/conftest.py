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


# Service fixtures

import uuid  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.support import GV, RAW_DDL, ROOT, SR, Api  # noqa: E402


@pytest.fixture(scope="session")
def raw_dsn(migrated_dsn: str) -> str:
    with psycopg.connect(migrated_dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS raw_records")
        conn.execute(RAW_DDL)
    return migrated_dsn


@pytest.fixture(scope="session")
def client(raw_dsn: str):
    # redis_url=None: these tests must not pick up a REDIS_URL from the developer's environment.
    settings = Settings(database_url=raw_dsn, tenants_file=ROOT / "seed" / "tenants.json", redis_url=None)
    with TestClient(create_app(settings), raise_server_exceptions=False) as c:
        yield c


@pytest.fixture(scope="session")
def gv(client: TestClient) -> Api:
    return Api(client, GV)


@pytest.fixture(scope="session")
def sr(client: TestClient) -> Api:
    return Api(client, SR)


@pytest.fixture(scope="session")
def make_dataset(raw_dsn: str):
    """Insert raw rows under a fresh dataset name so tests never share data."""

    def make(tenant: str, rows: list, prefix: str = "t") -> str:
        name = f"zz_{prefix}_{uuid.uuid4().hex[:10]}"
        data = []
        for i, r in enumerate(rows, 1):
            f, n, d = r if isinstance(r, tuple) else ("test.csv", i, r)
            data.append((tenant, name, f, n, Jsonb(d)))
        with psycopg.connect(raw_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                "VALUES (%s, %s, %s, %s, %s)",
                data,
            )
        return name

    return make
