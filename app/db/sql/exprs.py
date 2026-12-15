"""SQL fragments shared by the profiler and the builder, so both read a value the same way.

Client names never become identifiers here: a source_name is only ever a bound parameter used as a
JSONB key (`row_data ->> %(k0)s`). Conversion itself lives in the registry.* functions (migration 002).
"""

from __future__ import annotations

from collections.abc import Sequence

from psycopg import sql

from app.domain.models import Column

# Code point order, like Python's sorted(): the database default collation may differ.
ORDER = sql.SQL('source_file COLLATE "C", source_row')


def raw(i: int) -> sql.Composable:
    return sql.SQL("(row_data ->> {k})").format(k=sql.Placeholder(f"k{i}"))


def empty(i: int, value: sql.Composable | None = None) -> sql.Composable:
    return sql.SQL("registry.is_empty({raw}, {ev}::text[])").format(
        raw=value if value is not None else raw(i), ev=sql.Placeholder(f"e{i}")
    )


def converted(i: int, col: Column, value: sql.Composable | None = None) -> sql.Composable | None:
    """The typed value, or NULL when it does not convert. None for text (always converts)."""
    v = value if value is not None else raw(i)
    fn = {"integer": "try_integer", "decimal": "try_decimal", "boolean": "try_boolean"}.get(col.type)
    if fn:
        return sql.SQL("registry.{fn}({v})").format(fn=sql.SQL(fn), v=v)
    if col.type == "date":
        return sql.SQL("registry.parse_date({v}, {f})").format(v=v, f=sql.Placeholder(f"f{i}"))
    return None


def date_parts(i: int, value: sql.Composable) -> sql.Composable:
    """[year, month, day] spelled by the value under the column's format, or NULL on a shape mismatch.

    Parsed once per value; registry._ymd_date and _ymd_ambiguous derive everything else from it.
    """
    return sql.SQL("registry._date_parts(registry.trim_ws({v}), {f})").format(
        v=value, f=sql.Placeholder(f"f{i}")
    )


def params(tenant: str, dataset: str, columns: Sequence[Column]) -> dict[str, object]:
    p: dict[str, object] = {"tenant": tenant, "dataset": dataset}
    for i, c in enumerate(columns):
        p[f"k{i}"] = c.source_name
        p[f"e{i}"] = list(c.empty_values)
        p[f"f{i}"] = c.format
    return p
