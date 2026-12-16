"""SQL profiler: fills app.domain.profile.Profile from raw_records with set-based queries.

Shape: ONE scan of raw_records computes, per row and column, a few booleans (empty? converts?
leading zero? ambiguous?) into a TEMP table. Every count and every list of failing values then comes
from that small table, so the conversion functions run once per value, not once per question.

Conversion and emptiness are the registry.* SQL functions (migration 002), the same ones the builder
uses. The pure reference (profile.build_profile) is the oracle in the parity tests.

Counts are exact. The lists of failing values are capped (FAILING_VALUES_CAP) so a column that is wrong
everywhere does not put a quarter of a million values into one JSON document.
"""

from __future__ import annotations

from collections.abc import Sequence

import psycopg
from psycopg import sql

from app.db.sql.exprs import ORDER, converted, date_parts, empty, params, raw
from app.db.util import row, rows
from app.domain.checks import SAMPLE_LIMIT
from app.domain.ids import RowRef
from app.domain.models import Column
from app.domain.profile import ColumnProfile, FailingValue, IdProfile, Profile

FAILING_VALUES_CAP = 5000
WORK_MEM = "128MB"
STAGE = sql.Identifier("prof_rows")


def _c(prefix: str, i: int) -> sql.Identifier:
    return sql.Identifier(f"{prefix}{i}")  # generated alias, e.g. "r0"; never a client name


def _stage_query(columns: Sequence[Column]) -> sql.Composable:
    j = sql.SQL(", ").join
    idx = range(len(columns))
    s = sql.SQL(
        "SELECT source_file, source_row, {cols} FROM raw_records "
        "WHERE tenant_id = %(tenant)s AND dataset = %(dataset)s"
    ).format(
        cols=j(
            [
                sql.SQL("{raw} AS {r}, jsonb_exists(row_data, {k}) AS {p}").format(
                    raw=raw(i), r=_c("r", i), k=sql.Placeholder(f"k{i}"), p=_c("p", i)
                )
                for i in idx
            ]
        )
    )
    # Dates: parse the shape once into dp (parts); validity and ambiguity are arithmetic on it.
    e_cols = [sql.SQL("{e} AS {a}").format(e=empty(i, _c("r", i)), a=_c("e", i)) for i in idx]
    e_cols += [
        sql.SQL("{p} AS {a}").format(p=date_parts(i, _c("r", i)), a=_c("dp", i))
        for i, c in enumerate(columns)
        if c.type == "date"
    ]
    e = sql.SQL("SELECT s.*, {es} FROM s").format(es=j(e_cols))

    # ok = a non-empty value that converts. Text always converts, so it has no flag.
    def ok(i: int, c: Column) -> sql.Composable | None:
        conv = (
            sql.SQL("registry._ymd_date({p})").format(p=_c("dp", i))
            if c.type == "date"
            else converted(i, c, _c("r", i))
        )
        if conv is None:
            return None
        return sql.SQL("(NOT {e} AND {c} IS NOT NULL) AS {a}").format(e=_c("e", i), c=conv, a=_c("ok", i))

    oks = [x for i, c in enumerate(columns) if (x := ok(i, c)) is not None]
    t = sql.SQL("SELECT e.*{sep}{oks} FROM e").format(sep=sql.SQL(", " if oks else ""), oks=j(oks))

    flags: list[sql.Composable] = []
    for i, c in enumerate(columns):
        if c.type in ("integer", "decimal"):
            flags.append(
                sql.SQL("(NOT {e} AND registry.has_leading_zero({r})) AS {a}").format(
                    e=_c("e", i), r=_c("r", i), a=_c("z", i)
                )
            )
        if c.type == "date":
            flags.append(
                sql.SQL("({ok} AND registry._ymd_ambiguous({dp}, {f})) AS {a}").format(
                    ok=_c("ok", i), dp=_c("dp", i), f=sql.Placeholder(f"f{i}"), a=_c("a", i)
                )
            )
    id_cols = [(i, c) for i, c in enumerate(columns) if c.part_of_id]
    if id_cols:
        flags.append(
            sql.SQL("ARRAY[{k}] AS idkey").format(
                k=j([sql.SQL("registry.trim_ws({r})").format(r=_c("r", i)) for i, _ in id_cols])
            )
        )
        flags.append(
            sql.SQL("({a}) AS any_empty").format(a=sql.SQL(" OR ").join(_c("e", i) for i, _ in id_cols))
        )
    u = sql.SQL("SELECT t.*{sep}{flags} FROM t").format(sep=sql.SQL(", " if flags else ""), flags=j(flags))
    if id_cols:
        # dup = a row whose ID repeats an earlier row's (first in source_file, source_row order keeps it).
        final = sql.SQL(
            "SELECT u.*, (NOT any_empty AND row_number() OVER ("
            "PARTITION BY any_empty, idkey ORDER BY {o}) > 1) AS dup FROM u"
        ).format(o=ORDER)
    else:
        final = sql.SQL("SELECT u.* FROM u")
    return sql.SQL(
        # MATERIALIZED is load-bearing: without it the planner inlines each CTE into its users and
        # re-evaluates the conversion functions once per reference (22 s instead of 3 s on 250k rows).
        "CREATE TEMP TABLE {stage} AS WITH s AS ({s}), e AS MATERIALIZED ({e}), "
        "t AS MATERIALIZED ({t}), u AS ({u}) {final}"
    ).format(stage=STAGE, s=s, e=e, t=t, u=u, final=final)


