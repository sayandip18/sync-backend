"""The SQL profiler must produce exactly what the pure reference profiler does (DESIGN 5.3)."""

from __future__ import annotations

import dataclasses
import random

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.db.repositories import profiler
from app.domain.checks import SAMPLE_LIMIT, evaluate
from app.domain.models import Column
from app.domain.profile import RawRow, build_profile
from tests.integration.test_parity import CORPUS
from tests.support import GV

CORPUS_SMALL = [v for v in CORPUS if len(v) < 100]


def _cap(p):
    """The SQL side keeps only SAMPLE_LIMIT empty refs; counts are exact on both sides."""
    cols = {k: dataclasses.replace(c, empty_refs=c.empty_refs[:SAMPLE_LIMIT]) for k, c in p.columns.items()}
    ids = p.ids and dataclasses.replace(p.ids, empty_refs=p.ids.empty_refs[:SAMPLE_LIMIT])
    return dataclasses.replace(p, columns=cols, ids=ids)


def make_columns(variant: int) -> list[Column]:
    fmts = ["DD/MM/YYYY", "MM-DD-YYYY", "YYYY-MM-DD", "DD-Mon-YYYY"]
    return [
        Column("id1", "student_id", "text", False, True),
        Column("id2", "subject", "integer", False, variant % 2 == 0, empty_values=("AB",)),
        Column("n", "marks", "integer", True, False, empty_values=("AB", "N/A")),
        Column("d", "max_marks", "decimal", False, False),
        Column("b", "attendance_status", "boolean", True, False),
        Column("dt", "date", "date", True, False, format=fmts[variant % len(fmts)]),
        Column("t", "remarks", "text", True, False, empty_values=("-",)),
        Column("ghost", "house", "integer", True, False),  # present in no row
    ]


@pytest.mark.parametrize("variant", range(4))
def test_sql_profile_equals_reference(raw_dsn: str, variant: int) -> None:
    rnd = random.Random(variant)
    ds = f"zz_prof_{variant}_{rnd.randrange(10**9)}"
    rows: list[RawRow] = []
    for n in range(1, 121):
        f = "a.csv" if n <= 70 else "B file.csv"
        d = {
            "id1": f"{rnd.randrange(40):03d}",
            "id2": rnd.choice(CORPUS_SMALL[:30] + ["1", "2"]),
            "n": rnd.choice(CORPUS_SMALL),
            "d": rnd.choice(CORPUS_SMALL),
            "b": rnd.choice(CORPUS_SMALL),
            "dt": rnd.choice(CORPUS_SMALL),
            "t": rnd.choice(["x", "-", " - ", "", "  y  "]),
        }
        if rnd.random() < 0.1:
            del d["n"]  # a key missing from a row is an empty value
        rows.append(RawRow(f, n if n <= 70 else n - 70, d))
    with psycopg.connect(raw_dsn, autocommit=True) as conn:
        conn.cursor().executemany(
            "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
            "VALUES (%s, %s, %s, %s, %s)",
            [(GV, ds, r.source_file, r.source_row, Jsonb(dict(r.data))) for r in rows],
        )
        cols = make_columns(variant)
        sql_profile = profiler.profile_dataset(conn, GV, ds, cols)
    py_profile = build_profile(rows, cols)
    assert _cap(sql_profile) == _cap(py_profile)
    assert [r.to_stored() for r in evaluate(cols, sql_profile)] == [
        r.to_stored() for r in evaluate(cols, py_profile)
    ]


def test_hostile_source_names_are_only_keys(raw_dsn: str) -> None:
    names = ["marks; DROP TABLE raw_records", "a'b", 'q"q', "\\", "日本語", "", "%s", "%(k0)s"]
    ds = "zz_prof_hostile"
    with psycopg.connect(raw_dsn, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
            "VALUES (%s, %s, 'f', 1, %s)",
            (GV, ds, Jsonb({n: "1" for n in names})),
        )
        cols = [
            Column(n, "other" if i else "student_id", "integer", False, i == 0) for i, n in enumerate(names)
        ]
        cols = [
            dataclasses.replace(c, meaning=m)
            for c, m in zip(
                cols,
                ["student_id", "marks", "subject", "exam", "room", "house", "class", "remarks"],
                strict=True,
            )
        ]
        p = profiler.profile_dataset(conn, GV, ds, cols)
        assert all(c.present and c.empty == 0 and c.cast_failed == 0 for c in p.columns.values())
        assert conn.execute("SELECT count(*) FROM raw_records WHERE dataset = %s", (ds,)).fetchone() == (1,)
