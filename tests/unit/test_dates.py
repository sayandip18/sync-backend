from __future__ import annotations

from datetime import date

import pytest

from app.domain import dates


@pytest.mark.parametrize(
    ("value", "fmt", "expected"),
    [
        ("05/07/2026", "DD/MM/YYYY", date(2026, 7, 5)),
        ("05/07/2026", "MM/DD/YYYY", date(2026, 5, 7)),
        ("05-07-2026", "DD-MM-YYYY", date(2026, 7, 5)),
        ("05-07-2026", "MM-DD-YYYY", date(2026, 5, 7)),
        ("2026-07-05", "YYYY-MM-DD", date(2026, 7, 5)),
        ("05-Jul-2026", "DD-Mon-YYYY", date(2026, 7, 5)),
        ("05-JUL-2026", "DD-Mon-YYYY", date(2026, 7, 5)),
        ("29/02/2024", "DD/MM/YYYY", date(2024, 2, 29)),
        ("31/04/2025", "DD/MM/YYYY", None),  # not a real date
        ("29/02/2025", "DD/MM/YYYY", None),
        ("13/13/2025", "DD/MM/YYYY", None),
        ("00/01/2025", "DD/MM/YYYY", None),
        ("01/01/0000", "DD/MM/YYYY", None),
        ("5/7/2026", "DD/MM/YYYY", None),  # exact widths only
        ("05/07/26", "DD/MM/YYYY", None),
        ("2026-07-05", "DD/MM/YYYY", None),  # the 125 ISO values in Green Valley attendance
        ("05/07/2026 ", "DD/MM/YYYY", None),  # callers trim first
        ("05-Foo-2026", "DD-Mon-YYYY", None),
        ("2026-07-05\n", "YYYY-MM-DD", None),
    ],
)
def test_parse_date(value: str, fmt: str, expected: date | None) -> None:
    assert dates.parse_date(value, fmt) == expected


@pytest.mark.parametrize(
    ("value", "fmt", "expected"),
    [
        ("05/07/2026", "DD/MM/YYYY", True),  # 5 July or 7 May: both real
        (
            "05/05/2026",
            "DD/MM/YYYY",
            True,
        ),  # swapped is the same date, still nothing shows the order
        ("21/07/2026", "DD/MM/YYYY", False),  # day 21 cannot be a month: the order is proven
        ("07/21/2026", "MM/DD/YYYY", False),
        ("12/12/2026", "MM-DD-YYYY", False),  # shape does not match the format
        ("12-12-2026", "MM-DD-YYYY", True),
        ("31/04/2025", "DD/MM/YYYY", False),  # not valid at all
        ("2026-07-05", "YYYY-MM-DD", False),  # never ambiguous by definition
        ("05-Jul-2026", "DD-Mon-YYYY", False),
        ("29/02/2024", "DD/MM/YYYY", False),  # 02/29 is not a date
    ],
)
def test_is_ambiguous(value: str, fmt: str, expected: bool) -> None:
    assert dates.is_ambiguous(value, fmt) is expected


def test_every_format_listed() -> None:
    assert set(dates.FORMATS) == {
        "DD/MM/YYYY",
        "MM/DD/YYYY",
        "DD-MM-YYYY",
        "MM-DD-YYYY",
        "YYYY-MM-DD",
        "DD-Mon-YYYY",
    }
    assert dates.AMBIGUOUS_FORMATS < set(dates.FORMATS)
