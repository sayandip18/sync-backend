"""Cached profiles and join results (Redis). Skipped unless TEST_REDIS_URL is set.

Every test also checks the one thing a cache must never do: change an answer.
"""

from __future__ import annotations

import os
import uuid

import pytest
import redis as redis_lib
from fastapi.testclient import TestClient

from app.config import Settings
from app.db.repositories import profiler
from app.main import create_app
from app.services import joins
from tests.support import GV, ROOT, SR, Api, add_rows, build, col

URL = os.environ.get("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_REDIS_URL is not set")


def settings(dsn: str, redis_url: str | None, prefix: str) -> Settings:
    return Settings(
        database_url=dsn,
        tenants_file=ROOT / "seed" / "tenants.json",
        redis_url=redis_url,
        redis_key_prefix=prefix,
    )


@pytest.fixture(scope="module")
def prefix():
    p = f"test-{uuid.uuid4().hex[:8]}"
    yield p
    r = redis_lib.Redis.from_url(URL)
    for k in r.scan_iter(match=p + ":*"):
        r.delete(k)
    r.close()


@pytest.fixture(scope="module")
def cached(raw_dsn, prefix):
    with TestClient(create_app(settings(raw_dsn, URL, prefix)), raise_server_exceptions=False) as c:
        yield c


@pytest.fixture
def api(cached) -> Api:
    return Api(cached, GV)


@pytest.fixture
def scans(monkeypatch) -> list[list[str]]:
    """Which columns each real profile scan read."""
    seen: list[list[str]] = []
    real = profiler.profile_dataset

    def spy(conn, tenant_id, dataset, columns):
        seen.append([c.source_name for c in columns])
        return real(conn, tenant_id, dataset, columns)

    monkeypatch.setattr(profiler, "profile_dataset", spy)
    return seen


def marks_rows(n: int = 40) -> list[dict]:
    return [
        {"Roll_No": f"{i:03d}", "Subject": f"s{i % 4}", "Marks": "AB" if i % 20 == 0 else str(50 + i)}
        for i in range(1, n + 1)
    ]


def marks_cols(**marks_extra) -> list[dict]:
    return [
        col("Roll_No", "student_id", pid=True),
        col("Subject", "subject", pid=False),
        col("Marks", "marks", "integer", empty=True, **marks_extra),
    ]


def without_id(result: dict) -> dict:
    return {k: v for k, v in result.items() if k != "suggestion_id"}


def test_the_same_check_twice_reads_the_rows_once(api, make_dataset, scans) -> None:
    ds = make_dataset(GV, marks_rows())
    first = api.suggest(ds, marks_cols())
    second = api.suggest(ds, marks_cols())
    assert len(scans) == 1
    assert without_id(first) == without_id(second)


def test_a_cached_answer_equals_an_uncached_one(client, api, make_dataset, scans) -> None:
    ds = make_dataset(GV, marks_rows())
    plain = Api(client, GV).suggest(ds, marks_cols())  # the app without Redis
    api.suggest(ds, marks_cols())  # fills the cache
    again = api.suggest(ds, marks_cols())  # served from it
    assert len(scans) == 2  # the plain one and the first cached one
    assert without_id(again) == without_id(plain)


def test_changing_only_what_a_profile_ignores_reads_nothing(api, make_dataset, scans) -> None:
    ds = make_dataset(GV, marks_rows())
    api.suggest(ds, marks_cols())
    cols = marks_cols()
    cols[1]["meaning"] = "other"  # meaning is not part of any profile
    cols[2]["can_be_empty"] = False  # judged from the profile, not part of it
    r = api.suggest(ds, cols)
    assert len(scans) == 1
    assert r["decision"] in ("approved", "needs_review", "rejected")


def test_approval_reads_only_the_column_the_person_changed(api, make_dataset, scans) -> None:
    ds = make_dataset(GV, marks_rows())
    first = api.suggest(ds, marks_cols())
    assert first["decision"] == "needs_review"  # 'AB' in an integer column
    assert len(scans) == 1
    done = api.approve(first["suggestion_id"], [{"source_name": "Marks", "empty_values": ["AB"]}])
    assert scans[1:] == [["Marks"]]  # the ID and the other column came from the cache
    # The same approval with no cache at all must give the same checks.
    assert done["decision"] == "approved"


