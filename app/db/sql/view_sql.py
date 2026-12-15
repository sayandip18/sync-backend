"""The stable read place for a dataset (DESIGN 13): clean.cv_<dataset id>, always the active version.

A view cannot change a column's type with CREATE OR REPLACE VIEW (integer -> decimal), so switching
drops and re-creates it inside the switching transaction. PostgreSQL DDL is transactional, so readers
see the old view or the new one, never neither and never a mix.
"""

from __future__ import annotations

from typing import Any

from psycopg import sql


def drop_view(dataset_id: int) -> sql.Composable:
    return sql.SQL("DROP VIEW IF EXISTS clean.{v}").format(v=sql.Identifier(f"cv_{dataset_id}"))


def create_view(dataset_id: int, clean_table_id: int, cmap: list[dict[str, Any]]) -> sql.Composable:
    # Column names are the fixed `meaning` values; the physical names are generated.
    cols = [sql.SQL("source_file"), sql.SQL("source_row")] + [
        sql.SQL("{p} AS {m}").format(p=sql.Identifier(m["physical"]), m=sql.Identifier(m["meaning"]))
        for m in cmap
    ]
    return sql.SQL("CREATE VIEW clean.{v} AS SELECT {cols} FROM clean.{t}").format(
        v=sql.Identifier(f"cv_{dataset_id}"),
        cols=sql.SQL(", ").join(cols),
        t=sql.Identifier(f"ct_{clean_table_id}"),
    )
