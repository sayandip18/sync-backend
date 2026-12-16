from __future__ import annotations

import pytest

from app.domain.identifiers import InvalidIdentifier, validate_dataset, validate_source_name
from app.domain.models import Column, UnknownOverrideColumn, apply_overrides, validate_columns


def col(name: str = "Roll_No", meaning: str = "student_id", type_: str = "text", **kw) -> Column:
    kw.setdefault("can_be_empty", False)
    kw.setdefault("part_of_id", False)
    return Column(name, meaning, type_, **kw)


@pytest.mark.parametrize("name", ["a", "attendance", "exam_marks", "a1_b2", "a" * 63])
def test_dataset_ok(name: str) -> None:
    assert validate_dataset(name) == name


@pytest.mark.parametrize(
    "name",
    ["", "A", "1a", "_a", "a-b", "a b", "a" * 64, "attendance\n", "x; DROP TABLE raw_records", "é"],
)
def test_dataset_rejected(name: str) -> None:
    with pytest.raises(InvalidIdentifier):
        validate_dataset(name)


@pytest.mark.parametrize(
    "name",
    [
        "Present?",
        "Admission No",
        "marks; DROP TABLE raw_records",
        "a'b",
        'a"b',
        "back\\slash",
        "日本語",
        "x" * 200,
        " ",
        "\n",
    ],
)
def test_source_name_any_characters_are_data(name: str) -> None:
    assert validate_source_name(name) == name


@pytest.mark.parametrize("name", ["", "x" * 201])
def test_source_name_length_only(name: str) -> None:
    with pytest.raises(InvalidIdentifier):
        validate_source_name(name)


def test_valid_suggestion_has_no_errors() -> None:
    assert validate_columns([col(), col("Name", "student_name")]) == []


def test_validation_messages() -> None:
    errs = validate_columns(
        [
            col("A", "bogus"),
            col("B", "marks", "float"),
            col("C", "exam", "date"),
            col("C", "exam_date", "date", format="YYYY-MM-DD"),
            col("D", "marks", confidence=1.5),
        ]
    )
    text = " | ".join(errs)
    assert "unknown meaning 'bogus'" in text
    assert "unknown type 'float'" in text
    assert "date column needs a format" in text
    assert "'C' appears more than once" in text
    assert "meaning 'marks' is used by more than one column" in text
    assert "confidence" in text


def test_date_with_unknown_format_is_invalid() -> None:
    assert validate_columns([col("D", "date", "date", format="YY/MM/DD")])


def test_empty_columns_invalid() -> None:
    assert validate_columns([])


def test_non_date_format_is_ignored() -> None:
    assert validate_columns([col(format="whatever")]) == []


def test_overrides_merge_only_given_fields() -> None:
    cols = [col("Marks", "marks", "integer", can_be_empty=False), col("Roll_No")]
    out = apply_overrides(cols, [{"source_name": "Marks", "empty_values": ["AB"], "type": None}])
    assert out[0].empty_values == ("AB",)
    assert out[0].type == "integer"  # None means "not given"
    assert out[1] == cols[1]
    assert cols[0].empty_values == ()  # the original is untouched


def test_override_can_set_false_values() -> None:
    cols = [col("X", can_be_empty=True, part_of_id=True)]
    out = apply_overrides(cols, [{"source_name": "X", "can_be_empty": False, "part_of_id": False}])
    assert out[0].can_be_empty is False and out[0].part_of_id is False


def test_override_unknown_column() -> None:
    with pytest.raises(UnknownOverrideColumn):
        apply_overrides([col()], [{"source_name": "Nope", "type": "text"}])


def test_column_dict_roundtrip() -> None:
    c = col("Marks", "marks", "integer", empty_values=("AB",), confidence=0.9)
    assert Column.from_dict(c.to_dict()) == c
