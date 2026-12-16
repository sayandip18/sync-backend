"""scripts/prune_versions.py: old builds go, and nothing readers or rollback need."""

from __future__ import annotations

import psycopg
import pytest

from app.db.repositories import builds
from scripts.prune_versions import prune
from tests.support import GV, build, col


@pytest.fixture
def five_versions(gv, make_dataset) -> str:
    ds = make_dataset(GV, [{"Code": f"S{i}", "N": str(i)} for i in range(5)])
    for n in range(5):
        cols = [col("Code", "student_id", pid=True), col("N", "marks", "text", empty_values=[f"none{n}"])]
        res = gv.suggest(ds, cols)
        v = res["version"] or gv.approve(res["suggestion_id"])["version"]
        assert v == n + 1 and build(gv, ds, v)["status"] == "succeeded"
    return ds


def built(gv, ds: str) -> list[int]:
    return [
        v for v in range(1, 6) if gv.get(f"/datasets/{ds}/rows", params={"version": v}).status_code == 200
    ]


def test_prune_keeps_active_previous_and_newest(gv, five_versions, raw_dsn) -> None:
    ds = five_versions
    for v in (1, 2):
        assert gv.post(f"/datasets/{ds}/versions/{v}/activate").status_code == 200
    with psycopg.connect(raw_dsn, autocommit=True) as c:
        mine = [t for t in prune(c, keep=1, apply=False) if t["dataset"] == ds]
        assert [t["version"] for t in mine] == [3, 4] and not any(t["dropped"] for t in mine)
        assert built(gv, ds) == [1, 2, 3, 4, 5]  # a dry run changes nothing
        assert all(builds.drop_clean_table(c, t["id"], 1) for t in mine)
        assert c.execute("SELECT to_regclass(%s)", (f"clean.ct_{mine[0]['id']}",)).fetchone() == (None,)
    assert built(gv, ds) == [1, 2, 5]
    assert len(gv.get(f"/datasets/{ds}/versions").json()["versions"]) == 5
    assert gv.post(f"/datasets/{ds}/versions/2/rollback").status_code == 200
    assert build(gv, ds, 3)["status"] == "succeeded"  # and a pruned version can come back
    assert built(gv, ds) == [1, 2, 3, 5]


def test_prune_skips_a_version_being_built(gv, five_versions, raw_dsn) -> None:
    ds = five_versions
    with psycopg.connect(raw_dsn, autocommit=True) as c, psycopg.connect(raw_dsn) as builder:
        builder.execute(
            "SELECT pg_advisory_lock(hashtextextended(%s, 0))", (builds.version_lock_name(GV, ds, 1),)
        )
        t = next(t for t in builds.prunable_clean_tables(c, 1) if t["dataset"] == ds)
        assert t["version"] == 1 and not builds.drop_clean_table(c, t["id"], 1)
    assert 1 in built(gv, ds)
