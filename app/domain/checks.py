"""Turn a profile plus a suggestion into check results, then into a decision (DESIGN 8.1, 8.2).

Every check reports numbers (checked, failed, rate, which rows), never just pass/fail (R6).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from app.domain import conversion, dates
from app.domain.ids import RowRef
from app.domain.models import Column
from app.domain.profile import ColumnProfile, FailingValue, IdProfile, Profile

CheckName = Literal[
    "column_exists",
    "type_cast",
    "leading_zeros",
    "date_ambiguous",
    "not_empty",
    "id_present",
    "id_not_empty",
    "id_unique",
]
Decision = Literal["approved", "needs_review", "rejected"]

# A person may never accept a failing data check; they may accept a judgement flag (F2).
DATA_CHECKS: frozenset[str] = frozenset(
    {"column_exists", "type_cast", "not_empty", "id_unique", "id_not_empty", "id_present"}
)
JUDGEMENT_CHECKS: frozenset[str] = frozenset({"leading_zeros", "date_ambiguous"})

SAMPLE_LIMIT = 10


@dataclass(frozen=True)
class CheckResult:
    check: CheckName
    column: str | None
    passed: bool
    checked: int
    failed: int
    sample_rows: tuple[RowRef, ...] = ()
    failing_values: tuple[
        FailingValue, ...
    ] = ()  # kept in the stored JSON, not in the API response

    @property
    def failure_rate(self) -> float:
        return conversion.failure_rate(self.failed, self.checked)

    def to_api(self) -> dict[str, object]:
        return {
            "check": self.check,
            "column": self.column,
            "passed": self.passed,
            "checked": self.checked,
            "failed": self.failed,
            "failure_rate": self.failure_rate,
            "sample_rows": [
                {"source_file": r.source_file, "source_row": r.source_row} for r in self.sample_rows
            ],
        }

    def to_stored(self) -> dict[str, object]:
        d = self.to_api()
        d["failing_values"] = [
            {"source_file": v.ref.source_file, "source_row": v.ref.source_row, "value": v.value}
            for v in self.failing_values
        ]
        return d


def _samples(refs: Sequence[RowRef]) -> tuple[RowRef, ...]:
    return tuple(sorted(set(refs))[:SAMPLE_LIMIT])


def _result(
    check: CheckName,
    column: str | None,
    checked: int,
    failed: int,
    refs: Sequence[RowRef],
    values: Sequence[FailingValue] = (),
    passed: bool | None = None,
) -> CheckResult:
    return CheckResult(
        check=check,
        column=column,
        passed=(failed == 0) if passed is None else passed,
        checked=checked,
        failed=failed,
        sample_rows=_samples(refs),
        failing_values=tuple(values),
    )


def _column_checks(col: Column, p: ColumnProfile) -> list[CheckResult]:
    name = col.source_name
    out = [_result("column_exists", name, 1, 0 if p.present else 1, [])]
    if col.type != "text":
        out.append(
            _result(
                "type_cast",
                name,
                p.non_empty,
                p.cast_failed,
                [v.ref for v in p.cast_failures],
                p.cast_failures,
                passed=conversion.within_threshold(p.cast_failed, p.non_empty),
            )
        )
    if col.type in ("integer", "decimal"):
        out.append(
            _result(
                "leading_zeros",
                name,
                p.non_empty,
                p.leading_zero,
                [v.ref for v in p.leading_zero_values],
                p.leading_zero_values,
            )
        )
    if col.type == "date" and col.format in dates.AMBIGUOUS_FORMATS:
        # Ambiguous only when there is something to look at and nothing disambiguates it.
        out.append(
            _result(
                "date_ambiguous",
                name,
                p.date_checked,
                p.date_ambiguous,
                [v.ref for v in p.date_ambiguous_values],
                p.date_ambiguous_values,
                passed=not (p.date_checked > 0 and p.date_ambiguous == p.date_checked),
            )
        )
    if not col.can_be_empty:
        out.append(_result("not_empty", name, p.total, p.empty, p.empty_refs))
    return out


def _id_checks(has_id: bool, ids: IdProfile | None) -> list[CheckResult]:
    out = [_result("id_present", None, 1, 0 if has_id else 1, [])]
    if has_id:
        assert ids is not None, "profile must carry ID numbers when a column is part_of_id"
        out.append(_result("id_not_empty", None, ids.rows, ids.empty, ids.empty_refs))
        out.append(
            _result(
                "id_unique",
                None,
                ids.full,
                ids.repeated,
                [v.ref for v in ids.repeats],
                ids.repeats,
            )
        )
    return out


def evaluate(columns: Sequence[Column], profile: Profile) -> list[CheckResult]:
    """Column checks in suggestion column order, then the table (ID) checks."""
    results: list[CheckResult] = []
    for col in columns:
        results.extend(_column_checks(col, profile.columns[col.source_name]))
    results.extend(_id_checks(any(c.part_of_id for c in columns), profile.ids))
    return results


def failing(results: Sequence[CheckResult]) -> list[CheckResult]:
    return [r for r in results if not r.passed]


def failing_columns(results: Sequence[CheckResult]) -> list[str]:
    """Columns a person must look at, in order, so a partial failure names its column (FAQ)."""
    seen: list[str] = []
    for r in failing(results):
        if r.column is not None and r.column not in seen:
            seen.append(r.column)
    return seen


def data_checks_pass(results: Sequence[CheckResult]) -> bool:
    """What an approval needs: judgement flags may be accepted, data checks may not."""
    return all(r.passed for r in results if r.check in DATA_CHECKS)


def decide(results: Sequence[CheckResult], change_needs_person: bool) -> Decision:
    """Automatic decision. `approved` means every check passed and nothing was flagged.

    Model confidence is deliberately not an input.
    """
    if any(r.check == "column_exists" and not r.passed for r in results):
        return "rejected"
    if failing(results) or change_needs_person:
        return "needs_review"
    return "approved"