def _aggregate_query(columns: Sequence[Column]) -> sql.Composable:
    parts: list[sql.Composable] = [sql.SQL("count(*) AS total")]
    for i, c in enumerate(columns):
        parts.append(sql.SQL("coalesce(bool_or({p}), false) AS {a}").format(p=_c("p", i), a=_c("present", i)))
        parts.append(sql.SQL("count(*) FILTER (WHERE {e}) AS {a}").format(e=_c("e", i), a=_c("empty", i)))
        if c.type != "text":
            parts.append(
                sql.SQL("count(*) FILTER (WHERE NOT {e} AND NOT {ok}) AS {a}").format(
                    e=_c("e", i), ok=_c("ok", i), a=_c("cast", i)
                )
            )
        if c.type in ("integer", "decimal"):
            parts.append(sql.SQL("count(*) FILTER (WHERE {z}) AS {a}").format(z=_c("z", i), a=_c("zeros", i)))
        if c.type == "date":
            parts.append(
                sql.SQL("count(*) FILTER (WHERE {ok}) AS {a}").format(ok=_c("ok", i), a=_c("dchecked", i))
            )
            parts.append(sql.SQL("count(*) FILTER (WHERE {x}) AS {a}").format(x=_c("a", i), a=_c("damb", i)))
    return sql.SQL("SELECT {cols} FROM {stage}").format(cols=sql.SQL(", ").join(parts), stage=STAGE)


def _predicate(i: int, kind: str) -> sql.Composable:
    e, ok = _c("e", i), _c("ok", i)
    if kind == "empty":
        return sql.SQL("{e}").format(e=e)
    if kind == "cast":
        return sql.SQL("NOT {e} AND NOT {ok}").format(e=e, ok=ok)
    if kind == "zeros":
        return sql.SQL("{z}").format(z=_c("z", i))
    if kind == "ambiguous":
        return sql.SQL("{a}").format(a=_c("a", i))
    raise ValueError(kind)


def _failing_values(conn: psycopg.Connection, i: int, kind: str, limit: int) -> tuple[FailingValue, ...]:
    q = sql.SQL(
        "SELECT source_file, source_row, {r} AS value FROM {stage} WHERE {p} ORDER BY {o} LIMIT {n}"
    ).format(r=_c("r", i), stage=STAGE, p=_predicate(i, kind), o=ORDER, n=sql.Literal(limit))
    return tuple(FailingValue(RowRef(r["source_file"], r["source_row"]), r["value"]) for r in rows(conn, q))


