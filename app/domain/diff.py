"""Version diff and design hash (DESIGN 8.3). Columns are matched by source_name.

`confidence` is ignored by both the hash and the diff, so a confidence-only change creates no new
version (DESIGN 15.2 assumption 1). Column order is ignored too.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.domain.models import Column

ChangeType = (
    str  # first_version | column_added | column_removed | column_renamed | type_widened | other
)


def canonical_column(c: Column) -> dict[str, Any]:
    return {
        "source_name": c.source_name,
        "meaning": c.meaning,
        "type": c.type,
        "format": c.format
        if c.type == "date"
        else None,  # a format on a non-date column means nothing
        "can_be_empty": c.can_be_empty,
        "part_of_id": c.part_of_id,
        "empty_values": sorted(set(c.empty_values)),
    }


def canonical_design(columns: Sequence[Column]) -> list[dict[str, Any]]:
    return sorted((canonical_column(c) for c in columns), key=lambda d: d["source_name"])


def design_hash(columns: Sequence[Column]) -> str:
    blob = json.dumps(
        canonical_design(columns), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Change:
    change_type: ChangeType | None  # None: identical to the latest version, nothing changed
    needs_person: bool
    reasons: tuple[str, ...] = ()
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    renamed: tuple[str, str] | None = None  # (old source_name, new source_name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "change_type": self.change_type,
            "added": list(self.added),
            "removed": list(self.removed),
            "changed": list(self.changed),
            "renamed": list(self.renamed) if self.renamed else None,
            "needs_person": self.needs_person,
            "reasons": list(self.reasons),
        }


def _is_widening(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """integer -> decimal with every other field unchanged."""
    if old["type"] != "integer" or new["type"] != "decimal":
        return False
    return {k: v for k, v in old.items() if k != "type"} == {
        k: v for k, v in new.items() if k != "type"
    }


def diff(previous: Sequence[Column] | None, new: Sequence[Column]) -> Change:
    if previous is None:
        return Change("first_version", needs_person=False)

    old = {d["source_name"]: d for d in canonical_design(previous)}
    cur = {d["source_name"]: d for d in canonical_design(new)}
    added = tuple(sorted(cur.keys() - old.keys()))
    removed = tuple(sorted(old.keys() - cur.keys()))
    changed = tuple(sorted(n for n in old.keys() & cur.keys() if old[n] != cur[n]))

    if not (added or removed or changed):
        return Change(None, needs_person=False)

    renamed: tuple[str, str] | None = None
    if (
        len(added) == 1
        and len(removed) == 1
        and not changed
        and old[removed[0]]["meaning"] == cur[added[0]]["meaning"]
        and old[removed[0]]["type"] == cur[added[0]]["type"]
    ):
        change_type = "column_renamed"
        renamed = (removed[0], added[0])
    elif added and not removed and not changed:
        change_type = "column_added"
    elif removed and not added and not changed:
        change_type = "column_removed"
    elif not added and not removed and all(_is_widening(old[n], cur[n]) for n in changed):
        change_type = "type_widened"
    else:
        change_type = "other"

    reasons: list[str] = []
    if change_type == "other":
        reasons.append(
            "the change is not a simple add, remove, rename or integer-to-decimal widening"
        )
    if change_type != "column_renamed":
        dropped = [n for n in removed if not old[n]["can_be_empty"]]
        if dropped:
            reasons.append(
                "removes column(s) that were not allowed to be empty: " + ", ".join(dropped)
            )

    # The ID is the set of ID columns. A renamed ID column is still the same ID.
    rename_map = {renamed[0]: renamed[1]} if renamed else {}
    old_ids = {rename_map.get(n, n) for n, d in old.items() if d["part_of_id"]}
    new_ids = {n for n, d in cur.items() if d["part_of_id"]}
    if old_ids != new_ids:
        reasons.append(
            "changes which columns form the ID: "
            f"{sorted(old_ids) or 'none'} -> {sorted(new_ids) or 'none'}"
        )

    return Change(
        change_type,
        needs_person=bool(reasons),
        reasons=tuple(reasons),
        added=added,
        removed=removed,
        changed=changed,
        renamed=renamed,
    )
