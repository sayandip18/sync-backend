"""One group's heavy or failing work must not slow, block or fail another group."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from fastapi.testclient import TestClient
from psycopg import sql

from app.config import Settings
from app.db.sql import build_sql as bsql
from app.main import create_app
from app.services import activation
from tests.support import GV, ROOT, Api, add_rows, build, col


@contextmanager
def small_app(dsn: str, **settings) -> Iterator[TestClient]:
    """A second app on the same database, with settings small enough to hit a limit in a test."""
    s = Settings(database_url=dsn, tenants_file=ROOT / "seed" / "tenants.json", **settings)
    with TestClient(create_app(s), raise_server_exceptions=False) as c:
        yield c


def assert_busy(r, code: str = "busy") -> None:
    assert r.status_code == 503, r.text
    assert r.headers["content-type"].startswith("application/problem+json")
    assert int(r.headers["retry-after"]) > 0
    assert r.json()["type"].endswith(code)


def test_join_with_repeats_and_no_matches_is_not_quadratic(gv, make_dataset, raw_dsn) -> None:
    built = []
    for side in ("L", "R"):
        ds = make_dataset(GV, [{"Code": f"{side}0", "N": "0"}])
        with psycopg.connect(raw_dsn, autocommit=True) as c:
            c.execute(
                "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                "SELECT %s, %s, 'test.csv', g + 1, "
                "jsonb_build_object('Code', %s || (g %% 20000), 'N', g::text) "
                "FROM generate_series(1, 40000) g",
                (GV, ds, side),
            )
        v = gv.suggest(ds, [col("Code", "student_id"), col("N", "marks", "integer", pid=True)])["version"]
        assert build(gv, ds, v)["status"] == "succeeded"
        built.append({"dataset": ds, "column": "student_id"})
    t = time.perf_counter()
    r = gv.post("/joins/check", {"left": built[0], "right": built[1]})
    assert time.perf_counter() - t < 5  # the nested loop took over 45 s
    b = r.json()
    assert (b["match_rate"], b["double_counts"], b["kind"]) == (0, False, "many_to_many")


def test_a_full_pool_is_503_with_retry_after_not_500(raw_dsn) -> None:
    with small_app(raw_dsn, pool_min_size=1, pool_max_size=1, pool_timeout_seconds=0.2) as c:
        with c.app.state.pool.connection():
            assert_busy(Api(c, GV).get("/datasets/students/versions"))
        assert Api(c, GV).get("/datasets/no_such/versions").status_code == 404  # and it recovers


def test_rejected_values_survive_a_file_reloaded_during_the_build(
    gv, make_dataset, raw_dsn, monkeypatch
) -> None:
    good = [{"Code": f"S{i}", "N": str(i), "Day": "01/02/2026"} for i in range(1, 3001)]
    ds = make_dataset(GV, good)
    cols = [
        col("Code", "student_id", pid=True),
        col("N", "marks", "integer", pid=True),
        col("Day", "date", "date", format="DD/MM/YYYY"),
    ]
    sid = gv.suggest(ds, cols)["suggestion_id"]
    version = gv.get(f"/suggestions/{sid}").json()["version"]
    if version is None:
        version = gv.approve(sid)["version"]
    add_rows(
        raw_dsn,
        GV,
        ds,
        [
            ("z_late.csv", 1, {"Code": "A", "N": " x ", "Day": "2026-02-01"}),
            ("z_late.csv", 2, {"Code": "  ", "N": "7", "Day": "01/02/2026"}),
            ("z_late.csv", 3, {"Code": " S1 ", "N": " 01 ", "Day": "01/02/2026"}),
        ],
    )
    real = bsql.insert_loaded

    def reload_first(*args):
        """The moment between reading the raw rows and recording what was rejected."""
        with psycopg.connect(raw_dsn) as c:
            c.execute("DELETE FROM raw_records WHERE dataset = %s", (ds,))
        return real(*args)

    monkeypatch.setattr(bsql, "insert_loaded", reload_first)
    job = build(gv, ds, version)
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (3003, 3000, 3)
    with psycopg.connect(raw_dsn) as c:
        got = c.execute(
            "SELECT source_row, column_name, value, reason FROM registry.rejected_values "
            "WHERE dataset = %s ORDER BY source_row, column_name",
            (ds,),
        ).fetchall()
    assert got == [
        (1, "Day", "2026-02-01", "cannot_convert"),
        (1, "N", " x ", "cannot_convert"),
        (2, "Code", "  ", "empty_not_allowed"),
        (3, None, "S1 | 01", "duplicate_id"),
    ]


def test_a_long_read_delays_the_swap_but_not_other_readers(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}"} for i in range(20)])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    assert build(gv, ds, v)["status"] == "succeeded"
    with psycopg.connect(raw_dsn) as reader:
        ct = reader.execute("SELECT id FROM registry.clean_tables WHERE dataset = %s", (ds,)).fetchone()[0]
        reader.execute(sql.SQL("SELECT 1 FROM clean.{t}").format(t=sql.Identifier(f"ct_{ct}")))
        job = gv.post(f"/datasets/{ds}/builds", {"version": v}).json()["job_id"]
        slowest, until = 0.0, time.monotonic() + 6
        while time.monotonic() < until:
            t = time.perf_counter()
            assert gv.get(f"/datasets/{ds}/rows", params={"version": v}).status_code == 200
            slowest = max(slowest, time.perf_counter() - t)
        assert slowest < 3  # one lock timeout, not the whole 6 s the long read lasts
        assert gv.get(f"/jobs/{job}").json()["status"] == "running"
    deadline = time.monotonic() + 15
    while gv.get(f"/jobs/{job}").json()["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.1)
    assert gv.get(f"/jobs/{job}").json()["status"] == "succeeded"


def test_activation_that_cannot_lock_is_503_and_changes_nothing(
    gv, make_dataset, raw_dsn, monkeypatch
) -> None:
    ds = make_dataset(GV, [{"Code": "A"}])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    build(gv, ds, v)
    monkeypatch.setattr(activation, "SWITCH_TRIES", 1)
    with psycopg.connect(raw_dsn) as c:
        c.execute("SELECT 1 FROM registry.datasets WHERE dataset = %s FOR UPDATE", (ds,))
        assert_busy(gv.post(f"/datasets/{ds}/versions/{v}/activate"))
    with psycopg.connect(raw_dsn) as c:
        active = c.execute("SELECT active_version FROM registry.datasets WHERE dataset = %s", (ds,))
        assert active.fetchone() == (None,)
    assert gv.post(f"/datasets/{ds}/versions/{v}/activate").status_code == 200
