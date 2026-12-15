"""Request id and access log, as plain ASGI so streaming and errors behave."""

from __future__ import annotations

import logging
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.logging import request_id_var, tenant_var

log = logging.getLogger("app.access")
_SAFE_ID = re.compile(r"[A-Za-z0-9._\-]{1,100}")


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        incoming = headers.get(b"x-request-id", b"").decode("latin-1")
        # Accept the caller's id only if it is harmless to put in logs and headers.
        rid = incoming if _SAFE_ID.fullmatch(incoming) else uuid.uuid4().hex
        request_id_var.set(rid)
        tenant_var.set("-")
        started = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                hdrs = message.setdefault("headers", [])
                if not any(k.lower() == b"x-request-id" for k, _ in hdrs):  # a 500 sets its own
                    hdrs.append((b"x-request-id", rid.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            log.info(
                "request",
                extra={
                    "fields": {
                        "method": scope["method"],
                        "path": scope["path"],
                        "status": status,
                        "ms": round((time.perf_counter() - started) * 1000, 1),
                    }
                },
            )
