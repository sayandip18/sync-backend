"""ID evaluation: columns marked part_of_id must be unique together and never empty."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.domain.conversion import trim


@dataclass(frozen=True, order=True)
class RowRef:
    source_file: str
    source_row: int


@dataclass(frozen=True)
class IdRow:
    ref: RowRef
    parts: tuple[str | None, ...]  # one per ID column; None when that value is empty


@dataclass(frozen=True)
class IdEvaluation:
    rows: int
    empty: tuple[RowRef, ...]  # rows where any ID column is empty
    full: int  # rows with a complete ID (the denominator of id_unique)
    repeats: tuple[
        tuple[RowRef, str], ...
    ]  # rows whose ID repeats an earlier row, with the ID shown


def id_label(parts: Sequence[str]) -> str:
    return " | ".join(parts)


def evaluate_ids(rows: Iterable[IdRow]) -> IdEvaluation:
    """Walk rows in (source_file, source_row) order; the first row with an ID keeps it."""
    ordered = sorted(rows, key=lambda r: r.ref)
    empty: list[RowRef] = []
    repeats: list[tuple[RowRef, str]] = []
    seen: set[tuple[str, ...]] = set()
    full = 0
    for r in ordered:
        if any(p is None for p in r.parts):
            empty.append(r.ref)
            continue
        full += 1
        key = tuple(trim(p) for p in r.parts if p is not None)
        if key in seen:
            repeats.append((r.ref, id_label(key)))
        else:
            seen.add(key)
    return IdEvaluation(len(ordered), tuple(empty), full, tuple(repeats))
