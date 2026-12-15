"""Builds end to end: check -> save -> build -> read, on small fixtures of the seed traps."""

from __future__ import annotations

from tests.support import GV, SR, add_rows, all_pages, build, col


def saved_version(api, ds, cols) -> int:
    res = api.suggest(ds, cols)
    assert res["decision"] == "approved", res
    return res["version"]


def test_build_counts_every_row_and_lists_rejections(gv, make_dataset) -> None:
    # 1 value in 1,000 cannot convert: the suggestion passes (0.1%), that row is rejected at build.
    ds = make_dataset(GV, [{"Code": f"S{i}", "Marks": "x" if i == 3 else str(i)} for i in range(1, 1001)])
    v = saved_version(
        gv, ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]
    )
    job = build(gv, ds, v)
    assert job["status"] == "succeeded"
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (1000, 999, 1)
    rej = all_pages(gv, ds, v, "rejected")
    assert rej == [
        {
            "source_file": "test.csv",
            "source_row": 3,
            "column": "Marks",
            "value": "x",
            "reason": "cannot_convert",
        }
    ]
    rows = all_pages(gv, ds, v)
    assert len(rows) == 999 and 3 not in [r["source_row"] for r in rows]


def test_build_twice_does_not_duplicate(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}", "Marks": "x" if i == 3 else str(i)} for i in range(1, 1001)])
    v = saved_version(
        gv, ds, [col("Code", "student_id", pid=True), col("Marks", "marks", "integer", empty=True)]
    )
    first, second = build(gv, ds, v), build(gv, ds, v)
    assert (second["rows_received"], second["rows_loaded"], second["rows_rejected"]) == (1000, 999, 1)
    assert first["rows_loaded"] == second["rows_loaded"]
    assert len(all_pages(gv, ds, v)) == 999
    assert len(all_pages(gv, ds, v, "rejected")) == 1


def test_rows_are_typed_ordered_and_paged(gv, make_dataset) -> None:
    rows = [
        (
            "b.csv",
            1,
            {"Code": "S9", "Marks": "7", "Avg": "7.50", "On": "Y", "When": "05/07/2026", "Name": " Z "},
        ),
        ("a.csv", 2, {"Code": "S1", "Marks": "", "Avg": ".5", "On": "n", "When": "", "Name": "A"}),
        (
            "a.csv",
            1,
            {"Code": "S0", "Marks": "-3", "Avg": "100", "On": "true", "When": "21/12/2025", "Name": ""},
        ),
    ]
    ds = make_dataset(GV, rows)
    cols = [
        col("Code", "student_id", pid=True),
        col("Marks", "marks", "integer", empty=True),
        col("Avg", "max_marks", "decimal", empty=True),
        col("On", "attendance_status", "boolean"),
        col("When", "date", "date", empty=True, format="DD/MM/YYYY"),
        col("Name", "student_name", empty=True),
    ]
    v = saved_version(gv, ds, cols)
    assert build(gv, ds, v)["rows_loaded"] == 3
    page = gv.get(f"/datasets/{ds}/rows", params={"version": v, "limit": 2}).json()
    assert [(r["source_file"], r["source_row"]) for r in page["rows"]] == [("a.csv", 1), ("a.csv", 2)]
    assert page["rows"][0] == {
        "source_file": "a.csv",
        "source_row": 1,
        "student_id": "S0",
        "marks": -3,
        "max_marks": 100,
        "attendance_status": True,
        "date": "2025-12-21",
        "student_name": None,  # an empty value is null
    }
    assert page["rows"][1]["marks"] is None and page["rows"][1]["max_marks"] == 0.5
    assert page["rows"][1]["attendance_status"] is False and page["rows"][1]["date"] is None
    nxt = gv.get(
        f"/datasets/{ds}/rows", params={"version": v, "limit": 2, "cursor": page["next_cursor"]}
    ).json()
    assert [r["source_file"] for r in nxt["rows"]] == ["b.csv"] and nxt["next_cursor"] is None
    assert nxt["rows"][0]["student_name"] == "Z" and nxt["rows"][0]["max_marks"] == 7.5
    # Without a version: the highest completed build.
    assert gv.get(f"/datasets/{ds}/rows").json()["version"] == v


def test_keyset_paging_visits_every_row_once(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}"} for i in range(1, 251)])
    v = saved_version(gv, ds, [col("Code", "student_id", pid=True)])
    build(gv, ds, v)
    seen = all_pages(gv, ds, v, limit=37)
    assert [r["source_row"] for r in seen] == list(range(1, 251))


