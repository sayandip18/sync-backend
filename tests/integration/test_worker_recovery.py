"""Workers survive lost connections, restarts and other processes, and no job is left `running` forever."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

import psycopg
import pytest

from app.services.job_runner import JobRunner
from tests.support import GV, all_pages, col


def wait_for(what: Callable[[], object], timeout: float = 20) -> None:
    deadline = time.monotonic() + timeout
    while not what():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


@pytest.fixture
def runner(client) -> Iterator[JobRunner]:
    """The app's own workers, running again whatever the test did to them."""
    r: JobRunner = client.app.state.runner
    grace = r.grace
    yield r
    r.grace = grace
    r.stop()
    r.start()


@pytest.fixture
def dataset(gv, make_dataset) -> tuple[str, int]:
    ds = make_dataset(GV, [{"Code": f"S{i}"} for i in range(50)])
    return ds, gv.suggest(ds, [col("Code", "student_id", pid=True)])["version"]


@contextmanager
def held_before_swap(dsn: str, gv, dataset: tuple[str, int]) -> Iterator[str]:
    """Start a build and hold it just before its swap, with its side table in place."""
    ds, v = dataset
    with psycopg.connect(dsn) as blocker, psycopg.connect(dsn, autocommit=True) as look:
        blocker.execute("SELECT 1 FROM registry.datasets WHERE dataset = %s FOR UPDATE", (ds,))
        job = gv.post(f"/datasets/{ds}/builds", {"version": v}).json()["job_id"]
        side = "%_b" + job.replace("-", "")
        wait_for(
            lambda: look.execute(
                "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND query LIKE '%%active_version%%' "
                "AND EXISTS (SELECT 1 FROM pg_tables WHERE tablename LIKE %s)",
                (side,),
            ).fetchone()
        )
        yield job
        blocker.rollback()


def job_row(dsn: str, job: str) -> tuple:
    with psycopg.connect(dsn) as c:
        return c.execute("SELECT status, attempts FROM registry.build_jobs WHERE id = %s", (job,)).fetchone()


def test_another_process_starting_does_not_touch_a_live_build(client, gv, dataset, raw_dsn) -> None:
    with held_before_swap(raw_dsn, gv, dataset) as job:
        with psycopg.connect(raw_dsn, autocommit=True) as other:
            client.app.state.builds.recover(other)
        assert job_row(raw_dsn, job) == ("running", 1)
    wait_for(lambda: job_row(raw_dsn, job)[0] != "running")
    assert job_row(raw_dsn, job) == ("succeeded", 1)
    assert len(all_pages(gv, *dataset)) == 50


def test_a_job_whose_worker_lost_its_connection_is_run_again(gv, runner, dataset, raw_dsn) -> None:
    with held_before_swap(raw_dsn, gv, dataset) as job:
        with psycopg.connect(raw_dsn, autocommit=True) as c:
            c.execute("SELECT pg_terminate_backend(%s)", (_worker_pid(c),))
    wait_for(lambda: job_row(raw_dsn, job)[0] in ("succeeded", "failed"))
    assert job_row(raw_dsn, job) == ("succeeded", 2)
    assert len(all_pages(gv, *dataset)) == 50
    assert all(t.is_alive() for t in runner._threads)


def _worker_pid(c: psycopg.Connection) -> int:
    found: list[tuple] = []  # between two tries for the lock, the worker is not waiting on it

    def look() -> bool:
        found[:] = c.execute(
            "SELECT pid FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
            "AND query LIKE '%active_version%'"
        ).fetchall()
        return bool(found)

    wait_for(look)
    return found[0][0]


def test_shutdown_queues_a_long_build_again_and_the_next_start_runs_it(gv, runner, dataset, raw_dsn) -> None:
    with held_before_swap(raw_dsn, gv, dataset) as job:
        runner.grace = 0.1
        runner.stop()
        assert job_row(raw_dsn, job) == ("queued", 0)  # a planned stop does not use up an attempt
        with psycopg.connect(raw_dsn) as c:
            left = c.execute(
                "SELECT count(*) FROM pg_tables WHERE tablename LIKE %s", ("%_b" + job.replace("-", ""),)
            ).fetchone()
        assert left == (0,)
    runner.start()
    wait_for(lambda: job_row(raw_dsn, job)[0] == "succeeded")


def test_a_worker_that_cannot_connect_keeps_trying(gv, runner, dataset, raw_dsn, monkeypatch) -> None:
    runner.stop()
    real, calls = runner.service.connect, []

    def flaky() -> psycopg.Connection:
        calls.append(1)
        if len(calls) <= runner.threads_n:
            raise psycopg.OperationalError("too many clients already")
        return real()

    monkeypatch.setattr(runner.service, "connect", flaky)
    runner.start()
    ds, v = dataset
    job = gv.post(f"/datasets/{ds}/builds", {"version": v}).json()["job_id"]
    wait_for(lambda: job_row(raw_dsn, job)[0] == "succeeded")


def test_an_interrupted_job_gives_way_to_a_newer_one_for_the_same_version(
    client, runner, dataset, raw_dsn
) -> None:
    runner.stop()
    ds, v = dataset
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        ids = [
            str(
                c.execute(
                    "INSERT INTO registry.build_jobs (tenant_id, dataset, version, status, attempts) "
                    "VALUES (%s, %s, %s, %s, 1) RETURNING id",
                    (GV, ds, v, status),
                ).fetchone()[0]
            )
            for status in ("running", "queued")
        ]
        client.app.state.builds.recover(c)
    assert [job_row(raw_dsn, i)[0] for i in ids] == ["failed", "queued"]
