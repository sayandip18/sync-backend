from __future__ import annotations

import psycopg
import pytest

from app.db.migrate import migrate, migration_files


def _conn(dsn: str) -> psycopg.Connection:
    return psycopg.connect(dsn, autocommit=True)


def test_every_migration_recorded(migrated_dsn: str) -> None:
    with _conn(migrated_dsn) as c:
        rows = {r[0] for r in c.execute("SELECT filename FROM registry.schema_migrations")}
    assert rows == {p.name for p in migration_files()}


def test_rerun_is_a_noop(migrated_dsn: str) -> None:
    assert migrate(migrated_dsn) == []


def test_service_tables_exist_and_raw_records_untouched(migrated_dsn: str) -> None:
    with _conn(migrated_dsn) as c:
        tables = {
            r[0]
            for r in c.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = 'registry'"
            )
        }
        # Only foreign keys matter: raw_records' own primary key may exist (the fixture creates it).
        fks = c.execute(
            "SELECT count(*) FROM pg_constraint WHERE contype = 'f' "
            "AND confrelid = to_regclass('raw_records')"
        ).fetchone()
    assert {
        "datasets",
        "dataset_versions",
        "suggestions",
        "clean_tables",
        "build_jobs",
        "rejected_values",
        "schema_migrations",
    } <= tables
    assert fks is not None and fks[0] == 0  # nothing references raw_records


def _add_version(c: psycopg.Connection, tenant: str) -> None:
    c.execute(
        "INSERT INTO registry.datasets (tenant_id, dataset, latest_version) VALUES (%s, 'd', 1)",
        (tenant,),
    )
    c.execute(
        "INSERT INTO registry.dataset_versions"
        " (tenant_id, dataset, version, design, design_hash, change_type)"
        " VALUES (%s, 'd', 1, '{}', 'h', 'first_version')",
        (tenant,),
    )


@pytest.mark.parametrize(
    "stmt",
    [
        "UPDATE registry.dataset_versions SET design_hash = 'x' WHERE tenant_id = %s",
        "DELETE FROM registry.dataset_versions WHERE tenant_id = %s",
    ],
)
def test_versions_are_immutable(migrated_dsn: str, stmt: str) -> None:
    tenant = f"immut_{abs(hash(stmt))}"
    with _conn(migrated_dsn) as c:
        _add_version(c, tenant)
        with pytest.raises(psycopg.errors.IntegrityConstraintViolation):
            c.execute(stmt, (tenant,))


def test_truncate_is_blocked_too(migrated_dsn: str) -> None:
    with _conn(migrated_dsn) as c, pytest.raises(psycopg.errors.IntegrityConstraintViolation):
        c.execute("TRUNCATE registry.dataset_versions CASCADE")


def test_failed_migration_leaves_nothing_half_applied(migrated_dsn: str, tmp_path) -> None:
    (tmp_path / "001_bad.sql").write_text("CREATE TABLE registry.half (id int); SELECT 1/0;")
    with pytest.raises(psycopg.errors.DivisionByZero):
        migrate(migrated_dsn, tmp_path)
    with _conn(migrated_dsn) as c:
        assert c.execute("SELECT to_regclass('registry.half')").fetchone() == (None,)
        assert c.execute(
            "SELECT count(*) FROM registry.schema_migrations WHERE filename = '001_bad.sql'"
        ).fetchone() == (0,)
