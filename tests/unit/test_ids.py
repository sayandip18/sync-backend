from __future__ import annotations

from app.domain.ids import IdRow, RowRef, evaluate_ids


def r(row: int, *parts: str | None, f: str = "a.csv") -> IdRow:
    return IdRow(RowRef(f, row), tuple(parts))


def test_unique_ids() -> None:
    ev = evaluate_ids([r(1, "a"), r(2, "b")])
    assert (ev.rows, ev.full, ev.empty, ev.repeats) == (2, 2, (), ())


def test_repeat_counts_later_rows_only_in_source_order() -> None:
    # Given out of order: row 1 keeps the ID, rows 5 and 9 repeat it.
    ev = evaluate_ids([r(9, "x"), r(1, "x"), r(5, "x"), r(2, "y")])
    assert [ref.source_row for ref, _ in ev.repeats] == [5, 9]
    assert ev.full == 4


def test_orders_by_file_then_row() -> None:
    ev = evaluate_ids([r(1, "x", f="b.csv"), r(7, "x", f="a.csv")])
    assert ev.repeats[0][0] == RowRef("b.csv", 1)


def test_composite_id_is_unique_together() -> None:
    rows = [
        r(1, "000001", "Maths", "T1"),
        r(2, "000001", "Maths", "T2"),
        r(3, "000001", "Science", "T1"),
    ]
    assert evaluate_ids(rows).repeats == ()
    assert evaluate_ids([r(1, "000001"), r(2, "000001")]).repeats != ()


def test_empty_part_makes_row_empty_and_leaves_unique_check() -> None:
    ev = evaluate_ids([r(1, "a", None), r(2, "a", None), r(3, "a", "x")])
    assert len(ev.empty) == 2
    assert ev.full == 1 and ev.repeats == ()  # empties are not counted as duplicates of each other


def test_ids_compare_as_text() -> None:
    assert evaluate_ids([r(1, "000123"), r(2, "123")]).repeats == ()


def test_ids_trimmed() -> None:
    assert len(evaluate_ids([r(1, "a"), r(2, " a ")]).repeats) == 1
