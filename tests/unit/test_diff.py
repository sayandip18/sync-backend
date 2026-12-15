from __future__ import annotations

import pytest

from app.domain.diff import design_hash, diff
from app.domain.models import Column


def col(name: str, meaning: str, type_: str = "text", **kw) -> Column:
    kw.setdefault("can_be_empty", True)
    kw.setdefault("part_of_id", False)
    return Column(name, meaning, type_, **kw)


A = col("Roll_No", "student_id", can_be_empty=False, part_of_id=True)
B = col("Marks", "marks", "integer")
C = col("Subject", "subject", can_be_empty=False)


def test_first_version() -> None:
    ch = diff(None, [A, B])
    assert ch.change_type == "first_version" and not ch.needs_person


def test_identical_is_no_change() -> None:
    ch = diff([A, B], [B, A])  # column order is irrelevant
    assert ch.change_type is None and not ch.needs_person


def test_confidence_only_is_no_change() -> None:
    assert diff([A, B], [A, col("Marks", "marks", "integer", confidence=0.2)]).change_type is None
    assert design_hash([A, B]) == design_hash([A, col("Marks", "marks", "integer", confidence=0.1)])


def test_empty_values_order_and_duplicates_do_not_matter() -> None:
    x = col("M", "marks", "integer", empty_values=("AB", "NA"))
    y = col("M", "marks", "integer", empty_values=("NA", "AB", "AB"))
    assert design_hash([x]) == design_hash([y])


def test_format_on_non_date_is_ignored() -> None:
    assert design_hash([col("N", "student_name", format="x")]) == design_hash(
        [col("N", "student_name")]
    )


def test_hash_differs_on_any_real_change() -> None:
    base = design_hash([A, B])
    assert base != design_hash([A, col("Marks", "marks", "decimal")])
    assert base != design_hash([A, col("Marks", "marks", "integer", empty_values=("AB",))])
    assert base != design_hash([A, col("Marks", "marks", "integer", can_be_empty=False)])


def test_column_added() -> None:
    ch = diff([A], [A, B])
    assert ch.change_type == "column_added" and ch.added == ("Marks",) and not ch.needs_person


def test_added_id_column_needs_person() -> None:
    ch = diff([A], [A, col("Section", "section", part_of_id=True)])
    assert ch.change_type == "column_added" and ch.needs_person


def test_column_removed_optional_is_fine() -> None:
    ch = diff([A, B], [A])
    assert ch.change_type == "column_removed" and not ch.needs_person


def test_removing_a_required_column_needs_person() -> None:
    ch = diff([A, C], [A])
    assert ch.change_type == "column_removed" and ch.needs_person
    assert "not allowed to be empty" in ch.reasons[0]


def test_rename_keeps_id() -> None:
    renamed = col("Admission No", "student_id", can_be_empty=False, part_of_id=True)
    ch = diff([A, B], [renamed, B])
    assert ch.change_type == "column_renamed" and ch.renamed == ("Roll_No", "Admission No")
    assert not ch.needs_person  # renaming an ID column keeps the ID unchanged; not a "removal"


def test_rename_requires_same_meaning_and_type() -> None:
    assert diff([B], [col("Score", "marks", "decimal")]).change_type == "other"
    assert diff([B], [col("Score", "max_marks", "integer")]).change_type == "other"


def test_rename_plus_other_change_is_other() -> None:
    assert (
        diff(
            [A, B],
            [
                col("Admission No", "student_id", can_be_empty=False, part_of_id=True),
                col("Marks", "marks", "decimal"),
            ],
        ).change_type
        == "other"
    )


def test_type_widened_integer_to_decimal() -> None:
    ch = diff([A, B], [A, col("Marks", "marks", "decimal")])
    assert ch.change_type == "type_widened" and not ch.needs_person


@pytest.mark.parametrize(
    ("old", "new"),
    [("decimal", "integer"), ("text", "integer"), ("integer", "text"), ("integer", "boolean")],
)
def test_other_type_changes_are_other(old: str, new: str) -> None:
    ch = diff([col("M", "marks", old)], [col("M", "marks", new)])
    assert ch.change_type == "other" and ch.needs_person


def test_widening_plus_another_field_change_is_other() -> None:
    ch = diff([B], [col("Marks", "marks", "decimal", empty_values=("AB",))])
    assert ch.change_type == "other"


@pytest.mark.parametrize(
    "new",
    [
        col("Marks", "marks", "integer", can_be_empty=False),
        col("Marks", "marks", "integer", empty_values=("AB",)),
        col("Marks", "max_marks", "integer"),
    ],
)
def test_any_other_field_change_is_other_and_needs_person(new: Column) -> None:
    ch = diff([B], [new])
    assert ch.change_type == "other" and ch.needs_person and ch.changed == ("Marks",)


def test_changing_the_id_set_needs_person() -> None:
    ch = diff([A, C], [A, col("Subject", "subject", can_be_empty=False, part_of_id=True)])
    assert ch.change_type == "other" and ch.needs_person
    assert any("ID" in r for r in ch.reasons)


def test_add_and_remove_that_is_not_a_rename_is_other() -> None:
    assert diff([A, B], [A, col("Remarks", "remarks")]).change_type == "other"


def test_added_plus_changed_is_other() -> None:
    assert (
        diff([A, B], [A, col("Marks", "marks", "decimal"), col("R", "remarks")]).change_type
        == "other"
    )