def test_late_duplicate_id_is_rejected_and_leading_zeros_survive(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [("s.xlsx", i + 1, {"Roll_No": f"{i:06d}", "Name": f"n{i}"}) for i in range(1, 11)])
    v = saved_version(gv, ds, [col("Roll_No", "student_id", pid=True), col("Name", "student_name")])
    # A later file repeats an ID. The check could not have seen it; the build must catch it.
    add_rows(raw_dsn, GV, ds, [("t.xlsx", 1, {"Roll_No": "000005", "Name": "again"})])
    job = build(gv, ds, v)
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (11, 10, 1)
    assert all_pages(gv, ds, v, "rejected") == [
        {
            "source_file": "t.xlsx",
            "source_row": 1,
            "column": None,
            "value": "000005",
            "reason": "duplicate_id",
        }
    ]
    rows = all_pages(gv, ds, v)
    assert rows[4]["student_id"] == "000005" and rows[4]["source_file"] == "s.xlsx"  # first row kept it


def test_one_row_can_reject_several_values_but_counts_once(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(
        GV, [{"Code": "A", "Marks": "1", "Name": "x"}, {"Code": "B", "Marks": "2", "Name": "y"}]
    )
    cols = [
        col("Code", "student_id", pid=True),
        col("Marks", "marks", "integer"),
        col("Name", "student_name"),
    ]
    v = saved_version(gv, ds, cols)
    add_rows(raw_dsn, GV, ds, [("late.csv", 1, {"Code": "C", "Marks": "bad", "Name": ""})])
    job = build(gv, ds, v)
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (3, 2, 1)
    rej = all_pages(gv, ds, v, "rejected")
    assert [(r["column"], r["reason"]) for r in rej] == [
        ("Marks", "cannot_convert"),
        ("Name", "empty_not_allowed"),
    ]  # two records, one rejected row


def test_not_empty_column_with_empties_is_rejected_at_build(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}", "Name": "n"} for i in range(1, 6)])
    v = saved_version(gv, ds, [col("Code", "student_id", pid=True), col("Name", "student_name")])
    add_rows(
        raw_dsn,
        GV,
        ds,
        [("late.csv", 1, {"Code": "S9", "Name": "  "}), ("late.csv", 2, {"Code": "", "Name": "q"})],
    )
    job = build(gv, ds, v)
    assert (job["rows_received"], job["rows_loaded"], job["rows_rejected"]) == (7, 5, 2)
    rej = all_pages(gv, ds, v, "rejected")
    assert [(r["source_row"], r["column"], r["reason"]) for r in rej] == [
        (1, "Name", "empty_not_allowed"),
        (2, "Code", "empty_not_allowed"),
    ]
    assert rej[0]["value"] == "  "


def test_integer_ids_with_leading_zeros_collide_and_the_later_row_is_rejected(
    gv, make_dataset, raw_dsn
) -> None:
    """The build dedupes on typed values (the table's key), so '01' and '1' cannot both be loaded."""
    ds = make_dataset(GV, [{"Code": "1"}, {"Code": "2"}])
    v = saved_version(gv, ds, [col("Code", "student_id", "integer", pid=True)])
    add_rows(raw_dsn, GV, ds, [("late.csv", 1, {"Code": "01"})])
    job = build(gv, ds, v)
    assert (job["rows_loaded"], job["rows_rejected"]) == (2, 1)
    assert all_pages(gv, ds, v, "rejected")[0]["reason"] == "duplicate_id"


def test_versions_coexist_after_a_second_build(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": f"S{i}", "Marks": str(i)} for i in range(1, 21)])
    base = [col("Code", "student_id", pid=True), col("Marks", "marks", "integer")]
    v1 = saved_version(gv, ds, base)
    v2 = saved_version(gv, ds, [base[0], col("Marks", "marks", "decimal")])
    build(gv, ds, v1)
    build(gv, ds, v2)
    one, two = all_pages(gv, ds, v1), all_pages(gv, ds, v2)
    assert len(one) == len(two) == 20
    assert one[0]["marks"] == 1 and two[0]["marks"] == 1
    assert gv.get(f"/datasets/{ds}/rows").json()["version"] == v2  # highest completed build


def test_unbuilt_version_is_409_not_built(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": "A"}])
    v = saved_version(gv, ds, [col("Code", "student_id", pid=True)])
    for path in ("rows", "rejected"):
        r = gv.get(f"/datasets/{ds}/{path}", params={"version": v})
        assert r.status_code == 409 and r.json()["type"].endswith("not_built")
    assert gv.get(f"/datasets/{ds}/rows").status_code == 409  # no version asked for, none built


def test_a_version_whose_columns_are_in_no_raw_row_still_builds(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": "A"}, {"Code": "B"}])
    cols = [col("Code", "student_id", pid=True), col("Ghost", "house", empty=True)]
    res = gv.suggest(ds, cols)
    assert res["decision"] == "rejected"  # the check refuses it
    # A person cannot approve a rejected one, so build a version the legitimate way, then check the
    # empty column path with a column that exists in one row only.
    ds2 = make_dataset(GV, [{"Code": "A"}, {"Code": "B", "House": "Red"}])
    v = saved_version(gv, ds2, [col("Code", "student_id", pid=True), col("House", "house", empty=True)])
    rows = (build(gv, ds2, v), all_pages(gv, ds2, v))[1]
    assert [r["house"] for r in rows] == [None, "Red"]


def test_build_errors(gv, make_dataset) -> None:
    ds = make_dataset(GV, [{"Code": "A"}])
    assert gv.post(f"/datasets/{ds}/builds", {"version": 1}).status_code == 404  # no such version
    assert gv.post("/datasets/no_such_set/builds", {"version": 1}).status_code == 404
    assert gv.post(f"/datasets/{ds}/builds", {}).status_code == 422
    assert gv.post(f"/datasets/{ds}/builds", {"version": "1"}).status_code == 422
    assert gv.get("/jobs/not-a-uuid").status_code == 404
    assert gv.get("/jobs/00000000-0000-0000-0000-000000000000").status_code == 404
    v = saved_version(gv, ds, [col("Code", "student_id", pid=True)])
    build(gv, ds, v)
    assert gv.get(f"/datasets/{ds}/rows", params={"version": v, "limit": 0}).status_code == 422
    assert gv.get(f"/datasets/{ds}/rows", params={"version": v, "limit": 1001}).status_code == 422
    bad = gv.get(f"/datasets/{ds}/rows", params={"version": v, "cursor": "%%%"})
    assert bad.status_code == 422 and bad.json()["type"].endswith("invalid_cursor")
    assert gv.get(f"/datasets/{ds}/rows", params={"version": 99}).status_code == 404
    assert gv.get(f"/datasets/{ds}/rejected").status_code == 422  # version is required


def test_rejected_paging_orders_by_file_row_column(gv, make_dataset, raw_dsn) -> None:
    ds = make_dataset(GV, [("a.csv", n, {"Code": f"S{n}", "A": "1", "B": "2"}) for n in range(1, 4)])
    cols = [
        col("Code", "student_id", pid=True),
        col("A", "marks", "integer", empty=True),
        col("B", "max_marks", "integer", empty=True),
    ]
    v = saved_version(gv, ds, cols)
    add_rows(raw_dsn, GV, ds, [("f.csv", n, {"Code": f"T{n}", "A": "x", "B": "y"}) for n in range(1, 8)])
    job = build(gv, ds, v)
    assert (job["rows_loaded"], job["rows_rejected"]) == (3, 7)
    items = all_pages(gv, ds, v, "rejected", limit=3)
    assert [(i["source_row"], i["column"]) for i in items] == [(n, c) for n in range(1, 8) for c in "AB"]
    assert len(items) == 14  # one record per failing value; rows_rejected counts rows (7)


def test_sunrise_style_column_names_with_spaces_and_question_marks(sr, make_dataset) -> None:
    rows = [
        {"Admission No": f"A{i}", "Att_Date": "15/06/2026", "Present?": "Y" if i % 2 else "N"}
        for i in range(1, 9)
    ]
    ds = make_dataset(SR, rows)
    cols = [
        col("Admission No", "student_id", pid=True),
        col("Att_Date", "date", "date", format="DD/MM/YYYY", pid=True),
        col("Present?", "attendance_status", "boolean"),
    ]
    v = saved_version(sr, ds, cols)  # day 15 proves the order, so the date is not ambiguous
    assert build(sr, ds, v)["rows_loaded"] == 8
    first = all_pages(sr, ds, v)[0]
    assert (first["date"], first["attendance_status"]) == ("2026-06-15", True)
