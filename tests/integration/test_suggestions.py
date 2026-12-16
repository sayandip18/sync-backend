"""POST /suggestions, GET, approve and versions, against real PostgreSQL with small fixtures that
reproduce the traps in the seed data (DESIGN 3)."""

from __future__ import annotations

import pytest

from tests.support import GV, check, col


def marks_rows(n: int = 1000, bad: int = 8) -> list[dict]:
    return [
        {
            "Roll_No": f"{i:06d}",
            "Subject": "Maths",
            "Exam": "T1",
            "Marks": "AB" if i <= bad else "70",
        }
        for i in range(1, n + 1)
    ]


def test_ab_marks_need_review_and_name_the_column(gv, make_dataset) -> None:
    ds = make_dataset(GV, marks_rows())
    res = gv.suggest(
        ds,
        [
            col("Roll_No", "student_id", pid=True),
            col("Subject", "subject", pid=True),
            col("Exam", "exam", pid=True),
            col("Marks", "marks", "integer"),
        ],
    )
    assert res["decision"] == "needs_review" and res["version"] is None
    cast = check(res, "type_cast", "Marks")
    assert (cast["checked"], cast["failed"], cast["passed"]) == (1000, 8, False)
    assert cast["failure_rate"] == pytest.approx(0.008)
    assert cast["sample_rows"][0] == {"source_file": "test.csv", "source_row": 1}
    assert check(res, "type_cast", "Roll_No") is None  # text has no cast check
    failing = {(c["check"], c["column"]) for c in res["checks"] if not c["passed"]}
    assert (
        failing == {("type_cast", "Marks"), ("not_empty", "Marks")}
        or failing == {("type_cast", "Marks")}
        or ("type_cast", "Marks") in failing
    )


def test_declaring_ab_as_empty_then_approving_saves_a_version(gv, make_dataset) -> None:
    ds = make_dataset(GV, marks_rows())
    cols = [
        col("Roll_No", "student_id", pid=True),
        col("Subject", "subject", pid=True),
        col("Exam", "exam", pid=True),
        col("Marks", "marks", "integer"),
    ]
    res = gv.suggest(ds, cols)
    done = gv.approve(
        res["suggestion_id"],
        [{"source_name": "Marks", "empty_values": ["AB"], "can_be_empty": True}],
    )
    assert done["decision"] == "approved" and done["version"] == 1
    assert done["change_type"] == "first_version"
    assert check(done, "type_cast", "Marks")["checked"] == 992
    again = gv.get(f"/suggestions/{res['suggestion_id']}").json()
    assert again["decision"] == "approved" and again["version"] == 1
    detail = gv.get(f"/datasets/{ds}/versions/1").json()
    marks = next(c for c in detail["columns"] if c["source_name"] == "Marks")
    assert marks["empty_values"] == ["AB"] and marks["can_be_empty"] is True
    assert marks["confidence"] == 0.9  # stored and returned, never used


def test_leading_zero_id_as_number_is_never_auto_approved(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Roll_No": f"{i:06d}"} for i in range(1, 30)])
    res = gv.suggest(ds, [col("Roll_No", "student_id", "integer", pid=True)])
    assert res["decision"] == "needs_review"
    z = check(res, "leading_zeros", "Roll_No")
    assert (z["checked"], z["failed"], z["passed"]) == (29, 29, False)
    # A person may accept the flag: the data checks still pass.
    done = gv.approve(res["suggestion_id"])
    assert done["decision"] == "approved" and done["version"] == 1


def test_high_confidence_does_not_skip_a_check(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Roll_No": f"{i:06d}"} for i in range(1, 5)])
    c = col("Roll_No", "student_id", "integer", pid=True, confidence=1.0)
    assert gv.suggest(ds, [c])["decision"] == "needs_review"


def test_approve_refuses_while_a_data_check_fails(gv, make_dataset) -> None:
    rows = [{"Roll_No": "000001", "Name": "A"}, {"Roll_No": "000001", "Name": "B"}]
    ds = make_dataset(GV, rows)
    res = gv.suggest(ds, [col("Roll_No", "student_id", pid=True), col("Name", "student_name")])
    assert res["decision"] == "needs_review"
    out = gv.approve(res["suggestion_id"], [{"source_name": "Name", "type": "text"}], expect=409)
    assert out["type"].endswith("checks_failed")
    assert out["result"]["decision"] == "needs_review"
    assert check(out["result"], "id_unique")["failed"] == 1
    assert gv.get(f"/datasets/{ds}/versions").json()["versions"] == []  # nothing saved
    # Fixing the ID makes the same suggestion approvable.
    ok = gv.approve(res["suggestion_id"], [{"source_name": "Name", "part_of_id": True}])
    assert ok["version"] == 1


def test_duplicate_student_reports_one_failed_row_and_its_sample(gv, make_dataset) -> None:
    rows = [("s.xlsx", i + 2, {"Roll_No": f"{i:06d}"}) for i in range(1, 20)]
    rows.append(("s.xlsx", 21, {"Roll_No": "000005"}))
    ds = make_dataset(GV, rows)
    res = gv.suggest(ds, [col("Roll_No", "student_id", pid=True)])
    u = check(res, "id_unique")
    assert (u["checked"], u["failed"]) == (20, 1)
    assert u["sample_rows"] == [{"source_file": "s.xlsx", "source_row": 21}]


def test_approving_twice_or_a_rejected_one_is_409(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"A": "1", "B": "x"}])
    res = gv.suggest(ds, [col("A", "student_id", pid=True), col("B", "student_name", pid=True)])
    assert res["decision"] == "approved"
    out = gv.approve(res["suggestion_id"], expect=409)
    assert out["type"].endswith("already_approved")
    rej = gv.suggest(ds, [col("Nope", "other", empty=True), col("A", "student_id", pid=True)])
    assert rej["decision"] == "rejected"
    assert check(rej, "column_exists", "Nope")["passed"] is False
    assert gv.approve(rej["suggestion_id"], expect=409)["type"].endswith("not_approvable")


