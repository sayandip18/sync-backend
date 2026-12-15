"""Rules end to end without a database: rows -> profile -> checks -> decision.

The fixtures mirror the traps in the seed data (DESIGN section 3).
"""

from __future__ import annotations

import pytest

from app.domain import checks as ck
from app.domain.checks import decide, evaluate
from app.domain.models import Column
from app.domain.profile import RawRow, build_profile


def col(name: str, meaning: str, type_: str = "text", **kw) -> Column:
    kw.setdefault("can_be_empty", False)
    kw.setdefault("part_of_id", False)
    return Column(name, meaning, type_, **kw)


def rows(data: list[dict[str, str]], f: str = "f.csv") -> list[RawRow]:
    return [RawRow(f, i + 1, d) for i, d in enumerate(data)]


def run(
    cols: list[Column],
    data: list[dict[str, str]],
    needs_person: bool = False,
    with_id: bool = False,
):
    """with_id adds a unique ID column, so a design that is otherwise fine can reach `approved`."""
    if with_id:
        cols = [*cols, col("Id", "student_id", part_of_id=True)]
        data = [{**d, "Id": str(i)} for i, d in enumerate(data)]
    res = evaluate(cols, build_profile(rows(data), cols))
    return res, decide(res, needs_person)


def get(res: list[ck.CheckResult], check: str, column: str | None = None) -> ck.CheckResult:
    (r,) = [x for x in res if x.check == check and x.column == column]
    return r


# -- type_cast (R1) ---------------------------------------------------------------------------


def marks_data(bad: int, total: int, marker: str = "AB") -> list[dict[str, str]]:
    return [{"Marks": marker if i < bad else "70"} for i in range(total)]


def test_type_cast_passes_at_exactly_one_in_a_thousand() -> None:
    res, d = run([col("Marks", "marks", "integer")], marks_data(1, 1000), with_id=True)
    r = get(res, "type_cast", "Marks")
    assert (r.checked, r.failed, r.passed) == (1000, 1, True) and d == "approved"


def test_type_cast_fails_just_over() -> None:
    res, d = run([col("Marks", "marks", "integer")], marks_data(2, 1000))
    r = get(res, "type_cast", "Marks")
    assert not r.passed and r.failure_rate == 0.002 and d == "needs_review"


def test_ab_marks_need_review_then_pass_when_declared_empty() -> None:
    data = marks_data(8, 1000)  # 0.8%, like Green Valley
    _, d = run([col("Marks", "marks", "integer")], data)
    assert d == "needs_review"
    res, d2 = run(
        [col("Marks", "marks", "integer", empty_values=("AB",), can_be_empty=True)],
        data,
        with_id=True,
    )
    r = get(res, "type_cast", "Marks")
    assert r.checked == 992 and r.failed == 0 and d2 == "approved"  # markers leave the denominator


def test_failures_are_recorded_with_value_and_row() -> None:
    res, _ = run(
        [col("Marks", "marks", "integer")], [{"Marks": "1"}, {"Marks": "x"}, {"Marks": "y"}]
    )
    r = get(res, "type_cast", "Marks")
    assert [(v.ref.source_row, v.value) for v in r.failing_values] == [(2, "x"), (3, "y")]
    assert [s.source_row for s in r.sample_rows] == [2, 3]
    assert r.to_stored()["failing_values"][0] == {
        "source_file": "f.csv",
        "source_row": 2,
        "value": "x",
    }
    assert "failing_values" not in r.to_api()


def test_samples_are_capped_at_ten_lowest_first() -> None:
    res, _ = run([col("M", "marks", "integer")], [{"M": "x"}] * 25)
    assert [s.source_row for s in get(res, "type_cast", "M").sample_rows] == list(range(1, 11))


def test_text_columns_get_no_type_cast() -> None:
    res, _ = run([col("N", "student_name")], [{"N": "x"}])
    assert [r.check for r in res] == ["column_exists", "not_empty", "id_present"]


# -- leading zeros (R2) -----------------------------------------------------------------------


def test_leading_zero_id_typed_as_number_is_never_auto_approved() -> None:
    cols = [col("Roll_No", "student_id", "integer", part_of_id=True)]
    res, d = run(cols, [{"Roll_No": "000001"}, {"Roll_No": "000002"}])
    r = get(res, "leading_zeros", "Roll_No")
    assert (r.checked, r.failed, r.passed) == (2, 2, False) and d == "needs_review"
    assert get(res, "type_cast", "Roll_No").passed  # it converts fine; that is exactly the danger


def test_leading_zero_id_typed_as_text_passes() -> None:
    cols = [col("Roll_No", "student_id", "text", part_of_id=True)]
    res, d = run(cols, [{"Roll_No": "000001"}, {"Roll_No": "000002"}])
    assert d == "approved" and not [r for r in res if r.check == "leading_zeros"]


def test_zero_and_fractions_are_not_leading_zeros() -> None:
    res, _ = run([col("M", "marks", "decimal")], [{"M": "0"}, {"M": "0.5"}, {"M": "10"}])
    assert get(res, "leading_zeros", "M").failed == 0


