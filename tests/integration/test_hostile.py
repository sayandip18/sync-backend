"""Names and values from school files are hostile. Nothing here may break the database (DESIGN 9.1)."""

from __future__ import annotations

import urllib.parse

import psycopg
import pytest

from tests.integration.test_joins import built_dataset, join
from tests.support import GV, all_pages, build, col

HOSTILE_NAMES = [
    "marks; DROP TABLE raw_records",
    'quote"here',
    "it's",
    "back\\slash",
    "日本語 列",
    "x" * 200,
    "Present?",
    "%s",
    "%(k0)s",
    "a.b",
    "ünï",
    "--comment",
    "line\nbreak",
]
MEANINGS = [
    "student_id",
    "marks",
    "subject",
    "exam",
    "room",
    "house",
    "class",
    "remarks",
    "section",
    "student_name",
    "max_marks",
    "class_teacher",
    "other",
]


def table_exists(dsn: str, name: str) -> bool:
    with psycopg.connect(dsn, autocommit=True) as c:
        return c.execute("SELECT to_regclass(%s)", (name,)).fetchone()[0] is not None


def test_hostile_column_names_survive_check_and_save(gv, make_dataset, raw_dsn) -> None:
    rows = [
        {name: f"v{i}" if j == 0 else str(i) for j, name in enumerate(HOSTILE_NAMES)} for i in range(1, 6)
    ]
    ds = make_dataset(GV, rows)
    cols = [col(HOSTILE_NAMES[0], MEANINGS[0], "text", pid=True)]
    cols += [
        col(name, m, "integer", empty=True) for name, m in zip(HOSTILE_NAMES[1:], MEANINGS[1:], strict=True)
    ]
    res = gv.suggest(ds, cols)
    assert res["decision"] == "approved", res
    assert {c["column"] for c in res["checks"]} <= {None, *HOSTILE_NAMES}  # echoed exactly as sent
    detail = gv.get(f"/datasets/{ds}/versions/{res['version']}").json()
    assert [c["source_name"] for c in detail["columns"]] == HOSTILE_NAMES
    assert table_exists(raw_dsn, "raw_records")


def test_hostile_names_build_and_report_rejections_by_exact_name(gv, make_dataset, raw_dsn) -> None:
    names = HOSTILE_NAMES[:4]
    rows = [{names[0]: f"id{i}", names[1]: str(i), names[2]: "x", names[3]: "y"} for i in range(1, 1001)]
    ds = make_dataset(GV, rows)
    cols = [
        col(names[0], "student_id", pid=True),
        col(names[1], "marks", "integer"),
        col(names[2], "subject", empty=True),
        col(names[3], "remarks", "text", empty=True),
    ]
    res = gv.suggest(ds, cols)
    assert res["decision"] == "approved", res
    # A late file brings a value that cannot convert in the column with the nastiest name.
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        from psycopg.types.json import Jsonb

        c.execute(
            "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
            "VALUES (%s, %s, %s, 1, %s)",
            (
                GV,
                ds,
                "it's; DROP TABLE x.csv",
                Jsonb({names[0]: "late", names[1]: "oops", names[2]: "", names[3]: ""}),
            ),
        )
    job = build(gv, ds, res["version"])
    assert job["status"] == "succeeded" and job["rows_rejected"] == 1
    rej = all_pages(gv, ds, res["version"], "rejected")
    assert rej == [
        {
            "source_file": "it's; DROP TABLE x.csv",
            "source_row": 1,
            "column": names[1],
            "value": "oops",
            "reason": "cannot_convert",
        }
    ]
    rows_out = all_pages(gv, ds, res["version"])
    assert len(rows_out) == 1000 and set(rows_out[0]) >= {"student_id", "marks", "subject", "remarks"}
    # physical tables are generated names only
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        names_in_clean = {
            r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'clean'")
        }
        cols_in_clean = {
            r[0]
            for r in c.execute(
                "SELECT attname FROM pg_attribute a JOIN pg_class t ON t.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = t.relnamespace "
                "WHERE n.nspname = 'clean' AND t.relname ~ '^ct_[0-9]+$' "
                "AND a.attnum > 0 AND NOT a.attisdropped"
            )
        }
    assert all(n.startswith("ct_") for n in names_in_clean)
    assert cols_in_clean <= {"raw_record_id", "source_file", "source_row", *[f"c{i}" for i in range(1, 20)]}
    # and a join over a column that came from a hostile source name
    other, _ = built_dataset(gv, make_dataset, GV, [{"K": "1"}], [col("K", "marks", "integer", pid=True)])
    assert join(gv, (ds, "marks"), (other, "marks")).status_code == 200
    assert table_exists(raw_dsn, "raw_records")


@pytest.mark.parametrize(
    "bad",
    ["x; DROP TABLE raw_records", "Students", "a-b", "1abc", "", "a" * 64, "a b", "é", "a\n", "a'b", '"; --'],
)
def test_hostile_dataset_names(gv, bad) -> None:
    r = gv.post("/suggestions", {"dataset": bad, "columns": [col("A", "other")]})
    assert r.status_code == 422
    # In a path, the same text is just a dataset that does not exist.
    q = urllib.parse.quote(bad, safe="")
    for path in (f"/datasets/{q}/versions", f"/datasets/{q}/rows", f"/datasets/{q}/rejected?version=1"):
        got = gv.get(path)
        assert got.status_code in (404, 422), (path, got.status_code)
    assert gv.post(f"/datasets/{q}/builds", {"version": 1}).status_code == 404


def test_hostile_values_empty_markers_and_file_names_are_inert(gv, make_dataset, raw_dsn) -> None:
    evil = "'; DROP TABLE raw_records; --"
    rows = [
        (f"o'brien {i}.csv", i, {"K": f"k{i}", "M": evil if i == 1 else str(i), "Pct": "%s %(x)s"})
        for i in range(1, 12)
    ]
    ds = make_dataset(GV, rows)
    cols = [
        col("K", "student_id", pid=True),
        col("M", "marks", "integer", empty=True, empty_values=[evil, "%s", "100%"]),
        col("Pct", "remarks", empty=True),
    ]
    res = gv.suggest(ds, cols)
    assert res["decision"] == "approved", res
    job = build(gv, ds, res["version"])
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (11, 11, 0)
    out = all_pages(gv, ds, res["version"])
    assert out[0]["marks"] is None and out[0]["remarks"] == "%s %(x)s"
    assert out[0]["source_file"] == "o'brien 1.csv"
    assert table_exists(raw_dsn, "raw_records")


def test_hostile_approver_and_override_fields_are_just_data(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"A": "007"}, {"A": "008"}])
    res = gv.suggest(ds, [col("A", "student_id", "integer", pid=True)])
    done = gv.post(
        f"/suggestions/{res['suggestion_id']}/approve",
        {
            "approved_by": "'); DROP TABLE registry.suggestions;--",
            "columns": [{"source_name": "A", "empty_values": ["';--"]}],
        },
    )
    assert done.status_code == 200, done.text
    assert gv.get(f"/suggestions/{res['suggestion_id']}").status_code == 200
