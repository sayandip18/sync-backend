"""Ordered SQL migrations: migrations/NNN_name.sql, applied in filename order.

Each file runs in one transaction and is recorded in registry.schema_migrations, so a failure leaves
nothing half-applied and re-running is a no-op. A session advisory lock stops two concurrent
`make migrate` runs from colliding. An applied file is never edited; a change is a new file.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import psycopg

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"
_LOCK_KEY = 7_265_001  # arbitrary constant shared by every migrate run


def migration_files(directory: Path = MIGRATIONS_DIR) -> list[Path]:
    return sorted(directory.glob("[0-9][0-9][0-9]_*.sql"))


def migrate(dsn: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations; return the filenames applied by this call."""
    applied: list[str] = []
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))
        try:
            conn.execute("CREATE SCHEMA IF NOT EXISTS registry")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS registry.schema_migrations ("
                " filename TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            done = {r[0] for r in conn.execute("SELECT filename FROM registry.schema_migrations")}
            for path in migration_files(directory):
                if path.name in done:
                    continue
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))  # type: ignore[arg-type]
                    conn.execute(
                        "INSERT INTO registry.schema_migrations (filename) VALUES (%s)",
                        (path.name,),
                    )
                applied.append(path.name)
                log.info("applied migration %s", path.name)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))
    return applied


def main() -> int:
    from app.config import get_settings
    from app.logging import configure_logging

    settings = get_settings()
    configure_logging(settings.log_level)
    applied = migrate(settings.database_url)
    print("applied: " + (", ".join(applied) if applied else "nothing (up to date)"))  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