def test_leading_zero_check_applies_even_to_a_high_confidence_suggestion() -> None:
    c = Column("Roll_No", "student_id", "integer", False, True, confidence=1.0)
    _, d = run([c], [{"Roll_No": "007"}])
    assert d == "needs_review"


# -- dates (R3) -------------------------------------------------------------------------------


def test_mixed_date_formats_pass_under_threshold_and_report_numbers() -> None:
    data = [{"Date": "15/08/2025"}] * 1999 + [{"Date": "2025-08-15"}]  # 1 in 2000 = 0.05%
    cols = [col("Date", "date", "date", format="DD/MM/YYYY")]
    res, d = run(cols, data, with_id=True)
    r = get(res, "type_cast", "Date")
    assert (r.checked, r.failed, r.passed) == (2000, 1, True) and d == "approved"
    assert r.failing_values[0].value == "2025-08-15"


def test_date_ambiguous_when_every_value_is_swappable() -> None:
    cols = [col("Exam_Date", "exam_date", "date", format="DD/MM/YYYY")]
    res, d = run(cols, [{"Exam_Date": "05/07/2025"}, {"Exam_Date": "01/02/2025"}])
    r = get(res, "date_ambiguous", "Exam_Date")
    assert (r.checked, r.failed, r.passed) == (2, 2, False) and d == "needs_review"


def test_date_not_ambiguous_when_one_value_proves_the_order() -> None:
    cols = [col("D", "date", "date", format="DD/MM/YYYY")]
    res, d = run(cols, [{"D": "05/07/2025"}, {"D": "21/07/2025"}], with_id=True)
    r = get(res, "date_ambiguous", "D")
    assert (r.checked, r.failed, r.passed) == (2, 1, True) and d == "approved"


def test_date_ambiguity_looks_only_at_converting_values() -> None:
    cols = [col("D", "date", "date", format="DD/MM/YYYY")]
    res, _ = run(cols, [{"D": "05/07/2025"}, {"D": "garbage"}])
    r = get(res, "date_ambiguous", "D")
    assert (r.checked, r.failed) == (1, 1)


def test_no_date_ambiguous_check_for_iso_or_mon_formats() -> None:
    for fmt, v in [("YYYY-MM-DD", "2025-01-02"), ("DD-Mon-YYYY", "02-Jan-2025")]:
        res, d = run([col("D", "date", "date", format=fmt)], [{"D": v}], with_id=True)
        assert not [r for r in res if r.check == "date_ambiguous"] and d == "approved"


def test_date_ambiguity_with_no_values_to_check_passes() -> None:
    res, _ = run([col("D", "date", "date", format="DD/MM/YYYY", can_be_empty=True)], [{"D": ""}])
    assert get(res, "date_ambiguous", "D").passed


def test_wrong_date_format_fails_type_cast() -> None:
    res, d = run([col("D", "date", "date", format="MM/DD/YYYY")], [{"D": "25/12/2025"}] * 5)
    assert not get(res, "type_cast", "D").passed and d == "needs_review"


# -- empties (R4) ------------------------------------------------------------------------------


def test_not_empty_counts_blanks_whitespace_missing_and_markers() -> None:
    cols = [col("Score", "marks", "integer", empty_values=("AB",))]
    res, d = run(cols, [{"Score": "7"}, {"Score": ""}, {"Score": "  "}, {}, {"Score": "AB"}])
    r = get(res, "not_empty", "Score")
    assert (r.checked, r.failed, r.passed) == (5, 4, False) and d == "needs_review"
    assert [s.source_row for s in r.sample_rows] == [2, 3, 4, 5]


def test_can_be_empty_makes_empties_fine_and_leaves_the_denominator() -> None:
    cols = [col("Score", "marks", "integer", can_be_empty=True)]
    res, d = run(cols, [{"Score": "7"}, {"Score": ""}, {"Score": "x"}])
    assert not [r for r in res if r.check == "not_empty"]
    assert get(res, "type_cast", "Score").checked == 2
    assert d == "needs_review"  # "x" is 1 of 2


def test_empty_values_are_not_conversion_failures() -> None:
    res, _ = run([col("S", "marks", "integer", can_be_empty=True)], [{"S": ""}] * 5)
    r = get(res, "type_cast", "S")
    assert (r.checked, r.failed, r.failure_rate, r.passed) == (0, 0, 0.0, True)


# -- ids (R5) ----------------------------------------------------------------------------------

EXAM = [
    {"Roll_No": "000001", "Subject": "Maths", "Exam": "T1"},
    {"Roll_No": "000001", "Subject": "Maths", "Exam": "T2"},
    {"Roll_No": "000001", "Subject": "Science", "Exam": "T1"},
]


def test_roll_no_alone_repeats_but_the_composite_id_is_unique() -> None:
    base = [
        col("Roll_No", "student_id", part_of_id=True),
        col("Subject", "subject"),
        col("Exam", "exam"),
    ]
    res, d = run(base, EXAM)
    r = get(res, "id_unique")
    assert (r.checked, r.failed, r.passed) == (3, 2, False) and d == "needs_review"
    assert [s.source_row for s in r.sample_rows] == [2, 3]

    full = [
        col("Roll_No", "student_id", part_of_id=True),
        col("Subject", "subject", part_of_id=True),
        col("Exam", "exam", part_of_id=True),
    ]
    res, d = run(full, EXAM)
    assert get(res, "id_unique").passed and d == "approved"


