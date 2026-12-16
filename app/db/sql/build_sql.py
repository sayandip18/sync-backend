"""SQL for a clean-table build (DESIGN 8.5, 10). One set-based pass; never a Python row loop.

Every name that reaches SQL is generated (clean.ct_<id>, c1..cN, r0/e0/v0/f0 aliases) or goes through
psycopg.sql.Identifier. Client names (source_name) are bound parameters used as JSONB keys.

Row fate, decided in one place (the `status` column of the staging table):
  0 loaded     1 rejected (a value failed to convert, or must not be empty but is)
  2 duplicate  (an earlier loaded row has the same ID; lowest source_file, source_row keeps it)
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from psycopg import sql

from app.db.sql.exprs import ORDER, converted, date_parts, empty, params
from app.domain.models import Column

PHYSICAL_TYPES = {
    "text": "text",
    "integer": "bigint",
    "decimal": "numeric",
    "date": "date",
    "boolean": "boolean",
}
STAGING = sql.Identifier("stg")  # a TEMP table: private to the build's connection


def column_map(columns: Sequence[Column]) -> list[dict[str, Any]]:
    """Logical column -> generated physical name. The API only ever shows the logical side."""
    return [
        {
            "physical": f"c{n}",
            "source_name": c.source_name,
            "meaning": c.meaning,
            "type": c.type,
            "can_be_empty": c.can_be_empty,
            "part_of_id": c.part_of_id,
        }
        for n, c in enumerate(columns, 1)
    ]


def _id(prefix: str, i: int) -> sql.Identifier:
    return sql.Identifier(f"{prefix}{i}")


def _must_be_non_empty(c: Column) -> bool:
    return (not c.can_be_empty) or c.part_of_id


def _raw_needed(c: Column) -> bool:
    """Whether /rejected may have to show this column's text exactly as received."""
    return c.type != "text" or _must_be_non_empty(c)


def create_side_table(side: str, columns: Sequence[Column]) -> sql.Composable:
    cmap = column_map(columns)
    cols = [
        sql.SQL("{n} {t}").format(n=sql.Identifier(m["physical"]), t=sql.SQL(PHYSICAL_TYPES[m["type"]]))
        for m in cmap
    ]
    return sql.SQL(
        "CREATE TABLE clean.{t} (raw_record_id bigint NOT NULL, "
        'source_file text COLLATE "C" NOT NULL, source_row integer NOT NULL{sep}{cols})'
    ).format(
        t=sql.Identifier(side),
        sep=sql.SQL(", " if cols else ""),
        cols=sql.SQL(", ").join(cols),
    )


