from __future__ import annotations

import json
import logging

from app.logging import JsonFormatter, request_id_var, tenant_var


def test_log_line_is_json_with_request_id_and_tenant() -> None:
    request_id_var.set("req-1")
    tenant_var.set("green_valley")
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "hello %s", ("x",), None)
    rec.fields = {"job_id": "j1"}  # type: ignore[attr-defined]
    out = json.loads(JsonFormatter().format(rec))
    assert out["msg"] == "hello x"
    assert out["request_id"] == "req-1" and out["tenant"] == "green_valley"
    assert out["job_id"] == "j1"
