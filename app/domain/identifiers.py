"""Names that arrive from clients. Only what openapi.yaml defines is validated.

A source_name may contain any character (`Present?`, `Admission No`), so it is never rejected for
its characters, only for its length. It is data everywhere: physical table and column names are
generated (DESIGN 9.1), so nothing here needs to make a name "safe" for SQL.
"""

from __future__ import annotations

import re

DATASET_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,62}")
SOURCE_NAME_MAX = 200


class InvalidIdentifier(ValueError):
    pass


def validate_dataset(name: str) -> str:
    # fullmatch, not `$`: a trailing newline must not slip through.
    if not DATASET_PATTERN.fullmatch(name):
        raise InvalidIdentifier(
            f"dataset '{name[:70]}' is not valid: use lowercase letters, digits and underscores, "
            "starting with a letter, at most 63 characters"
        )
    return name


def validate_source_name(name: str) -> str:
    if not 1 <= len(name) <= SOURCE_NAME_MAX:
        raise InvalidIdentifier(
            f"source_name must be 1 to {SOURCE_NAME_MAX} characters long (got {len(name)})"
        )
    return name
