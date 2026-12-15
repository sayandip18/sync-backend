from __future__ import annotations

from decimal import Decimal

import pytest

from app.domain import conversion as c


@pytest.mark.parametrize(
    ("raw", "ok", "value"),
    [
        ("12", True, 12),
        ("-12", True, -12),
        ("+7", True, 7),
        ("0078", True, 78),
        (" 42 ", True, 42),
        ("", False, None),
        ("AB", False, None),
        ("1,000", False, None),
        ("78.5", False, None),
        ("1e3", False, None),
        ("--1", False, None),
        ("1 2", False, None),
        ("٣", False, None),
        ("9223372036854775807", True, 9223372036854775807),
        ("9223372036854775808", False, None),  # beyond bigint: a failure, not a crash at build time
        ("-9223372036854775808", True, -9223372036854775808),
        ("-9223372036854775809", False, None),
    ],
)
def test_integer(raw: str, ok: bool, value: object) -> None:
    r = c.convert(raw, "integer")
    assert r.ok is ok
    if ok:
        assert r.value == value


@pytest.mark.parametrize(
    ("raw", "ok"),
    [
        ("78.5", True),
        (".5", True),
        ("100", True),
        ("-0.25", True),
        ("+3.0", True),
        ("07.5", True),
        ("5.", False),
        (".", False),
        ("1,5", False),
        ("AB", False),
        ("", False),
        ("1.2.3", False),
    ],
)
def test_decimal(raw: str, ok: bool) -> None:
    r = c.convert(raw, "decimal")
    assert r.ok is ok
    if raw == "78.5":
        assert r.value == Decimal("78.5")


@pytest.mark.parametrize("raw", ["y", "Y", "yes", "TRUE", "t", "1"])
def test_boolean_true(raw: str) -> None:
    assert c.convert(raw, "boolean") == c.Converted(True, True)


@pytest.mark.parametrize("raw", ["n", "N", "No", "false", "F", "0"])
def test_boolean_false(raw: str) -> None:
    assert c.convert(raw, "boolean") == c.Converted(True, False)


@pytest.mark.parametrize("raw", ["P", "A", "maybe", "2", "yy"])
def test_boolean_rejects_other_words(raw: str) -> None:
    assert not c.convert(raw, "boolean").ok  # Green Valley Status P/A/L must not fit boolean


def test_text_always_converts_and_is_trimmed() -> None:
    assert c.convert("  000123 ", "text") == c.Converted(True, "000123")


def test_date_uses_column_format() -> None:
    assert c.convert("05/07/2026", "date", "DD/MM/YYYY").ok
    assert not c.convert("2026-07-05", "date", "DD/MM/YYYY").ok
    assert not c.convert("05/07/2026", "date", None).ok


def test_unknown_type_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        c.convert("x", "uuid")


@pytest.mark.parametrize(
    ("raw", "markers", "empty"),
    [
        (None, (), True),
        ("", (), True),
        ("   ", (), True),
        ("\t\n", (), True),
        ("AB", ("AB",), True),
        (" AB ", ("AB",), True),
        ("ab", ("AB",), False),
        ("AB", (), False),
        ("0", (), False),
        ("N/A", ("AB", "N/A"), True),
    ],
)
def test_is_empty(raw: str | None, markers: tuple[str, ...], empty: bool) -> None:
    assert c.is_empty(raw, markers) is empty


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("000123", True),
        ("07.5", True),
        ("-007", True),
        ("+01", True),
        ("0", False),
        ("0.5", False),
        ("00", True),
        ("123", False),
        ("100", False),
        (" 0123", True),
        ("", False),
        ("A01", False),
    ],
)
def test_leading_zero(raw: str, expected: bool) -> None:
    assert c.has_leading_zero(raw) is expected


# R1 boundary: exactly 0.1% passes, one more fails.
@pytest.mark.parametrize(
    ("failed", "checked", "ok"),
    [
        (0, 0, True),
        (0, 1000, True),
        (1, 1000, True),
        (2, 1000, False),
        (2, 2000, True),
        (3, 2000, False),
        (125, 250_000, True),
        (250, 250_000, True),
        (251, 250_000, False),
        (160, 20_000, False),
        (1, 999, False),
        (1, 1, False),
    ],
)
def test_threshold_boundaries(failed: int, checked: int, ok: bool) -> None:
    assert c.within_threshold(failed, checked) is ok


def test_failure_rate() -> None:
    assert c.failure_rate(1, 4) == 0.25
    assert c.failure_rate(0, 0) == 0.0


def test_very_long_digit_strings_do_not_crash() -> None:
    assert not c.convert("1" * 5000, "integer").ok  # int() would raise past 4300 digits
    assert c.convert("0" * 5000 + "7", "integer") == c.Converted(True, 7)  # zeros are not digits
    assert not c.convert("1" * 1001, "decimal").ok  # decimals are capped at 1000 characters
    assert c.convert("1" * 1000, "decimal").ok
