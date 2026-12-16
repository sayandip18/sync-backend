"""App factory: settings, pool, services, middleware and error handlers."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.errors import install_error_handlers
from app.api.middleware import RequestContextMiddleware
from app.api.routers import builds, joins, suggestions, versions
from app.config import Settings, get_settings
from app.db.pool import create_pool
from app.infra.cache import ResultCache
from app.infra.redis import RedisGate, create_gate
from app.logging import configure_logging
from app.services.activation import ActivationService
from app.services.builds import BuildService
from app.services.clean_data import CleanDataService
from app.services.job_runner import JobRunner
from app.services.joins import JoinService
from app.services.limits import Limits
from app.services.profile_cache import ProfileCache
from app.services.suggestions import SuggestionService
from app.services.versions import VersionService
from app.tenancy import TenantDirectory


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = create_pool(
            settings.database_url,
            settings.pool_min_size,
            settings.pool_max_size,
            settings.pool_timeout_seconds,
        )
        # Separate connections, so checks that take minutes leave the shared ones free.
        n = settings.check_max_concurrent
        check_pool = create_pool(
            settings.database_url, 1, n, settings.pool_timeout_seconds, settings.check_timeout_seconds
        )
        pool.open(wait=True)
        check_pool.open(wait=True)
        gate: RedisGate | None = None
        if settings.redis_url:
            gate = create_gate(
                settings.redis_url,
                settings.redis_key_prefix,
                settings.redis_timeout_seconds,
                settings.redis_cooloff_seconds,
            )
        limits = Limits.from_settings(settings, gate)
        cache = ResultCache(gate, settings.cache_ttl_seconds) if gate else None
        app.state.pool = pool
        app.state.tenants = TenantDirectory.load(settings.tenants_file)
        app.state.suggestions = SuggestionService(
            pool, check_pool, limits, ProfileCache(cache) if cache else None
        )
        app.state.versions = VersionService(pool)
        app.state.clean_data = CleanDataService(pool)
        app.state.joins = JoinService(pool, limits, settings.aggregate_timeout_seconds, cache)
        build_service = BuildService(pool, settings.database_url)
        runner = JobRunner(
            build_service,
            settings.build_worker_threads,
            settings.build_max_per_tenant,
            settings.shutdown_grace_seconds,
        )
        build_service.wake = runner.wake  # enqueue nudges a worker instead of waiting for the poll
        app.state.builds, app.state.runner = build_service, runner
        app.state.activation = ActivationService(
            pool,
            build_service,
            limits,
            settings.activation_wait_seconds,
            settings.aggregate_timeout_seconds,
        )
        runner.start()
        try:
            yield
        finally:
            runner.stop()
            check_pool.close()
            pool.close()
            if gate is not None:
                gate.close()

    app = FastAPI(title="SchoolSync", version="1.0.0", lifespan=lifespan)
    app.add_middleware(RequestContextMiddleware)
    install_error_handlers(app)
    for r in (suggestions.router, versions.router, builds.router, joins.router):
        app.include_router(r)
    return app


app = create_app()