def test_duplicate_student_reports_one_failed_row() -> None:
    data = [{"Roll_No": "000416"}, {"Roll_No": "000417"}, {"Roll_No": "000417"}]
    res, _ = run([col("Roll_No", "student_id", part_of_id=True)], data)
    r = get(res, "id_unique")
    assert (r.checked, r.failed) == (3, 1) and r.failing_values[0].value == "000417"


def test_id_missing_entirely() -> None:
    res, d = run([col("N", "student_name")], [{"N": "x"}])
    r = get(res, "id_present")
    assert (r.checked, r.failed, r.passed) == (1, 1, False) and d == "needs_review"
    assert not [x for x in res if x.check in ("id_not_empty", "id_unique")]


def test_empty_id_part_fails_not_empty_and_is_left_out_of_unique() -> None:
    cols = [col("A", "student_id", part_of_id=True, can_be_empty=True)]
    res, _ = run(cols, [{"A": "1"}, {"A": ""}, {"A": ""}, {"A": "1"}])
    assert (get(res, "id_not_empty").checked, get(res, "id_not_empty").failed) == (4, 2)
    u = get(res, "id_unique")
    assert (u.checked, u.failed) == (2, 1)


def test_id_column_marker_values_count_as_empty() -> None:
    cols = [col("A", "student_id", part_of_id=True, empty_values=("AB",))]
    res, _ = run(cols, [{"A": "AB"}, {"A": "1"}])
    assert get(res, "id_not_empty").failed == 1


# -- decision ----------------------------------------------------------------------------------


def test_column_checks_come_in_suggestion_order_then_table_checks() -> None:
    cols = [col("B", "marks", "integer", part_of_id=True), col("A", "student_name")]
    res, _ = run(cols, [{"A": "x", "B": "1"}])
    assert [(r.check, r.column) for r in res] == [
        ("column_exists", "B"),
        ("type_cast", "B"),
        ("leading_zeros", "B"),
        ("not_empty", "B"),
        ("column_exists", "A"),
        ("not_empty", "A"),
        ("id_present", None),
        ("id_not_empty", None),
        ("id_unique", None),
    ]


def test_missing_source_column_is_rejected() -> None:
    res, d = run(
        [col("Nope", "marks", "integer", can_be_empty=True), col("A", "student_name")], [{"A": "x"}]
    )
    assert not get(res, "column_exists", "Nope").passed and d == "rejected"


def test_rejected_wins_over_other_failures() -> None:
    _, d = run([col("Nope", "marks", "integer"), col("A", "student_name")], [{"A": ""}])
    assert d == "rejected"


def test_one_bad_column_is_needs_review_not_rejected_and_is_named() -> None:
    cols = [
        col("A", "student_name"),
        col("Marks", "marks", "integer"),
        col("Id", "student_id", part_of_id=True),
    ]
    data = [{"A": "x", "Marks": "AB", "Id": str(i)} for i in range(10)]
    res, d = run(cols, data)
    assert d == "needs_review" and ck.failing_columns(res) == ["Marks"]


def test_a_person_needed_change_forces_review_even_when_all_checks_pass() -> None:
    _, d = run(
        [col("A", "student_name"), col("I", "student_id", part_of_id=True)],
        [{"A": "x", "I": "1"}],
        needs_person=True,
    )
    assert d == "needs_review"


def test_data_checks_pass_helper_separates_data_from_judgement() -> None:
    cols = [col("Roll_No", "student_id", "integer", part_of_id=True)]
    res, _ = run(cols, [{"Roll_No": "001"}, {"Roll_No": "002"}])
    assert not get(res, "leading_zeros", "Roll_No").passed
    assert ck.data_checks_pass(res)  # a person may accept the flag
    res2, _ = run(cols, [{"Roll_No": "001"}, {"Roll_No": "001"}])
    assert not ck.data_checks_pass(res2)  # but never a failing data check


@pytest.mark.parametrize("variant", range(12))
def test_invariant_approved_implies_every_check_passed(variant: int) -> None:
    """Safety invariant: an automatic `approved` means nothing failed and nothing was flagged."""
    types = ["text", "integer", "decimal", "date", "boolean"]
    t = types[variant % 5]
    fmt = "DD/MM/YYYY" if t == "date" else None
    values = ["000123", "12", "5/7/2025", "05/07/2025", "Y", "", "AB", "1.5", "21/07/2025"]
    cols = [
        col("X", "marks", t, format=fmt, can_be_empty=bool(variant % 2)),
        col("Id", "student_id", part_of_id=True),
    ]
    data = [{"X": values[(variant + i) % len(values)], "Id": str(i)} for i in range(6)]
    res, d = run(cols, data)
    if d == "approved":
        assert all(r.passed for r in res)
    else:
        assert any(not r.passed for r in res)
