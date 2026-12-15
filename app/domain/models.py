"""Suggestion columns as plain, immutable values, plus the contract-level validation rules.

Pure: no FastAPI, no database. The API layer parses JSON into these; services persist them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from app.domain import dates
from app.domain.identifiers import InvalidIdentifier, validate_source_name

MEANINGS = frozenset(
    "student_id student_name class section date_of_birth admission_date house class_teacher room "
    "class_strength date attendance_status subject exam exam_date marks max_marks remarks "
    "other".split()
)
TYPES = ("text", "integer", "decimal", "date", "boolean")

# The only fields an approver may change (openapi.yaml `Approval`).
OVERRIDABLE = ("meaning", "type", "format", "can_be_empty", "part_of_id", "empty_values")


@dataclass(frozen=True)
class Column:
    source_name: str
    meaning: str
    type: str
    can_be_empty: bool
    part_of_id: bool
    format: str | None = None
    empty_values: tuple[str, ...] = ()
    confidence: float | None = None  # stored and returned, never used in a decision

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Column:
        return cls(
            source_name=d["source_name"],
            meaning=d["meaning"],
            type=d["type"],
            can_be_empty=d["can_be_empty"],
            part_of_id=d["part_of_id"],
            format=d.get("format"),
            empty_values=tuple(d.get("empty_values") or ()),
            confidence=d.get("confidence"),
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "source_name": self.source_name,
            "meaning": self.meaning,
            "type": self.type,
            "can_be_empty": self.can_be_empty,
            "part_of_id": self.part_of_id,
            "empty_values": list(self.empty_values),
        }
        if self.format is not None:
            out["format"] = self.format
        if self.confidence is not None:
            out["confidence"] = self.confidence
        return out


class UnknownOverrideColumn(ValueError):
    """An approval named a column that is not in the suggestion (422)."""


def validate_columns(columns: Sequence[Column]) -> list[str]:
    """Contract rules that make a suggestion malformed (422). Returns readable messages."""
    errors: list[str] = []
    if not columns:
        errors.append("columns must contain at least one column")
    seen_names: set[str] = set()
    seen_meanings: set[str] = set()
    for c in columns:
        try:
            validate_source_name(c.source_name)
        except InvalidIdentifier as e:
            errors.append(str(e))
        if c.meaning not in MEANINGS:
            errors.append(f"column '{c.source_name}': unknown meaning '{c.meaning}'")
        if c.type not in TYPES:
            errors.append(f"column '{c.source_name}': unknown type '{c.type}'")
        if c.type == "date" and (c.format is None or c.format not in dates.FORMATS):
            errors.append(
                f"column '{c.source_name}': a date column needs a format, one of "
                + ", ".join(dates.FORMATS)
            )
        if c.confidence is not None and not 0 <= c.confidence <= 1:
            errors.append(f"column '{c.source_name}': confidence must be between 0 and 1")
        if c.source_name in seen_names:
            errors.append(f"source_name '{c.source_name}' appears more than once")
        if c.meaning in seen_meanings:
            errors.append(f"meaning '{c.meaning}' is used by more than one column")
        seen_names.add(c.source_name)
        seen_meanings.add(c.meaning)
    return errors


def apply_overrides(
    columns: Sequence[Column], overrides: Sequence[Mapping[str, Any]]
) -> list[Column]:
    """Merge approver changes into the suggestion by source_name; only the fields given change."""
    by_name = {c.source_name: c for c in columns}
    for o in overrides:
        name = o["source_name"]
        if name not in by_name:
            raise UnknownOverrideColumn(f"'{name}' is not a column of this suggestion")
        changes = {k: o[k] for k in OVERRIDABLE if k in o and o[k] is not None}
        if "empty_values" in changes:
            changes["empty_values"] = tuple(changes["empty_values"])
        by_name[name] = replace(by_name[name], **changes)
    return [by_name[c.source_name] for c in columns]
