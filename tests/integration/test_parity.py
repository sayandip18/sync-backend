"""SQL conversion vs the Python reference over a corpus of tricky values (DESIGN 5.3).

If these ever disagree, a suggestion could pass its check and still reject rows at build time.
"""

from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest

from app.domain import conversion, dates

CORPUS = [
    "",
    " ",
    "\t",
    "\x0b",
    "0",
    "00",
    "000123",
    "123",
    "-12",
    "+7",
    "0078",
    " 42 ",
    "\n42\r",
    "AB",
    "ab",
    "1,000",
    "78.5",
    ".5",
    "5.",
    ".",
    "-.5",
    "+3.0",
    "07.5",
    "1e3",
    "--1",
    "1 2",
    "٣",
    "１２",
    "9223372036854775807",
    "9223372036854775808",
    "-9223372036854775808",
    "-9223372036854775809",
    "0" * 40 + "7",
    "1" * 5000,
    "0." + "1" * 2000,
    "Y",
    "y",
    "Yes",
    "TRUE",
    "t",
    "1",
    "N",
    "no",
    "False",
    "f",
    "0",
    "P",
    "A",
    "L",
    "maybe",
    "2",
    "  5",
    "05/07/2026",
    "21/07/2026",
    "07/21/2026",
    "31/04/2025",
    "29/02/2024",
    "29/02/2025",
    "13/13/2025",
    "00/01/2025",
    "01/01/0000",
    "5/7/2026",
    "05/07/26",
    "2026-07-05",
    "2025-08-15",
    "05-07-2026",
    "12-12-2026",
    "05-Jul-2026",
    "05-JUL-2026",
    "05-Foo-2026",
    "31-Feb-2026",
    "05/07/2026 ",
    "9999-12-31",
    "0001-01-01",
    "10000-01-01",
    "05/05/2026",
    "11/12/2025",
    "1/1/2025",
]
FORMATS = list(dates.FORMATS)


@pytest.fixture(scope="module")
def conn(migrated_dsn: str):
    with psycopg.connect(migrated_dsn, autocommit=True) as c:
        yield c


def q(conn: psycopg.Connection, sql: str, *args):
    return conn.execute(sql, args).fetchone()[0]


@pytest.mark.parametrize("raw", CORPUS)
def test_integer(conn, raw: str) -> None:
    py = conversion.convert(raw, "integer") if not conversion.is_empty(raw) else None
    got = q(conn, "SELECT registry.try_integer(%s)", raw)
    if py is None:
        return  # empty is decided before conversion; not part of the conversion contract
    assert (got is not None) is py.ok, raw
    if py.ok:
        assert got == py.value


@pytest.mark.parametrize("raw", CORPUS)
def test_decimal(conn, raw: str) -> None:
    if conversion.is_empty(raw):
        return
    py = conversion.convert(raw, "decimal")
    got = q(conn, "SELECT registry.try_decimal(%s)", raw)
    assert (got is not None) is py.ok, raw
    if py.ok:
        assert Decimal(got) == py.value


@pytest.mark.parametrize("raw", CORPUS)
def test_boolean(conn, raw: str) -> None:
    if conversion.is_empty(raw):
        return
    py = conversion.convert(raw, "boolean")
    got = q(conn, "SELECT registry.try_boolean(%s)", raw)
    assert (got is not None) is py.ok, raw
    if py.ok:
        assert got is py.value


@pytest.mark.parametrize("fmt", FORMATS)
@pytest.mark.parametrize("raw", CORPUS)
def test_date_and_ambiguity(conn, raw: str, fmt: str) -> None:
    if conversion.is_empty(raw):
        return
    py = conversion.convert(raw, "date", fmt)
    got = q(conn, "SELECT registry.parse_date(%s, %s)", raw, fmt)
    assert (got is not None) is py.ok, (raw, fmt)
    if py.ok:
        assert got == py.value
        amb = q(conn, "SELECT registry.is_ambiguous(%s, %s)", raw, fmt)
        assert amb is dates.is_ambiguous(conversion.trim(raw), fmt), (raw, fmt)


@pytest.mark.parametrize("raw", CORPUS)
def test_leading_zero(conn, raw: str) -> None:
    if conversion.is_empty(raw):
        return
    assert q(conn, "SELECT registry.has_leading_zero(%s)", raw) is conversion.has_leading_zero(raw)


@pytest.mark.parametrize("raw", [*CORPUS, None])
@pytest.mark.parametrize("markers", [(), ("AB",), ("AB", "N/A", " x ")])
def test_is_empty(conn, raw: str | None, markers: tuple[str, ...]) -> None:
    got = q(conn, "SELECT registry.is_empty(%s, %s::text[])", raw, list(markers))
    assert got is conversion.is_empty(raw, markers)
