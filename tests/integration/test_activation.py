"""Bonus: activate / rollback without downtime (DESIGN 13)."""

from __future__ import annotations

import threading

import psycopg
import pytest
from psycopg import sql

from tests.support import GV, build, col


def view_query(dataset_id: int, select: str = "*", tail: str = "") -> sql.Composed:
    """SELECT from the dataset's view, with the view name quoted as an identifier."""
    return sql.SQL("SELECT {sel} FROM clean.{v} {tail}").format(
        sel=sql.SQL(select), v=sql.Identifier(f"cv_{dataset_id}"), tail=sql.SQL(tail)
    )


def dataset_id(dsn: str, dataset: str) -> int:
    with psycopg.connect(dsn, autocommit=True) as c:
        return c.execute(
            "SELECT id FROM registry.datasets WHERE tenant_id = %s AND dataset = %s", (GV, dataset)
        ).fetchone()[0]


def two_versions(gv, make_dataset, n: int = 30):
    """v1: id + integer marks. v2: the same plus a house column, so the two versions look different."""
    ds = make_dataset(GV, [{"K": f"S{i}", "M": str(i), "H": "red"} for i in range(1, n + 1)])
    base = [col("K", "student_id", pid=True), col("M", "marks", "integer")]
    v1 = gv.suggest(ds, base)["version"]
    v2 = gv.suggest(ds, [*base, col("H", "house", empty=True)])["version"]
    assert (v1, v2) == (1, 2)
    return ds


def rows_version(gv, ds, **params):
    return gv.get(f"/datasets/{ds}/rows", params={"limit": 1000, **params}).json()


def activate(gv, ds, v, expect=200):
    r = gv.post(f"/datasets/{ds}/versions/{v}/activate")
    assert r.status_code == expect, (r.status_code, r.text[:400])
    return r.json()


def rollback(gv, ds, v, expect=200):
    r = gv.post(f"/datasets/{ds}/versions/{v}/rollback")
    assert r.status_code == expect, (r.status_code, r.text[:400])
    return r.json()


@pytest.mark.bonus
def test_activate_builds_if_needed_and_switches_default_readers(gv, make_dataset) -> None:
    ds = two_versions(gv, make_dataset)
    build(gv, ds, 1)
    assert activate(gv, ds, 1) == {"dataset": ds, "active_version": 1}
    assert rows_version(gv, ds)["version"] == 1
    # v2 has no build yet: activation builds it, waits, then switches.
    assert activate(gv, ds, 2) == {"dataset": ds, "active_version": 2}
    page = rows_version(gv, ds)
    assert page["version"] == 2 and all("house" in r for r in page["rows"])
    assert rows_version(gv, ds, version=1)["version"] == 1  # v1 is still readable beside it


@pytest.mark.bonus
def test_activating_the_active_version_is_a_noop(gv, make_dataset) -> None:
    ds = two_versions(gv, make_dataset)
    activate(gv, ds, 1)
    assert activate(gv, ds, 1)["active_version"] == 1
    assert rows_version(gv, ds)["version"] == 1


@pytest.mark.bonus
def test_active_version_beats_a_higher_build(gv, make_dataset) -> None:
    ds = two_versions(gv, make_dataset)
    build(gv, ds, 1)
    build(gv, ds, 2)
    assert rows_version(gv, ds)["version"] == 2  # nothing activated: highest completed build
    activate(gv, ds, 1)
    assert rows_version(gv, ds)["version"] == 1  # now the active version, though v2 is built


@pytest.mark.bonus
def test_unknown_things_are_404(gv, sr, make_dataset) -> None:
    ds = two_versions(gv, make_dataset)
    assert gv.post(f"/datasets/{ds}/versions/9/activate").status_code == 404
    assert gv.post(f"/datasets/{ds}/versions/9/rollback").status_code == 404
    assert gv.post("/datasets/no_such_set/versions/1/activate").status_code == 404
    for path in ("activate", "rollback"):
        r = sr.post(f"/datasets/{ds}/versions/1/{path}")
        assert r.status_code == 404 and r.headers["content-type"].startswith("application/problem+json")
    assert activate(gv, ds, 1)["active_version"] == 1  # the other tenant changed nothing


