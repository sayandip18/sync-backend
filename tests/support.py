"""Shared helpers for the integration tests (importable as tests.support)."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
KEYS = {t: k for k, t in json.loads((ROOT / "seed" / "tenants.json").read_text()).items()}
GV, SR = "green_valley", "sunrise"

# Same DDL as seed/load_seed.py: the test database is separate, so the fixture creates the table the
# way the seed script would, after the migrations ran (DESIGN 11, Fixtures).
RAW_DDL = """
CREATE TABLE IF NOT EXISTS raw_records (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    dataset      TEXT        NOT NULL,
    source_file  TEXT        NOT NULL,
    source_row   INTEGER     NOT NULL,
    row_data     JSONB       NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS raw_records_tenant_dataset_idx
    ON raw_records (tenant_id, dataset, source_file, source_row);
"""


class Api:
    """A tenant-scoped client over the in-process app (paths are relative to /v1/tenants/{tenant})."""

    def __init__(self, client: TestClient, tenant: str, key: str | None = None) -> None:
        self.c, self.tenant = client, tenant
        self.headers = {"X-Api-Key": KEYS[tenant] if key is None else key}

    def _url(self, path: str) -> str:
        return f"/v1/tenants/{self.tenant}{path}"

    def get(self, path: str, **kw):
        return self.c.get(self._url(path), headers=self.headers, **kw)

    def post(self, path: str, json=None, **kw):
        return self.c.post(self._url(path), json=json, headers=self.headers, **kw)

    def suggest(self, dataset: str, columns: list[dict], expect: int = 201) -> dict:
        r = self.post("/suggestions", {"dataset": dataset, "columns": columns})
        assert r.status_code == expect, (r.status_code, r.text[:600])
        return r.json()

    def approve(self, sid: str, columns: list[dict] | None = None, expect: int = 200) -> dict:
        body: dict = {"approved_by": "tests"}
        if columns is not None:
            body["columns"] = columns
        r = self.post(f"/suggestions/{sid}/approve", body)
        assert r.status_code == expect, (r.status_code, r.text[:600])
        return r.json()


def col(source: str, meaning: str, typ: str = "text", empty: bool = False, pid: bool = False, **extra):
    return {
        "source_name": source,
        "meaning": meaning,
        "type": typ,
        "can_be_empty": empty,
        "part_of_id": pid,
        "confidence": 0.9,
        **extra,
    }


def check(result: dict, name: str, column: str | None = None) -> dict | None:
    for c in result["checks"]:
        if c["check"] == name and c["column"] == column:
            return c
    return None


def build(api: Api, dataset: str, version: int, timeout: float = 60) -> dict:
    """Start a build and wait for it to finish (the worker threads run inside the test app)."""
    import time

    r = api.post(f"/datasets/{dataset}/builds", {"version": version})
    assert r.status_code == 202, (r.status_code, r.text[:400])
    job_id = r.json()["job_id"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = api.get(f"/jobs/{job_id}").json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.05)
    raise AssertionError(f"build of {dataset} v{version} did not finish in {timeout}s")


def all_pages(api: Api, dataset: str, version: int | None, kind: str = "rows", limit: int = 1000) -> list:
    out, cursor = [], None
    key = "rows" if kind == "rows" else "items"
    while True:
        params: dict = {"limit": limit}
        if version is not None:
            params["version"] = version
        if cursor:
            params["cursor"] = cursor
        r = api.get(f"/datasets/{dataset}/{kind}", params=params)
        assert r.status_code == 200, (r.status_code, r.text[:300])
        body = r.json()
        out.extend(body[key])
        cursor = body["next_cursor"]
        if not cursor:
            return out


def add_rows(dsn: str, tenant: str, dataset: str, rows: list) -> None:
    """Rows that arrive after a version was approved (a new file), as in term 2."""
    import psycopg
    from psycopg.types.json import Jsonb

    data = [(tenant, dataset, f, n, Jsonb(d)) for f, n, d in rows]
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
            "VALUES (%s, %s, %s, %s, %s)",
            data,
        )
