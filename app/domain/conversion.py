"""What "converts" means, defined once.

The SQL profiler and the SQL builder are generated from the same rules (DESIGN 5.3); this module is
the pure-Python reference they are tested against. Change a rule here and in the SQL spec together.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any

from app.domain import dates

# Trimming uses this explicit set so Python and PostgreSQL (btrim) agree on what whitespace is.
WHITESPACE = " \t\n\r\f\v"

INTEGER_RE = re.compile(r"[+-]?[0-9]+")
DECIMAL_RE = re.compile(r"[+-]?([0-9]+(\.[0-9]+)?|\.[0-9]+)")
LEADING_ZERO_RE = re.compile(r"[+-]?0[0-9]")  # `000123`, `07.5`, `-007`; not `0` or `0.5`
DECIMAL_MAX_LEN = 1000  # keeps numeric casts bounded; far beyond any school value
INT_MIN, INT_MAX = -(2**63), 2**63 - 1  # integer columns are bigint: out of range is a failure

TRUE_WORDS = frozenset({"y", "yes", "true", "t", "1"})
FALSE_WORDS = frozenset({"n", "no", "false", "f", "0"})

# R1: a column passes if at most 1 in 1,000 non-empty values fail to convert.
THRESHOLD_NUM, THRESHOLD_DEN = 1, 1000


@dataclass(frozen=True)
class Converted:
    ok: bool
    value: Any = None


FAILED = Converted(False)


def trim(raw: str) -> str:
    return raw.strip(WHITESPACE)


def is_empty(raw: str | None, empty_values: Collection[str] = ()) -> bool:
    """Missing, whitespace only, or (after trimming) one of the column's declared empty markers."""
    if raw is None:
        return True
    t = trim(raw)
    return t == "" or t in empty_values


def convert(raw: str, type_: str, fmt: str | None = None) -> Converted:
    """Convert one non-empty raw string. Never raises: a bad value is `Converted(False)`."""
    t = trim(raw)
    if type_ == "text":
        return Converted(True, t)
    if type_ == "integer":
        if not INTEGER_RE.fullmatch(t):
            return FAILED
        # Strip the sign and leading zeros first: int() raises on thousands of digits, and bigint
        # holds at most 19 significant ones.
        digits = t.lstrip("+-").lstrip("0") or "0"
        if len(digits) > 19:
            return FAILED
        n = -int(digits) if t.startswith("-") else int(digits)
        return Converted(True, n) if INT_MIN <= n <= INT_MAX else FAILED
    if type_ == "decimal":
        if len(t) > DECIMAL_MAX_LEN or not DECIMAL_RE.fullmatch(t):
            return FAILED
        return Converted(True, Decimal(t))
    if type_ == "boolean":
        w = t.lower()
        if w in TRUE_WORDS:
            return Converted(True, True)
        if w in FALSE_WORDS:
            return Converted(True, False)
        return FAILED
    if type_ == "date":
        if fmt is None or fmt not in dates.FORMATS:
            return FAILED
        d: date | None = dates.parse_date(t, fmt)
        return Converted(True, d) if d is not None else FAILED
    raise ValueError(f"unknown type {type_!r}")


def has_leading_zero(raw: str) -> bool:
    return LEADING_ZERO_RE.match(trim(raw)) is not None


def within_threshold(failed: int, checked: int) -> bool:
    """failed / checked <= 0.001 in exact integer arithmetic: no float rounding at the boundary."""
    return failed * THRESHOLD_DEN <= checked * THRESHOLD_NUM


def failure_rate(failed: int, checked: int) -> float:
    return failed / checked if checked else 0.0
