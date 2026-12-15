"""POST /joins/check: decided from the clean tables' data, never from names (R15, R16)."""

from __future__ import annotations

import pytest

from tests.support import GV, SR, build, col


def built_dataset(api, make_dataset, tenant, rows, cols, version_wanted=1) -> tuple[str, int]:
    ds = make_dataset(tenant, rows)
    res = api.suggest(ds, cols)
    assert res["decision"] == "approved", res
    assert build(api, ds, res["version"])["status"] == "succeeded"
    return ds, res["version"]


def join(api, left, right):
    def side(s):
        d = {"dataset": s[0], "column": s[1]}
        if len(s) > 2:
            d["version"] = s[2]
        return d

    return api.post("/joins/check", {"left": side(left), "right": side(right)})


@pytest.fixture
def school(gv, make_dataset):
    """students (unique ids), attendance (many rows per student), marks (several per student)."""
    students, sv = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"Roll_No": f"{i:03d}", "Name": f"n{i}"} for i in range(1, 21)],
        [col("Roll_No", "student_id", pid=True), col("Name", "student_name")],
    )
    attendance, av = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"Roll_No": f"{(i % 20) + 1:03d}", "Day": str(i)} for i in range(100)],
        [col("Roll_No", "student_id"), col("Day", "date", "integer", pid=True)],
    )
    marks, mv = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"Roll_No": f"{(i % 20) + 1:03d}", "Subject": f"s{i // 20}"} for i in range(60)],
        [col("Roll_No", "student_id", pid=True), col("Subject", "subject", pid=True)],
    )
    return {"students": (students, sv), "attendance": (attendance, av), "marks": (marks, mv)}


def test_many_to_one_is_safe(gv, school) -> None:
    r = join(gv, (school["attendance"][0], "student_id"), (school["students"][0], "student_id"))
    assert r.status_code == 200, r.text
    b = r.json()
    assert b == {
        "left_rows": 100,
        "right_rows": 20,
        "left_unique": False,
        "right_unique": True,
        "match_rate": 1.0,
        "kind": "many_to_one",
        "double_counts": False,
        "decision": "safe",
    }


def test_one_to_many_double_counts_and_is_unsafe(gv, school) -> None:
    b = join(gv, (school["students"][0], "student_id"), (school["marks"][0], "student_id")).json()
    assert (b["kind"], b["double_counts"], b["decision"]) == ("one_to_many", True, "unsafe")
    assert b["match_rate"] == 1.0  # a perfect match rate never makes a double-counting join safe


def test_many_to_many_is_unsafe(gv, school) -> None:
    b = join(gv, (school["attendance"][0], "student_id"), (school["marks"][0], "student_id")).json()
    assert (b["kind"], b["double_counts"], b["decision"]) == ("many_to_many", True, "unsafe")


def test_one_to_one_is_safe(gv, school) -> None:
    s = school["students"][0]
    b = join(gv, (s, "student_id"), (s, "student_id")).json()
    assert (b["kind"], b["decision"]) == ("one_to_one", "safe")


def test_low_match_rate_is_unsafe_even_without_double_counting(gv, make_dataset) -> None:
    left, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"K": str(i)} for i in range(1, 101)],
        [col("K", "student_id", "integer", pid=True)],
    )
    right, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"K": str(i)} for i in range(1, 95)],
        [col("K", "student_id", "integer", pid=True)],
    )
    b = join(gv, (left, "student_id"), (right, "student_id")).json()
    assert b["match_rate"] == 0.94 and b["double_counts"] is False and b["decision"] == "unsafe"
    right95, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"K": str(i)} for i in range(1, 96)],
        [col("K", "student_id", "integer", pid=True)],
    )
    b = join(gv, (left, "student_id"), (right95, "student_id")).json()
    assert b["match_rate"] == 0.95 and b["decision"] == "safe"  # exactly 95% is enough


def test_empty_values_never_match_and_are_not_counted_as_duplicates(gv, make_dataset) -> None:
    rows = [{"Id": "a", "K": "1"}, {"Id": "b", "K": ""}, {"Id": "c", "K": ""}, {"Id": "d", "K": "2"}]
    left, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        rows,
        [col("Id", "student_name", pid=True), col("K", "student_id", empty=True)],
    )
    right, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"K": "1"}, {"K": "2"}, {"K": "3"}],
        [col("K", "student_id", pid=True)],
    )
    b = join(gv, (left, "student_id"), (right, "student_id")).json()
    # Two empties repeat, but empties are not values: the left side is still unique, and the rate is
    # over the two rows that have a value.
    assert (b["left_rows"], b["left_unique"], b["match_rate"], b["decision"]) == (4, True, 1.0, "safe")


