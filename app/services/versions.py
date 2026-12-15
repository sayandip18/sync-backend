"""Read side of versions."""

from __future__ import annotations

from typing import Any

from psycopg_pool import ConnectionPool

from app.api.errors import not_found
from app.db.repositories import raw, versions
from app.tenancy import TenantContext


class VersionService:
    def __init__(self, pool: ConnectionPool) -> None:
        self.pool = pool

    def list(self, ctx: TenantContext, dataset: str) -> dict[str, Any]:
        with self.pool.connection() as conn:
            if not raw.dataset_exists(conn, ctx, dataset):
                raise not_found(f"Dataset '{dataset}'")
            items = versions.list_versions(conn, ctx, dataset)
        return {
            "dataset": dataset,
            "versions": [
                {
                    "version": v["version"],
                    "change_type": v["change_type"],
                    "created_at": v["created_at"].isoformat(),
                }
                for v in items
            ],
        }

    def get(self, ctx: TenantContext, dataset: str, version: int) -> dict[str, Any]:
        with self.pool.connection() as conn:
            v = versions.get_version(conn, ctx, dataset, version)
        if v is None:
            raise not_found(f"Version {version} of dataset '{dataset}'")
        return {
            "dataset": dataset,
            "version": v["version"],
            "change_type": v["change_type"],
            "columns": v["design"],
            "created_at": v["created_at"].isoformat(),
        }
