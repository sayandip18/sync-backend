"""Settings come from environment variables only (see .env.example). No secrets live in the repo."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    # A local .env is a convenience; real environment variables win.
    model_config = SettingsConfigDict(env_file=ROOT / ".env", extra="ignore")

    database_url: str
    tenants_file: Path = ROOT / "seed" / "tenants.json"
    log_level: str = "INFO"
    pool_min_size: int = 2
    pool_max_size: int = 10
    pool_timeout_seconds: float = 5  # then the request is answered 503 with Retry-After
    # Builds run in-process; this caps how many one tenant can run at once (ADR point 4).
    build_max_per_tenant: int = 1
    build_worker_threads: int = 2
    # On shutdown, builds still running after this long are cancelled and queued again.
    shutdown_grace_seconds: float = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # database_url is read from the environment