def test_override_of_unknown_column_is_422(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"A": "007"}])
    res = gv.suggest(ds, [col("A", "student_id", "integer", pid=True)])
    out = gv.approve(res["suggestion_id"], [{"source_name": "Zzz", "type": "text"}], expect=422)
    assert out["type"].endswith("invalid_override")


def test_same_design_twice_makes_one_version(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"A": "1"}, {"A": "2"}])
    cols = [col("A", "student_id", pid=True)]
    a, b = gv.suggest(ds, cols), gv.suggest(ds, cols)
    assert a["decision"] == b["decision"] == "approved"
    assert a["version"] == b["version"] == 1
    assert a["change_type"] == "first_version" and b["change_type"] is None
    assert len(gv.get(f"/datasets/{ds}/versions").json()["versions"]) == 1
    # Confidence alone is not a change.
    c = gv.suggest(ds, [col("A", "student_id", pid=True, confidence=0.1)])
    assert c["version"] == 1 and c["change_type"] is None


def test_version_change_types(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}", "Marks": str(i), "House": "Red"} for i in range(1, 21)])
    base = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer")]
    v1 = gv.suggest(ds, base)
    assert v1["decision"] == "approved" and v1["change_type"] == "first_version"
    house = col("House", "house", empty=True)
    v2 = gv.suggest(ds, [*base, house])
    assert (v2["decision"], v2["change_type"], v2["version"]) == ("approved", "column_added", 2)
    wide = [base[0], col("Marks", "marks", "decimal"), house]
    v3 = gv.suggest(ds, wide)
    assert (v3["decision"], v3["change_type"]) == ("approved", "type_widened")
    listed = gv.get(f"/datasets/{ds}/versions").json()["versions"]
    assert [v["change_type"] for v in listed] == ["first_version", "column_added", "type_widened"]
    # A change that is not a simple kind needs a person, and is not saved automatically.
    other = gv.suggest(ds, [base[0], col("Marks", "marks", "text"), house])
    assert other["decision"] == "needs_review" and other["change_type"] == "other"
    assert other["version"] is None
    assert len(gv.get(f"/datasets/{ds}/versions").json()["versions"]) == 3
    # Going back to an older design is a new version (only the latest is compared).
    back = gv.suggest(ds, base)  # decimal -> integer and House dropped: not a simple change
    assert (back["decision"], back["change_type"]) == ("needs_review", "other")
    assert gv.approve(back["suggestion_id"])["version"] == 4


def test_removing_a_required_column_needs_a_person_who_can_approve(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}", "Name": "n"} for i in range(1, 6)])
    both = [col("Code", "student_id", pid=True), col("Name", "student_name")]
    assert gv.suggest(ds, both)["version"] == 1
    res = gv.suggest(ds, [both[0]])
    assert res["decision"] == "needs_review" and res["change_type"] == "column_removed"
    done = gv.approve(res["suggestion_id"])
    assert (done["decision"], done["version"], done["change_type"]) == (
        "approved",
        2,
        "column_removed",
    )


