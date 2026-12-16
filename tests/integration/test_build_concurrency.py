"""Swap atomicity, same-version serialisation, crash recovery."""

from __future__ import annotations

import threading
import time

import psycopg

from app.services.builds import BuildService
from tests.support import GV, all_pages, build, col


def test_readers_never_see_a_half_built_or_missing_table_during_rebuilds(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}", "N": str(i)} for i in range(1, 3001)])
    res = gv.suggest(ds, [col("Code", "student_id", pid=True), col("N", "marks", "integer")])
    v = res["version"]
    build(gv, ds, v)
    stop = threading.Event()
    problems: list[str] = []
    reads = 0

    def reader() -> None:
        nonlocal reads
        while not stop.is_set():
            r = gv.get(f"/datasets/{ds}/rows", params={"version": v, "limit": 1000})
            reads += 1
            if r.status_code != 200 or len(r.json()["rows"]) != 1000:
                problems.append(f"{r.status_code}: {r.text[:120]}")

    t = threading.Thread(target=reader)
    t.start()
    try:
        for _ in range(4):
            assert build(gv, ds, v)["status"] == "succeeded"
    finally:
        stop.set()
        t.join()
    assert reads > 0 and problems == []
    assert len(all_pages(gv, ds, v)) == 3000  # and nothing duplicated


def test_two_builds_of_the_same_version_at_once_leave_one_correct_table(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}"} for i in range(1, 2001)])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    ids = [gv.post(f"/datasets/{ds}/builds", {"version": v}).json()["job_id"] for _ in range(3)]
    deadline = time.time() + 60
    jobs = []
    while time.time() < deadline:
        jobs = [gv.get(f"/jobs/{j}").json() for j in dict.fromkeys(ids)]
        if all(j["status"] in ("succeeded", "failed") for j in jobs):
            break
        time.sleep(0.1)
    assert all(j["status"] == "succeeded" for j in jobs), jobs
    assert len(all_pages(gv, ds, v)) == 2000


def test_recover_fails_a_job_out_of_attempts_and_drops_orphan_tables(
    client, gv, make_dataset, raw_dsn
) -> None:
    ds = make_dataset(GV, [{"Code": "A"}])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        jid = c.execute(
            "INSERT INTO registry.build_jobs (tenant_id, dataset, version, status, started_at, attempts) "
            "VALUES (%s, %s, %s, 'running', now(), 2) RETURNING id",
            (GV, ds, v),
        ).fetchone()[0]
        orphan = "ct_999999_b" + "a" * 32
        c.execute(f'CREATE TABLE clean."{orphan}" (x int)')
    svc: BuildService = client.app.state.builds
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        svc.recover(c)
    job = gv.get(f"/jobs/{jid}").json()
    assert job["status"] == "failed" and "Start the build again" in job["error"]
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        assert c.execute("SELECT to_regclass(%s)", (f'clean."{orphan}"',)).fetchone() == (None,)


def test_a_failed_build_reports_a_readable_error_and_leaves_no_side_table(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [{"Code": "A"}])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        # Make the staging step fail by dropping a function the build needs, then restore it.
        c.execute("ALTER FUNCTION registry.trim_ws(text) RENAME TO trim_ws_away")
    try:
        job = build(gv, ds, v)
    finally:
        with psycopg.connect(raw_dsn, autocommit=True) as c:
            c.execute("ALTER FUNCTION registry.trim_ws_away(text) RENAME TO trim_ws")
    assert job["status"] == "failed" and job["error"].startswith("Build failed")
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        left = c.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname = 'clean' AND tablename ~ '_b[0-9a-f]{32}$'"
        ).fetchone()[0]
        status = c.execute(
            "SELECT status FROM registry.clean_tables WHERE tenant_id = %s AND dataset = %s", (GV, ds)
        ).fetchone()[0]
    assert left == 0 and status == "failed"
    assert gv.get(f"/datasets/{ds}/rows", params={"version": v}).status_code == 409
    assert build(gv, ds, v)["status"] == "succeeded"  # and a retry works


def test_a_failed_rebuild_keeps_the_previous_complete_table(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}"} for i in range(1, 6)])
    v = gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]
    assert build(gv, ds, v)["status"] == "succeeded"
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        c.execute("ALTER FUNCTION registry.trim_ws(text) RENAME TO trim_ws_away")
    try:
        assert build(gv, ds, v)["status"] == "failed"
    finally:
        with psycopg.connect(raw_dsn, autocommit=True) as c:
            c.execute("ALTER FUNCTION registry.trim_ws_away(text) RENAME TO trim_ws")
    assert len(all_pages(gv, ds, v)) == 5  # still readable