def test_text_ids_compare_as_text(gv, make_dataset) -> None:
    padded, _ = built_dataset(gv, make_dataset, GV, [{"K": "000123"}], [col("K", "student_id", pid=True)])
    plain, _ = built_dataset(gv, make_dataset, GV, [{"K": "123"}], [col("K", "student_id", pid=True)])
    b = join(gv, (padded, "student_id"), (plain, "student_id")).json()
    assert b["match_rate"] == 0.0 and b["decision"] == "unsafe"


def test_decision_ignores_names(gv, make_dataset) -> None:
    """Columns called `student_id` that are really categories are judged by their values."""
    left, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"I": str(i), "K": "x"} for i in range(10)],
        [col("I", "subject", pid=True), col("K", "student_id")],
    )
    right, _ = built_dataset(
        gv,
        make_dataset,
        GV,
        [{"I": str(i), "K": "x"} for i in range(10)],
        [col("I", "subject", pid=True), col("K", "student_id")],
    )
    b = join(gv, (left, "student_id"), (right, "student_id")).json()
    assert (b["kind"], b["double_counts"], b["decision"]) == ("many_to_many", True, "unsafe")


def test_errors(gv, school, make_dataset) -> None:
    st, sv = school["students"]
    # a column the version does not have
    r = join(gv, (st, "marks"), (st, "student_id"))
    assert r.status_code == 422 and r.json()["type"].endswith("unknown_column")
    # different types
    ints, _ = built_dataset(gv, make_dataset, GV, [{"K": "1"}], [col("K", "student_id", "integer", pid=True)])
    r = join(gv, (st, "student_id"), (ints, "student_id"))
    assert r.status_code == 422 and r.json()["type"].endswith("type_mismatch")
    # no completed build, explicit and default
    ds = make_dataset(GV, [{"K": "1"}])
    v = gv.suggest(ds, [col("K", "student_id", pid=True)])["version"]
    for left in [(ds, "student_id", v), (ds, "student_id")]:
        r = join(gv, left, (st, "student_id"))
        assert r.status_code == 409 and r.json()["type"].endswith("not_built"), r.text
    # unknown dataset / version
    assert join(gv, ("no_such", "student_id"), (st, "student_id")).status_code == 404
    assert join(gv, (st, "student_id", 99), (st, "student_id")).status_code == 404
    # malformed bodies
    assert (
        gv.post("/joins/check", {"left": {"dataset": st, "column": "bogus"}, "right": {}}).status_code == 422
    )
    assert gv.post("/joins/check", {}).status_code == 422


def test_without_a_version_the_highest_completed_build_is_used(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"K": f"{i}", "M": str(i)} for i in range(1, 11)])
    base = [col("K", "student_id", "integer", pid=True), col("M", "marks", "integer")]
    v1 = gv.suggest(ds, base)["version"]
    v2 = gv.suggest(ds, [base[0], col("M", "marks", "decimal")])["version"]
    build(gv, ds, v1)
    # v2 is not built, so the default is still v1: a decimal 'marks' column does not exist yet there
    other, _ = built_dataset(gv, make_dataset, GV, [{"M": "1.5"}], [col("M", "marks", "decimal", pid=True)])
    assert join(gv, (ds, "marks"), (other, "marks")).status_code == 422  # integer vs decimal
    build(gv, ds, v2)
    assert join(gv, (ds, "marks"), (other, "marks")).status_code == 200  # now v2 (decimal) is the default
    assert join(gv, (ds, "marks", v1), (other, "marks")).status_code == 422  # explicit v1 is integer


def test_another_tenant_cannot_join_your_datasets(gv, sr, school, make_dataset) -> None:
    st, _ = school["students"]
    mine, _ = built_dataset(sr, make_dataset, SR, [{"K": "1"}], [col("K", "student_id", pid=True)])
    for left, right in [
        ((st, "student_id"), (mine, "student_id")),
        ((mine, "student_id"), (st, "student_id")),
    ]:
        r = join(sr, left, right)
        assert r.status_code == 404, r.text
        assert r.headers["content-type"].startswith("application/problem+json")