@pytest.mark.bonus
def test_guard_refuses_when_the_new_version_rejects_rows_the_active_one_loaded(gv, make_dataset) -> None:
    rows = [{"K": f"S{i}", "M": "oops" if i == 7 else str(i)} for i in range(1, 1001)]
    ds = make_dataset(GV, rows)
    v1 = gv.suggest(ds, [col("K", "student_id", pid=True), col("M", "marks", "text")])["version"]
    # 1 bad value in 1,000 is within the 0.1% limit, so the check passes and a person approves the
    # type change; the build then has to reject that row.
    res = gv.suggest(ds, [col("K", "student_id", pid=True), col("M", "marks", "integer")])
    assert res["decision"] == "needs_review"
    v2 = gv.approve(res["suggestion_id"])["version"]
    activate(gv, ds, v1)
    r = gv.post(f"/datasets/{ds}/versions/{v2}/activate")
    assert r.status_code == 409 and r.json()["type"].endswith("activation_refused")
    assert "rejects 1 row" in r.json()["detail"] and "test.csv row 7" in r.json()["detail"]
    assert rows_version(gv, ds)["version"] == v1  # untouched
    assert gv.get(f"/datasets/{ds}/versions/{v2}").status_code == 200  # still a saved version


@pytest.mark.bonus
def test_guard_refuses_when_column_sums_differ_over_the_rows_both_loaded(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"K": f"S{i}", "M": str(i)} for i in range(1, 21)])
    base = [col("K", "student_id", pid=True)]
    v1 = gv.suggest(ds, [*base, col("M", "marks", "integer", empty=True)])["version"]
    # Same column, but now "5" counts as empty: that row still loads, with no marks, so totals differ.
    res = gv.suggest(ds, [*base, col("M", "marks", "integer", empty=True, empty_values=["5"])])
    v2 = gv.approve(res["suggestion_id"])["version"]
    activate(gv, ds, v1)
    r = gv.post(f"/datasets/{ds}/versions/{v2}/activate")
    assert r.status_code == 409
    assert "total of 'marks'" in r.json()["detail"] and "210" in r.json()["detail"]
    assert rows_version(gv, ds)["version"] == v1


@pytest.mark.bonus
def test_a_widened_type_passes_the_guards_and_the_view_follows(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [{"K": f"S{i}", "M": str(i)} for i in range(1, 11)])
    base = [col("K", "student_id", pid=True)]
    gv.suggest(ds, [*base, col("M", "marks", "integer")])
    v2 = gv.suggest(ds, [*base, col("M", "marks", "decimal")])["version"]
    activate(gv, ds, 1)
    activate(gv, ds, v2)  # integer -> decimal: the view has to be dropped and re-created
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        q = view_query(dataset_id(raw_dsn, ds), "pg_typeof(marks)::text, count(*)", "GROUP BY 1")
        typ = c.execute(q).fetchone()
    assert typ == ("numeric", 10)


@pytest.mark.bonus
def test_rollback(gv, make_dataset) -> None:
    ds = two_versions(gv, make_dataset)
    activate(gv, ds, 1)
    activate(gv, ds, 2)
    assert rollback(gv, ds, 2) == {"dataset": ds, "active_version": 1}
    assert rows_version(gv, ds)["version"] == 1
    # refused: 1 is active but there is nothing before it; 2 is not active
    assert rollback(gv, ds, 1, expect=409)["type"].endswith("activation_refused")
    assert rollback(gv, ds, 2, expect=409)["type"].endswith("activation_refused")
    # and it can go forward again
    assert activate(gv, ds, 2)["active_version"] == 2
    assert rollback(gv, ds, 2)["active_version"] == 1


