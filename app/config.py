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
    # Slow requests, per process (see app/services/limits.py). Checks have their own connections.
    check_max_concurrent: int = 3
    check_max_per_tenant: int = 1
    check_timeout_seconds: int = 300
    aggregate_max_concurrent: int = 3
    aggregate_timeout_seconds: int = 60
    activation_max_waiting: int = 10
    activation_wait_seconds: float = 60
    # Optional Redis: makes the slow-request limits hold across processes. Unset, or down, the service
    # counts in each process's own memory (see app/infra/redis.py).
    redis_url: str | None = None
    redis_key_prefix: str = "schoolsync"
    redis_timeout_seconds: float = 0.25
    redis_cooloff_seconds: float = 5  # after a failed call, skip Redis for this long
    cache_ttl_seconds: int = 3600  # cached profiles and join results (keys already change with the data)
    # On shutdown, builds still running after this long are cancelled and queued again.
    shutdown_grace_seconds: float = 30


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # database_url is read from the environment