def _id_profile(conn: psycopg.Connection, columns: Sequence[Column]) -> IdProfile | None:
    if not any(c.part_of_id for c in columns):
        return None
    counts = row(
        conn,
        sql.SQL(
            "SELECT count(*) AS rows, count(*) FILTER (WHERE any_empty) AS empty, "
            "count(*) FILTER (WHERE dup) AS repeated FROM {stage}"
        ).format(stage=STAGE),
    )
    assert counts is not None
    empty_refs = tuple(
        RowRef(r["source_file"], r["source_row"])
        for r in rows(
            conn,
            sql.SQL(
                "SELECT source_file, source_row FROM {stage} WHERE any_empty ORDER BY {o} LIMIT {n}"
            ).format(stage=STAGE, o=ORDER, n=sql.Literal(SAMPLE_LIMIT)),
        )
    )
    repeats = tuple(
        FailingValue(RowRef(r["source_file"], r["source_row"]), " | ".join(r["idkey"]))
        for r in rows(
            conn,
            sql.SQL(
                "SELECT source_file, source_row, idkey FROM {stage} WHERE dup ORDER BY {o} LIMIT {n}"
            ).format(stage=STAGE, o=ORDER, n=sql.Literal(FAILING_VALUES_CAP)),
        )
    )
    return IdProfile(
        rows=counts["rows"],
        empty=counts["empty"],
        empty_refs=empty_refs,
        full=counts["rows"] - counts["empty"],
        repeated=counts["repeated"],
        repeats=repeats,
    )


def profile_dataset(
    conn: psycopg.Connection, tenant_id: str, dataset: str, columns: Sequence[Column]
) -> Profile:
    drop = sql.SQL("DROP TABLE IF EXISTS pg_temp.{stage}").format(stage=STAGE)
    conn.execute(drop)
    # The staging step sorts every row of the dataset for the duplicate-ID window; the default 4 MB
    # work_mem makes that spill to disk (about 2x slower on 250k rows). Local to this transaction.
    conn.execute("SELECT set_config('work_mem', %s, true)", (WORK_MEM,))
    try:
        conn.execute(_stage_query(columns), params(tenant_id, dataset, columns))
        agg = row(conn, _aggregate_query(columns))
        assert agg is not None
        profiles: dict[str, ColumnProfile] = {}
        for i, c in enumerate(columns):
            empty_n, cast = agg[f"empty{i}"], agg.get(f"cast{i}", 0)
            zeros, damb = agg.get(f"zeros{i}", 0), agg.get(f"damb{i}", 0)
            profiles[c.source_name] = ColumnProfile(
                present=agg[f"present{i}"],
                total=agg["total"],
                empty=empty_n,
                empty_refs=tuple(fv.ref for fv in _failing_values(conn, i, "empty", SAMPLE_LIMIT))
                if empty_n
                else (),
                cast_failed=cast,
                cast_failures=_failing_values(conn, i, "cast", FAILING_VALUES_CAP) if cast else (),
                leading_zero=zeros,
                leading_zero_values=_failing_values(conn, i, "zeros", FAILING_VALUES_CAP) if zeros else (),
                date_checked=agg.get(f"dchecked{i}", 0),
                date_ambiguous=damb,
                date_ambiguous_values=_failing_values(conn, i, "ambiguous", FAILING_VALUES_CAP)
                if damb
                else (),
            )
        return Profile(columns=profiles, ids=_id_profile(conn, columns))
    finally:
        # Plain DROP, not ON COMMIT DROP: callers may be in autocommit. If the transaction already
        # failed this raises, but then it is rolled back and the temp table with it.
        try:
            conn.execute(drop)
        except psycopg.Error:
            pass