def staging_query(columns: Sequence[Column]) -> sql.Composable:
    """CREATE TEMP TABLE stg: one row per raw row, with typed values, flags and its fate."""
    idx = range(len(columns))
    base = sql.SQL("raw_record_id, source_file, source_row")
    j = sql.SQL(", ").join

    s0 = sql.SQL(
        "SELECT id AS raw_record_id, source_file, source_row, {raws} FROM raw_records "
        "WHERE tenant_id = %(tenant)s AND dataset = %(dataset)s"
    ).format(
        raws=j(
            sql.SQL("(row_data ->> {k}) AS {r}").format(k=sql.Placeholder(f"k{i}"), r=_id("r", i))
            for i in idx
        )
    )
    s1_cols = [sql.SQL("{e} AS {a}").format(e=empty(i, _id("r", i)), a=_id("e", i)) for i in idx]
    # Dates: parse the shape once (dp); the typed value is arithmetic on it.
    s1_cols += [
        sql.SQL("{p} AS {a}").format(p=date_parts(i, _id("r", i)), a=_id("dp", i))
        for i, c in enumerate(columns)
        if c.type == "date"
    ]
    s1 = sql.SQL("SELECT s0.*, {es} FROM s0").format(es=j(s1_cols))

    def typed(i: int, c: Column) -> sql.Composable:
        conv = (
            sql.SQL("registry._ymd_date({p})").format(p=_id("dp", i))
            if c.type == "date"
            else converted(i, c, _id("r", i))
        )
        value = conv if conv is not None else sql.SQL("registry.trim_ws({r})").format(r=_id("r", i))
        return sql.SQL("CASE WHEN {e} THEN NULL ELSE {v} END AS {a}").format(
            e=_id("e", i), v=value, a=_id("v", i)
        )

    # The received text travels with the row, so rejected values come from the same read as the counts. A
    # text column can only be rejected for being empty; its other values are not worth carrying.
    raws = [
        sql.SQL("CASE WHEN {e} THEN {r} END AS {r}").format(e=_id("e", i), r=_id("r", i))
        if c.type == "text"
        else _id("r", i)
        for i, c in enumerate(columns)
        if _raw_needed(c)
    ]
    s2 = sql.SQL("SELECT {base}, {cols} FROM s1").format(
        base=base,
        cols=j([*(_id("e", i) for i in idx), *(typed(i, c) for i, c in enumerate(columns)), *raws]),
    )
    # f = a non-empty value that did not convert. Text always converts.
    s3 = sql.SQL("SELECT s2.*, {fs} FROM s2").format(
        fs=j(
            sql.SQL("{f} AS {a}").format(
                f=(
                    sql.SQL("(NOT {e} AND {v} IS NULL)").format(e=_id("e", i), v=_id("v", i))
                    if c.type != "text"
                    else sql.SQL("false")
                ),
                a=_id("f", i),
            )
            for i, c in enumerate(columns)
        )
    )
    reject_terms: list[sql.Composable] = [_id("f", i) for i, c in enumerate(columns) if c.type != "text"]
    reject_terms += [_id("e", i) for i, c in enumerate(columns) if _must_be_non_empty(c)]
    rej = sql.SQL(" OR ").join(reject_terms) if reject_terms else sql.SQL("false")
    s4 = sql.SQL("SELECT s3.*, ({rej}) AS rej FROM s3").format(rej=rej)

    id_values = [_id("v", i) for i, c in enumerate(columns) if c.part_of_id]
    if id_values:
        # Typed values, because the clean table's primary key is on the typed values. Rows that were
        # already rejected sort into their own partition (`rej`) so they never hide a good row's ID.
        rn = sql.SQL("row_number() OVER (PARTITION BY rej, {ids} ORDER BY {o})").format(
            ids=j(id_values), o=ORDER
        )
    else:
        rn = sql.SQL("1")
    s5 = sql.SQL("SELECT s4.*, {rn} AS rn FROM s4").format(rn=rn)
    # Stored for rejected rows only: the staging table is read several times.
    out = [base, *(_id(p, i) for p in ("e", "v", "f") for i in idx)]
    out += [
        sql.SQL("CASE WHEN rej OR rn > 1 THEN {r} END AS {r}").format(r=_id("r", i))
        for i, c in enumerate(columns)
        if _raw_needed(c)
    ]

    return sql.SQL(
        # MATERIALIZED: otherwise the planner inlines each stage into its users and re-evaluates the
        # conversion functions once per reference.
        "CREATE TEMP TABLE {stg} AS WITH s0 AS ({s0}), s1 AS MATERIALIZED ({s1}), "
        "s2 AS MATERIALIZED ({s2}), s3 AS MATERIALIZED ({s3}), s4 AS ({s4}), s5 AS ({s5}) SELECT {out}, "
        "CASE WHEN rej THEN 1 WHEN rn > 1 THEN 2 ELSE 0 END AS status FROM s5"
    ).format(stg=STAGING, s0=s0, s1=s1, s2=s2, s3=s3, s4=s4, s5=s5, out=j(out))


def insert_loaded(side: str, columns: Sequence[Column]) -> sql.Composable:
    cmap = column_map(columns)
    names = [sql.Identifier(m["physical"]) for m in cmap]
    vals = [_id("v", i) for i in range(len(columns))]
    return sql.SQL(
        "INSERT INTO clean.{t} (raw_record_id, source_file, source_row{sep}{names}) "
        "SELECT raw_record_id, source_file, source_row{sep}{vals} FROM {stg} WHERE status = 0 "
        "ORDER BY {o}"
    ).format(
        t=sql.Identifier(side),
        sep=sql.SQL(", " if names else ""),
        names=sql.SQL(", ").join(names),
        vals=sql.SQL(", ").join(vals),
        stg=STAGING,
        o=ORDER,
    )