def test_renaming_the_id_column_keeps_the_id(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Roll_No": f"S{i}", "Admission No": f"S{i}"} for i in range(1, 6)])
    assert gv.suggest(ds, [col("Roll_No", "student_id", pid=True)])["version"] == 1
    res = gv.suggest(ds, [col("Admission No", "student_id", pid=True)])
    assert (res["decision"], res["change_type"]) == ("approved", "column_renamed")


def test_dataset_with_no_rows_is_404_and_does_not_leak_other_tenants(gv, sr, make_dataset) -> None:
    ds = make_dataset(GV, [{"A": "1"}])
    r = sr.post("/suggestions", {"dataset": ds, "columns": [col("A", "other")]})
    assert r.status_code == 404  # raw rows belong to green_valley only
    assert sr.get(f"/datasets/{ds}/versions").status_code == 404


def test_empty_version_list_for_dataset_with_rows(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"A": "1"}])
    r = gv.get(f"/datasets/{ds}/versions")
    assert r.status_code == 200 and r.json() == {"dataset": ds, "versions": []}


@pytest.mark.parametrize(
    "body",
    [
        {"dataset": "ds", "columns": []},
        {"dataset": "Bad-Name", "columns": [col("A", "other")]},
        {"dataset": "ds", "columns": [col("A", "bogus")]},
        {"dataset": "ds", "columns": [col("A", "other", "number")]},
        {"dataset": "ds", "columns": [col("A", "date", "date")]},  # no format
        {"dataset": "ds", "columns": [col("A", "date", "date", format="YY-MM")]},
        {"dataset": "ds", "columns": [col("A", "other"), col("A", "marks")]},  # same source_name
        {"dataset": "ds", "columns": [col("A", "other"), col("B", "other")]},  # same meaning
        {"dataset": "ds", "columns": [col("", "other")]},
        {"dataset": "ds", "columns": [col("x" * 201, "other")]},
        {"dataset": "ds", "columns": [col("A", "other", confidence=2)]},
        {"dataset": "ds", "columns": [{**col("A", "other"), "can_be_empty": "yes"}]},
        {"dataset": "ds", "columns": [{"source_name": "A", "meaning": "other", "type": "text"}]},
        {"dataset": "ds", "tenant_id": "sunrise", "columns": [col("A", "other")]},
        {"columns": [col("A", "other")]},
    ],
)
def test_malformed_suggestions_are_422_problem_json(gv, body) -> None:
    r = gv.post("/suggestions", body)
    assert r.status_code == 422, r.text
    assert r.headers["content-type"].startswith("application/problem+json")
    assert {"type", "title", "status", "detail", "request_id"} <= r.json().keys()


def test_any_characters_in_a_source_name_are_data(gv, make_dataset) -> None:
    names = [
        "marks; DROP TABLE raw_records",
        'a"b',
        "it's",
        "back\\slash",
        "日本語",
        "x" * 200,
        "Present?",
    ]
    rows = [{n: str(i) for n in names} for i in range(1, 6)]
    ds = make_dataset(GV, rows)
    meanings = ["marks", "subject", "exam", "remarks", "room", "house", "class"]
    cols = [col(n, m, "integer", empty=True) for n, m in zip(names, meanings, strict=True)]
    cols[0] = col(names[0], "student_id", "integer", pid=True)
    res = gv.suggest(ds, cols)
    assert res["decision"] == "approved", res
    assert check(res, "type_cast", names[0])["checked"] == 5
    # raw_records is still there.
    assert gv.suggest(ds, cols)["version"] == 1


def test_unknown_suggestion_id_is_404(gv) -> None:
    assert gv.get("/suggestions/not-a-uuid").status_code == 404
    assert gv.get("/suggestions/00000000-0000-0000-0000-000000000000").status_code == 404
    assert gv.post("/suggestions/00000000-0000-0000-0000-000000000000/approve", {}).status_code == 404


def test_term2_style_id_change_to_a_non_unique_id_needs_review_and_cannot_be_approved(
    gv, make_dataset
) -> None:
    rows = [{"Adm": f"A{i % 5}", "Day": str(i // 5), "P": "Y"} for i in range(50)]
    ds = make_dataset(GV, rows)
    v1 = [
        col("Adm", "student_id", pid=True),
        col("Day", "marks", "integer", pid=True),
        col("P", "attendance_status", "boolean"),
    ]
    assert gv.suggest(ds, v1)["version"] == 1
    v2 = [col("Adm", "student_id", pid=True), col("Day", "marks", "integer"), v1[2]]
    res = gv.suggest(ds, v2)
    assert (res["decision"], res["change_type"]) == ("needs_review", "other")
    assert check(res, "id_unique")["failed"] == 45
    out = gv.approve(res["suggestion_id"], expect=409)
    assert out["type"].endswith("checks_failed")
    # Putting the ID back is allowed: same design as version 1, so no new version.
    fixed = gv.approve(res["suggestion_id"], [{"source_name": "Day", "part_of_id": True}])
    assert fixed["version"] == 1 and fixed["change_type"] is None
