"""Date formats. A value converts only if it matches the format exactly and is a real calendar date.

Exact means fixed widths: DD and MM are two digits, YYYY is four (`5/7/2026` does not match
DD/MM/YYYY). `Mon` is a three-letter English month, case-insensitive.
"""

from __future__ import annotations

import re
from datetime import date

MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")

# format -> (compiled pattern, order of the three captured groups)
_D, _M, _Y = r"([0-9]{2})", r"([0-9]{2})", r"([0-9]{4})"
FORMATS: dict[str, tuple[re.Pattern[str], str]] = {
    "DD/MM/YYYY": (re.compile(rf"{_D}/{_M}/{_Y}"), "dmy"),
    "MM/DD/YYYY": (re.compile(rf"{_M}/{_D}/{_Y}"), "mdy"),
    "DD-MM-YYYY": (re.compile(rf"{_D}-{_M}-{_Y}"), "dmy"),
    "MM-DD-YYYY": (re.compile(rf"{_M}-{_D}-{_Y}"), "mdy"),
    "YYYY-MM-DD": (re.compile(rf"{_Y}-{_M}-{_D}"), "ymd"),
    "DD-Mon-YYYY": (re.compile(rf"{_D}-([A-Za-z]{{3}})-{_Y}"), "dMy"),
}

# Only these can be read two ways. YYYY-MM-DD and DD-Mon-YYYY cannot.
AMBIGUOUS_FORMATS = frozenset({"DD/MM/YYYY", "MM/DD/YYYY", "DD-MM-YYYY", "MM-DD-YYYY"})


def _ymd(value: str, fmt: str) -> tuple[int, int, int] | None:
    """The (year, month, day) the value spells under `fmt`, or None if the shape is wrong."""
    pattern, order = FORMATS[fmt]
    m = pattern.fullmatch(value)
    if not m:
        return None
    a, b, c = m.groups()
    if order == "dmy":
        return int(c), int(b), int(a)
    if order == "mdy":
        return int(c), int(a), int(b)
    if order == "ymd":
        return int(a), int(b), int(c)
    mon = MONTHS.index(b.lower()) + 1 if b.lower() in MONTHS else 0
    return int(c), mon, int(a)


def parse_date(value: str, fmt: str) -> date | None:
    parts = _ymd(value, fmt)
    if parts is None:
        return None
    try:
        return date(*parts)
    except ValueError:  # 31/04/2025, month 13, year 0000
        return None


def is_ambiguous(value: str, fmt: str) -> bool:
    """True if the value is a valid date AND is still a valid date with day and month swapped."""
    if fmt not in AMBIGUOUS_FORMATS:
        return False
    parts = _ymd(value, fmt)
    if parts is None:
        return False
    year, month, day = parts
    try:
        date(year, month, day)
        date(year, day, month)
    except ValueError:
        return False
    return True
