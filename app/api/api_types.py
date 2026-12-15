"""Small value types passed from routers to services (keeps services free of request models)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SideSpec:
    dataset: str
    column: str  # a meaning
    version: int | None
