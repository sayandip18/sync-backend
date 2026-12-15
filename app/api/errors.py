"""Every error is application/problem+json with a message a person can act on (R18).

Stack traces go to the log only; the response carries the request id so support can find them.
"""

from __future__ import annotations

import logging
from typing import Any

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.logging import request_id_var

log = logging.getLogger(__name__)
PROBLEM_JSON = "application/problem+json"
TYPE_BASE = "https://schoolsync.example/problems/"

_TITLES = {
    400: "Bad request",
    401: "Authentication required",
    404: "Not found",
    405: "Method not allowed",
    409: "Conflict",
    422: "Invalid request",
    500: "Internal server error",
    503: "Busy, try again",
}


class ProblemError(Exception):
    """Raise from services and routers; the handler turns it into a problem+json response."""

    def __init__(
        self,
        status: int,
        code: str,
        detail: str,
        title: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.title = title or _TITLES.get(status, "Error")
        self.extra = extra or {}


def not_found(what: str) -> ProblemError:
    # Deliberately identical for "does not exist" and "belongs to another tenant" (R17).
    return ProblemError(404, "not_found", f"{what} was not found.")


class Busy(ProblemError):
    """Nothing is wrong with the request; there is no room for it right now. 503 with Retry-After."""

    def __init__(self, detail: str, code: str = "busy", retry_after: int = 5) -> None:
        super().__init__(503, code, detail)
        self.retry_after = retry_after


def problem_response(
    status: int,
    code: str,
    title: str,
    detail: str,
    extra: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    body: dict[str, Any] = {
        "type": TYPE_BASE + code,
        "title": title,
        "status": status,
        "detail": detail,
        "request_id": request_id_var.get(),
    }
    body.update(extra or {})
    return JSONResponse(
        body,
        status_code=status,
        media_type=PROBLEM_JSON,
        headers={"X-Request-ID": request_id_var.get(), **(headers or {})},
    )


def _validation_detail(exc: RequestValidationError) -> str:
    parts = []
    for err in exc.errors()[:10]:
        loc = ".".join(str(p) for p in err.get("loc", ()) if p != "body")
        parts.append(f"{loc}: {err.get('msg')}" if loc else str(err.get("msg")))
    return "; ".join(parts) or "The request is not valid."


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemError)
    async def _problem(_: Request, exc: ProblemError) -> JSONResponse:
        headers = {"Retry-After": str(exc.retry_after)} if isinstance(exc, Busy) else None
        return problem_response(exc.status, exc.code, exc.title, exc.detail, exc.extra, headers)

    @app.exception_handler(PoolTimeout)
    async def _pool_full(request: Request, exc: PoolTimeout) -> JSONResponse:
        log.warning("no database connection was free in time")
        return await _problem(request, Busy("The service is busy. Nothing was changed; try again shortly."))

    @app.exception_handler(psycopg.errors.QueryCanceled)
    async def _too_slow(request: Request, exc: psycopg.errors.QueryCanceled) -> JSONResponse:
        log.warning("a query hit its time limit", exc_info=exc)
        detail = "This took longer than the service allows, so it was stopped and nothing was changed."
        return await _problem(request, Busy(detail + " Try again when it is quieter.", "timed_out", 60))

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        code = "invalid_suggestion" if request.url.path.endswith("/suggestions") else "invalid_request"
        return problem_response(422, code, _TITLES[422], _validation_detail(exc))

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "http_error")
        detail = "The resource was not found." if exc.status_code == 404 else str(exc.detail)
        return problem_response(exc.status_code, code, _TITLES.get(exc.status_code, "Error"), detail)

    @app.exception_handler(Exception)
    async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled error", exc_info=exc)
        return problem_response(
            500,
            "internal_error",
            _TITLES[500],
            "Something went wrong on our side. Quote the request_id when you report it.",
        )
