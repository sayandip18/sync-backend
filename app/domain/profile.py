"""What the data looks like, per suggested column, and a pure-Python reference profiler.

The SQL profiler (Phase 2) fills the same dataclasses from set-based queries. Counts are separate
from the failing-value lists so the SQL side may cap a list while the counts stay exact. Lists hold the
lowest (source_file, source_row) first.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from app.domain import conversion, dates
from app.domain.ids import IdEvaluation, IdRow, RowRef, evaluate_ids
from app.domain.models import Column


@dataclass(frozen=True)
class RawRow:
    source_file: str
    source_row: int
    data: Mapping[str, str]

    @property
    def ref(self) -> RowRef:
        return RowRef(self.source_file, self.source_row)


@dataclass(frozen=True)
class FailingValue:
    ref: RowRef
    value: str | None


@dataclass(frozen=True)
class ColumnProfile:
    present: bool  # the source column appears in at least one raw row
    total: int  # rows in the dataset
    empty: int
    empty_refs: tuple[RowRef, ...] = ()
    cast_failed: int = 0
    cast_failures: tuple[FailingValue, ...] = ()
    leading_zero: int = 0
    leading_zero_values: tuple[FailingValue, ...] = ()
    date_checked: int = 0  # values that convert with the suggested format
    date_ambiguous: int = 0
    date_ambiguous_values: tuple[FailingValue, ...] = ()

    @property
    def non_empty(self) -> int:
        return self.total - self.empty


@dataclass(frozen=True)
class IdProfile:
    rows: int
    empty: int
    empty_refs: tuple[RowRef, ...]
    full: int
    repeated: int
    repeats: tuple[FailingValue, ...]


@dataclass(frozen=True)
class Profile:
    columns: Mapping[str, ColumnProfile]
    ids: IdProfile | None = None  # None when no column is part of the ID


def id_profile_from(ev: IdEvaluation) -> IdProfile:
    return IdProfile(
        rows=ev.rows,
        empty=len(ev.empty),
        empty_refs=ev.empty,
        full=ev.full,
        repeated=len(ev.repeats),
        repeats=tuple(FailingValue(ref, label) for ref, label in ev.repeats),
    )


def build_profile(rows: Iterable[RawRow], columns: Sequence[Column]) -> Profile:
    """Reference profiler: one pass over `rows`, using the same rules the SQL is generated from."""
    ordered = sorted(rows, key=lambda r: r.ref)
    total = len(ordered)
    col_profiles: dict[str, ColumnProfile] = {}
    for col in columns:
        present = any(col.source_name in r.data for r in ordered)
        empty_refs: list[RowRef] = []
        failures: list[FailingValue] = []
        zeros: list[FailingValue] = []
        amb: list[FailingValue] = []
        date_checked = 0
        for r in ordered:
            raw = r.data.get(col.source_name)
            if conversion.is_empty(raw, col.empty_values):
                empty_refs.append(r.ref)
                continue
            assert raw is not None  # is_empty is True for None
            if col.type != "text" and not conversion.convert(raw, col.type, col.format).ok:
                failures.append(FailingValue(r.ref, raw))
            elif col.type == "date":
                date_checked += 1
                if col.format and dates.is_ambiguous(conversion.trim(raw), col.format):
                    amb.append(FailingValue(r.ref, raw))
            if col.type in ("integer", "decimal") and conversion.has_leading_zero(raw):
                zeros.append(FailingValue(r.ref, raw))
        col_profiles[col.source_name] = ColumnProfile(
            present=present,
            total=total,
            empty=len(empty_refs),
            empty_refs=tuple(empty_refs),
            cast_failed=len(failures),
            cast_failures=tuple(failures),
            leading_zero=len(zeros),
            leading_zero_values=tuple(zeros),
            date_checked=date_checked,
            date_ambiguous=len(amb),
            date_ambiguous_values=tuple(amb),
        )

    id_cols = [c for c in columns if c.part_of_id]
    ids: IdProfile | None = None
    if id_cols:
        id_rows = [
            IdRow(
                r.ref,
                tuple(
                    None
                    if conversion.is_empty(r.data.get(c.source_name), c.empty_values)
                    else r.data[c.source_name]
                    for c in id_cols
                ),
            )
            for r in ordered
        ]
        ids = id_profile_from(evaluate_ids(id_rows))
    return Profile(columns=col_profiles, ids=ids)