def counts_query() -> sql.Composable:
    return sql.SQL(
        "SELECT count(*) AS received, count(*) FILTER (WHERE status = 0) AS loaded, "
        "count(*) FILTER (WHERE status <> 0) AS rejected FROM {stg}"
    ).format(stg=STAGING)


def add_keys(side: str, columns: Sequence[Column]) -> list[sql.Composable]:
    """Indexes go on after the bulk load. Unique (file, row) serves keyset paging on /rows."""
    cmap = column_map(columns)
    t = sql.Identifier(side)
    stmts: list[sql.Composable] = [
        sql.SQL("ALTER TABLE clean.{t} ADD CONSTRAINT {n} UNIQUE (source_file, source_row)").format(
            t=t, n=sql.Identifier(f"{side}_rowkey")
        )
    ]
    id_cols = [sql.Identifier(m["physical"]) for m in cmap if m["part_of_id"]]
    if id_cols:
        stmts.append(
            sql.SQL("ALTER TABLE clean.{t} ADD CONSTRAINT {n} PRIMARY KEY ({c})").format(
                t=t, n=sql.Identifier(f"{side}_pk"), c=sql.SQL(", ").join(id_cols)
            )
        )
    stmts.append(sql.SQL("ANALYZE clean.{t}").format(t=t))
    return stmts


def insert_rejected(columns: Sequence[Column]) -> sql.Composable:
    """One record per failing value, plus one per duplicate-ID row (column NULL). Reads only the
    staging table: a file reloaded during the build has new raw rows, and these must match the counts."""
    parts: list[sql.Composable] = []

    def part(
        where: sql.Composable, column: sql.Composable, value: sql.Composable, reason: str
    ) -> sql.Composable:
        return sql.SQL(
            "SELECT s.raw_record_id, s.source_file, s.source_row, {c} AS column_name, {v} AS value, "
            "{reason} AS reason FROM {stg} s WHERE {w}"
        ).format(c=column, v=value, reason=sql.Literal(reason), stg=STAGING, w=where)

    for i, c in enumerate(columns):
        raw = sql.SQL("s.{r}").format(r=_id("r", i))
        name = sql.Placeholder(f"k{i}")
        if c.type != "text":
            parts.append(part(sql.SQL("s.{f}").format(f=_id("f", i)), name, raw, "cannot_convert"))
        if _must_be_non_empty(c):
            parts.append(part(sql.SQL("s.{e}").format(e=_id("e", i)), name, raw, "empty_not_allowed"))
    id_parts = [
        sql.SQL("s.{v}").format(v=_id("v", i))  # text: the typed value is the trimmed text
        if c.type == "text"
        else sql.SQL("registry.trim_ws(s.{r})").format(r=_id("r", i))
        for i, c in enumerate(columns)
        if c.part_of_id
    ]
    if id_parts:
        label = sql.SQL("concat_ws(' | ', {p})").format(p=sql.SQL(", ").join(id_parts))
        parts.append(part(sql.SQL("s.status = 2"), sql.SQL("NULL::text"), label, "duplicate_id"))
    if not parts:
        return sql.SQL("SELECT 1 WHERE false")  # nothing can be rejected; caller skips this
    return sql.SQL(
        "INSERT INTO registry.rejected_values (clean_table_id, tenant_id, dataset, version, "
        "raw_record_id, source_file, source_row, column_name, value, reason) "
        "SELECT %(ct)s, %(tenant)s, %(dataset)s, %(version)s, u.raw_record_id, u.source_file, "
        "u.source_row, u.column_name, u.value, u.reason FROM ({u}) u"
    ).format(u=sql.SQL(" UNION ALL ").join(parts))


def build_params(tenant: str, dataset: str, columns: Sequence[Column]) -> dict[str, object]:
    return params(tenant, dataset, columns)
