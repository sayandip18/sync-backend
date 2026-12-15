"""Free the disk space of old clean tables. Shows what it would do unless --apply is given.

    python scripts/prune_versions.py --keep 2            # dry run, uses DATABASE_URL
    python scripts/prune_versions.py --keep 2 --apply

Kept for every dataset: the active version, the one before it (rollback needs it), the newest --keep
builds, and any version being built. Version records are never touched, so a pruned version can be built
again; until then reading it answers 409 `not_built`. Nothing runs this automatically.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.db.repositories import builds  # noqa: E402


def prune(conn: psycopg.Connection, keep: int, apply: bool) -> list[dict[str, Any]]:
    """The old builds found, each with `dropped`: False in a dry run, or if it was in use just then."""
    found = builds.prunable_clean_tables(conn, keep)
    for t in found:
        t["dropped"] = apply and builds.drop_clean_table(conn, t["id"], keep)
    return found


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--keep", type=int, required=True, help="newest builds to keep per dataset (at least 1)")
    ap.add_argument("--apply", action="store_true", help="really drop the tables")
    args = ap.parse_args()
    if args.keep < 1:
        ap.error("--keep must be at least 1")
    with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
        found = prune(conn, args.keep, args.apply)
    for t in found:
        state = "dropped" if t["dropped"] else ("in use, skipped" if args.apply else "would drop")
        print(f"{state}: {t['tenant_id']} {t['dataset']} v{t['version']} ({t['bytes'] / 1e6:.1f} MB)")
    total = sum(t["bytes"] for t in found if t["dropped"] or not args.apply) / 1e6
    print(f"{total:.1f} MB {'freed' if args.apply else 'would be freed; add --apply to do it'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
