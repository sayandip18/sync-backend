"""Join safety (F5). Decided from the data only, never from column names (R15).

The SQL side computes the aggregates; `classify` interprets them. `compute_stats` is the pure
reference the SQL is tested against.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Hashable, Sequence
from dataclasses import dataclass

# decision is safe only at or above this match rate (R16 also needs double_counts to be false).
MIN_MATCH_RATE_NUM, MIN_MATCH_RATE_DEN = 95, 100


@dataclass(frozen=True)
class JoinStats:
    left_rows: int
    right_rows: int
    left_unique: bool  # no non-empty value repeats on the left
    right_unique: bool
    left_non_empty: int
    left_matched: int  # left rows (non-empty) that find at least one right row
    double_counts: bool  # some left row matches more than one right row


@dataclass(frozen=True)
class JoinVerdict:
    left_rows: int
    right_rows: int
    left_unique: bool
    right_unique: bool
    match_rate: float
    kind: str
    double_counts: bool
    decision: str


def kind_of(left_unique: bool, right_unique: bool) -> str:
    if left_unique and right_unique:
        return "one_to_one"
    if right_unique:
        return "many_to_one"
    if left_unique:
        return "one_to_many"
    return "many_to_many"


def match_rate(matched: int, non_empty: int) -> float:
    # With nothing to match, the rate is 0 (DESIGN 15.2 assumption 5), so the join is unsafe.
    return matched / non_empty if non_empty else 0.0


def classify(s: JoinStats) -> JoinVerdict:
    rate_ok = s.left_matched * MIN_MATCH_RATE_DEN >= s.left_non_empty * MIN_MATCH_RATE_NUM and (
        s.left_non_empty > 0
    )
    # R16: a join that counts rows twice can never be safe, whatever the match rate.
    safe = rate_ok and not s.double_counts
    return JoinVerdict(
        left_rows=s.left_rows,
        right_rows=s.right_rows,
        left_unique=s.left_unique,
        right_unique=s.right_unique,
        match_rate=match_rate(s.left_matched, s.left_non_empty),
        kind=kind_of(s.left_unique, s.right_unique),
        double_counts=s.double_counts,
        decision="safe" if safe else "unsafe",
    )


def compute_stats(left: Sequence[Hashable | None], right: Sequence[Hashable | None]) -> JoinStats:
    """Reference implementation over typed values; None is an empty value and never matches."""
    lc = Counter(v for v in left if v is not None)
    rc = Counter(v for v in right if v is not None)
    left_non_empty = sum(lc.values())
    matched = sum(n for v, n in lc.items() if v in rc)
    return JoinStats(
        left_rows=len(left),
        right_rows=len(right),
        left_unique=all(n == 1 for n in lc.values()),
        right_unique=all(n == 1 for n in rc.values()),
        left_non_empty=left_non_empty,
        left_matched=matched,
        double_counts=any(rc.get(v, 0) > 1 for v in lc),
    )
