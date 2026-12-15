from __future__ import annotations

import pytest

from app.domain import joins as j


@pytest.mark.parametrize(
    ("lu", "ru", "kind"),
    [
        (True, True, "one_to_one"),
        (False, True, "many_to_one"),
        (True, False, "one_to_many"),
        (False, False, "many_to_many"),
    ],
)
def test_kind(lu: bool, ru: bool, kind: str) -> None:
    assert j.kind_of(lu, ru) == kind


def verdict(left: list, right: list) -> j.JoinVerdict:
    return j.classify(j.compute_stats(left, right))


def test_attendance_to_students_is_safe() -> None:
    v = verdict(["1", "1", "2", "3"], ["1", "2", "3", "4"])
    assert (v.kind, v.double_counts, v.match_rate, v.decision) == (
        "many_to_one",
        False,
        1.0,
        "safe",
    )


def test_students_to_marks_double_counts() -> None:
    v = verdict(["1", "2"], ["1", "1", "2", "2"])
    assert v.kind == "one_to_many" and v.double_counts and v.decision == "unsafe"


def test_many_to_many_is_unsafe() -> None:
    assert verdict(["1", "1"], ["1", "1"]).decision == "unsafe"


def test_never_safe_when_double_counting_even_at_full_match() -> None:  # R16
    v = verdict(["1", "2"], ["1", "1", "2"])
    assert v.match_rate == 1.0 and v.double_counts and v.decision == "unsafe"


def test_right_repeats_nobody_joins_to_is_not_double_counting() -> None:
    v = verdict(["1", "2"], ["1", "2", "9", "9"])
    assert not v.double_counts and v.right_unique is False and v.decision == "safe"


@pytest.mark.parametrize(
    ("matched", "of", "decision"),
    [(95, 100, "safe"), (94, 100, "unsafe"), (19, 20, "safe"), (189, 200, "unsafe")],
)
def test_match_rate_threshold_is_inclusive(matched: int, of: int, decision: str) -> None:
    left = [str(i) for i in range(of)]
    right = [str(i) for i in range(matched)]
    assert verdict(left, right).decision == decision


def test_empty_values_never_match() -> None:
    v = verdict(["1", None, ""], ["1", None])  # "" is a real (non-None) value here
    assert v.left_rows == 3
    assert v.match_rate == 0.5  # "1" matches; "" does not; None excluded from the denominator


def test_no_non_empty_left_is_unsafe_with_rate_zero() -> None:
    v = verdict([None, None], ["1"])
    assert v.match_rate == 0.0 and v.decision == "unsafe"


def test_text_ids_are_not_numbers() -> None:
    assert verdict(["000123"], ["123"]).match_rate == 0.0


def test_unique_flags_ignore_empties() -> None:
    v = verdict(["1", None, None], ["1"])
    assert v.left_unique and v.kind == "one_to_one"
