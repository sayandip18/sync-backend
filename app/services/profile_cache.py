"""Cached column profiles, so a check re-reads only what changed.

A profile of one column depends on the dataset's rows and on four things in the column's design: its
source name, type, format and empty values. A design change to anything else (meaning, can_be_empty,
part_of_id) therefore reuses the cached profile, and an approval that changes one column re-profiles just
that column. The ID profile depends on which columns form the ID (in order) and their empty values.

Entries are keyed by `raw.profile_fingerprint`, so new or reloaded rows start from nothing; nothing here
is ever invalidated explicitly.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from app.domain.ids import RowRef
from app.domain.models import Column
from app.domain.profile import ColumnProfile, FailingValue, IdProfile
from app.infra.cache import ResultCache, digest

# Bump when the shape of a stored profile changes.
FORMAT = 1


@dataclass
class Cached:
    columns: dict[str, ColumnProfile]  # by source_name, only the ones found
    ids: IdProfile | None  # None: not found (or the design has no ID)


def _col_spec(c: Column) -> list[Any]:
    return [c.source_name, c.type, c.format, sorted(c.empty_values)]


def _id_spec(columns: Sequence[Column]) -> list[Any] | None:
    ids = [[c.source_name, sorted(c.empty_values)] for c in columns if c.part_of_id]
    return ids or None


def _to_json(p: ColumnProfile | IdProfile) -> dict[str, Any]:
    return asdict(p)  # tuples become lists; RowRef and FailingValue become dicts


def _refs(items: Sequence[dict[str, Any]]) -> tuple[RowRef, ...]:
    return tuple(RowRef(r["source_file"], r["source_row"]) for r in items)


def _values(items: Sequence[dict[str, Any]]) -> tuple[FailingValue, ...]:
    return tuple(
        FailingValue(RowRef(v["ref"]["source_file"], v["ref"]["source_row"]), v["value"]) for v in items
    )


def _column_from_json(d: dict[str, Any]) -> ColumnProfile:
    return ColumnProfile(
        present=d["present"],
        total=d["total"],
        empty=d["empty"],
        empty_refs=_refs(d["empty_refs"]),
        cast_failed=d["cast_failed"],
        cast_failures=_values(d["cast_failures"]),
        leading_zero=d["leading_zero"],
        leading_zero_values=_values(d["leading_zero_values"]),
        date_checked=d["date_checked"],
        date_ambiguous=d["date_ambiguous"],
        date_ambiguous_values=_values(d["date_ambiguous_values"]),
    )


def _id_from_json(d: dict[str, Any]) -> IdProfile:
    return IdProfile(
        rows=d["rows"],
        empty=d["empty"],
        empty_refs=_refs(d["empty_refs"]),
        full=d["full"],
        repeated=d["repeated"],
        repeats=_values(d["repeats"]),
    )


class ProfileCache:
    def __init__(self, cache: ResultCache) -> None:
        self.cache = cache

    def _key(self, tenant: str, dataset: str, fingerprint: str, kind: str, spec: Any) -> str:
        # The tenant is both readable in the key and part of the digest: nothing a tenant caches can be
        # found by another.
        return self.cache.key("profile", tenant, digest(FORMAT, tenant, dataset, fingerprint, kind, spec))

    def load(self, tenant: str, dataset: str, fingerprint: str, columns: Sequence[Column]) -> Cached:
        col_keys = {
            c.source_name: self._key(tenant, dataset, fingerprint, "column", _col_spec(c)) for c in columns
        }
        id_spec = _id_spec(columns)
        id_key = self._key(tenant, dataset, fingerprint, "ids", id_spec) if id_spec else None
        found = self.cache.get_many([*col_keys.values(), *([id_key] if id_key else [])])
        out = Cached({}, None)
        for name, key in col_keys.items():
            if key in found:
                try:
                    out.columns[name] = _column_from_json(found[key])
                except (KeyError, TypeError):
                    pass  # an entry of another shape: a miss
        if id_key and id_key in found:
            try:
                out.ids = _id_from_json(found[id_key])
            except (KeyError, TypeError):
                pass
        return out

    def store(
        self,
        tenant: str,
        dataset: str,
        fingerprint: str,
        columns: Sequence[Column],
        profiles: dict[str, ColumnProfile],
        ids: IdProfile | None,
    ) -> None:
        items = {
            self._key(tenant, dataset, fingerprint, "column", _col_spec(c)): _to_json(profiles[c.source_name])
            for c in columns
            if c.source_name in profiles
        }
        id_spec = _id_spec(columns)
        if id_spec and ids is not None:
            items[self._key(tenant, dataset, fingerprint, "ids", id_spec)] = _to_json(ids)
        self.cache.set_many(items)