@pytest.mark.bonus
def test_rollback_with_nothing_active_is_409(gv, make_dataset) -> None:
    ds = two_versions(gv, make_dataset)
    build(gv, ds, 1)
    assert rollback(gv, ds, 1, expect=409)["type"].endswith("activation_refused")


@pytest.mark.bonus
def test_rebuilding_the_active_version_keeps_readers_and_the_view_working(gv, make_dataset, raw_dsn) -> None:
    ds = two_versions(gv, make_dataset)
    activate(gv, ds, 2)
    assert build(gv, ds, 2)["status"] == "succeeded"  # drops and re-creates the view around the swap
    assert rows_version(gv, ds)["version"] == 2
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        n = c.execute(view_query(dataset_id(raw_dsn, ds), "count(*)")).fetchone()[0]
    assert n == 30


@pytest.mark.bonus
def test_a_failing_build_blocks_activation_with_a_readable_reason(gv, make_dataset, raw_dsn) -> None:
    ds = two_versions(gv, make_dataset)
    activate(gv, ds, 1)
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        c.execute("ALTER FUNCTION registry.trim_ws(text) RENAME TO trim_ws_away")
    try:
        r = gv.post(f"/datasets/{ds}/versions/2/activate")
    finally:
        with psycopg.connect(raw_dsn, autocommit=True) as c:
            c.execute("ALTER FUNCTION registry.trim_ws_away(text) RENAME TO trim_ws")
    assert r.status_code == 409 and "could not be built" in r.json()["detail"]
    assert rows_version(gv, ds)["version"] == 1


@pytest.mark.bonus
def test_reads_never_fail_or_mix_versions_while_switching(gv, make_dataset, raw_dsn) -> None:
    ds = two_versions(gv, make_dataset, n=400)
    build(gv, ds, 1)
    build(gv, ds, 2)
    activate(gv, ds, 1)
    did = dataset_id(raw_dsn, ds)
    stop = threading.Event()
    problems: list[str] = []
    seen: set[int] = set()

    def api_reader() -> None:
        while not stop.is_set():
            r = gv.get(f"/datasets/{ds}/rows", params={"limit": 500})
            if r.status_code != 200:
                problems.append(f"api {r.status_code}: {r.text[:100]}")
                continue
            body = r.json()
            seen.add(body["version"])
            has_house = {("house" in row) for row in body["rows"]}
            if len(body["rows"]) != 400 or has_house != {body["version"] == 2}:
                problems.append(f"mixed or short answer: version {body['version']}, {has_house}")

    def view_reader() -> None:
        # `SELECT *` with prepare=False: a prepared SELECT * would (correctly) fail with "cached plan
        # must not change result type" when the version's column set changes. The explicit-column
        # query is prepared and must keep working, because those columns exist in both versions.
        with psycopg.connect(raw_dsn, autocommit=True) as c:
            while not stop.is_set():
                try:
                    cur = c.execute(view_query(did), prepare=False)
                    cols = {d.name for d in cur.description}
                    n = len(cur.fetchall())
                    stable = c.execute(view_query(did, "student_id, marks"), prepare=True).fetchall()
                except psycopg.Error as e:
                    problems.append(f"view: {e}")
                    continue
                base = {"source_file", "source_row", "student_id", "marks"}
                if n != 400 or len(stable) != 400 or cols not in (base, base | {"house"}):
                    problems.append(f"view mixed: {n} rows, {sorted(cols)}")

    threads = [
        threading.Thread(target=api_reader),
        threading.Thread(target=api_reader),
        threading.Thread(target=view_reader),
    ]
    for t in threads:
        t.start()
    try:
        for _ in range(6):
            activate(gv, ds, 2)
            rollback(gv, ds, 2)
    finally:
        stop.set()
        for t in threads:
            t.join()
    assert problems == [], problems[:5]
    assert seen == {1, 2}  # the readers really did see both versions