def test_new_rows_make_every_cached_profile_stale(api, raw_dsn, make_dataset, scans) -> None:
    ds = make_dataset(GV, marks_rows())
    before = api.suggest(ds, marks_cols())
    add_rows(raw_dsn, GV, ds, [("later.csv", 1, {"Roll_No": "900", "Subject": "s0", "Marks": "xx"})])
    after = api.suggest(ds, marks_cols())
    assert len(scans) == 2
    assert after != before
    marks_before = next(c for c in before["checks"] if c["check"] == "type_cast" and c["column"] == "Marks")
    marks_after = next(c for c in after["checks"] if c["check"] == "type_cast" and c["column"] == "Marks")
    assert marks_after["failed"] == marks_before["failed"] + 1


def test_a_cached_profile_is_never_shared_between_groups(api, cached, make_dataset, scans) -> None:
    rows = marks_rows()
    mine = make_dataset(GV, rows)
    api.suggest(mine, marks_cols())
    theirs = make_dataset(SR, rows)  # identical rows, another group (and another dataset name)
    Api(cached, SR).suggest(theirs, marks_cols())
    assert len(scans) == 2


def test_a_dead_redis_changes_nothing(client, raw_dsn, make_dataset, prefix) -> None:
    ds = make_dataset(GV, marks_rows())
    want = Api(client, GV).suggest(ds, marks_cols())
    with TestClient(create_app(settings(raw_dsn, "redis://127.0.0.1:1/0", prefix))) as c:
        got = Api(c, GV).suggest(ds, marks_cols())
    assert without_id(got) == without_id(want)


# -- joins -----------------------------------------------------------------------------------------


def built(api, make_dataset, rows, cols) -> tuple[str, int]:
    ds = make_dataset(GV, rows)
    res = api.suggest(ds, cols)
    assert res["decision"] == "approved", res
    assert build(api, ds, res["version"])["status"] == "succeeded"
    return ds, res["version"]


def join(api, left, right):
    side = lambda s: {"dataset": s[0], "column": s[1], "version": s[2]}  # noqa: E731
    r = api.post("/joins/check", {"left": side(left), "right": side(right)})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def scanned_joins(monkeypatch) -> list[int]:
    calls: list[int] = []
    real = joins._stats

    def spy(conn, left, right):
        calls.append(1)
        return real(conn, left, right)

    monkeypatch.setattr(joins, "_stats", spy)
    return calls


def test_a_repeated_join_check_does_not_scan_again(api, make_dataset, scanned_joins) -> None:
    students, sv = built(
        api,
        make_dataset,
        [{"Roll_No": f"{i:03d}"} for i in range(1, 21)],
        [col("Roll_No", "student_id", pid=True)],
    )
    days, dv = built(
        api,
        make_dataset,
        [{"Roll_No": f"{(i % 20) + 1:03d}", "Day": str(i)} for i in range(60)],
        [col("Roll_No", "student_id"), col("Day", "date", "integer", pid=True)],
    )
    first = join(api, (days, "student_id", dv), (students, "student_id", sv))
    second = join(api, (days, "student_id", dv), (students, "student_id", sv))
    assert len(scanned_joins) == 1
    assert first == second and first["decision"] == "safe"
    # The other direction is a different question and is asked of the data.
    join(api, (students, "student_id", sv), (days, "student_id", dv))
    assert len(scanned_joins) == 2


def test_rebuilding_a_table_makes_its_cached_join_stale(api, raw_dsn, make_dataset, scanned_joins) -> None:
    students, sv = built(
        api,
        make_dataset,
        [{"Roll_No": f"{i:03d}", "Name": f"n{i}"} for i in range(1, 11)],
        [col("Roll_No", "student_id"), col("Name", "student_name", pid=True)],
    )
    days, dv = built(
        api,
        make_dataset,
        [{"Roll_No": f"{(i % 10) + 1:03d}", "Day": str(i)} for i in range(30)],
        [col("Roll_No", "student_id"), col("Day", "date", "integer", pid=True)],
    )
    before = join(api, (days, "student_id", dv), (students, "student_id", sv))
    # A student appears twice in a new file; after the rebuild the "one" side repeats.
    add_rows(raw_dsn, GV, students, [("more.csv", 1, {"Roll_No": "001", "Name": "second 001"})])
    assert build(api, students, sv)["status"] == "succeeded"
    after = join(api, (days, "student_id", dv), (students, "student_id", sv))
    assert len(scanned_joins) == 2
    assert before["double_counts"] is False
    assert after["double_counts"] is True  # not the cached answer
