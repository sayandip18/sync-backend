"""App factory. Routers, middleware and error handlers are added as the phases land."""

from __future__ import annotations

from fastapi import FastAPI

from app.config import get_settings
from app.logging import configure_logging


def create_app() -> FastAPI:
    configure_logging(get_settings().log_level)
    return FastAPI(title="SchoolSync", version="1.0.0")


app = create_app()
