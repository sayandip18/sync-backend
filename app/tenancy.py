"""Who is calling. The only place a TenantContext is created is the auth dependency (api/deps.py).

Repositories and services take a TenantContext, so a query cannot be written without a tenant
(AGENTS.md safety rule 3).
"""

from __future__ import annotations

import hmac
import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str


class TenantDirectory:
    """API key -> tenant, loaded once from the tenants file (path comes from the environment)."""

    def __init__(self, key_to_tenant: dict[str, str]) -> None:
        self._keys = key_to_tenant

    @classmethod
    def load(cls, path: Path) -> TenantDirectory:
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def tenant_for(self, presented: str | None) -> str | None:
        """Constant-time comparison against every key, so timing does not reveal a near miss."""
        candidate = (presented or "").encode("utf-8")
        found: str | None = None
        for key, tenant in self._keys.items():
            if hmac.compare_digest(key.encode("utf-8"), candidate) and presented:
                found = tenant
        return found
