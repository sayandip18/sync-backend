"""One group's heavy or failing work must not slow, block or fail another group."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.support import GV, ROOT, Api, build, col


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
