"""Time the heavy paths on the full Green Valley seed (DESIGN 10). Not part of `make test`.

    python scripts/benchmark.py            # uses DATABASE_URL (run `make migrate seed` first)

Runs the term 1 attendance suggestion for each tenant, approves if needed, builds, and prints the
seconds for each phase. Build step timings are in the service log ("build step" lines).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from tests.support import Api, build  # noqa: E402


def add_scaled_copy(dsn: str, copies: int) -> str:
    """Green Valley attendance x `copies` as a new dataset, with IDs shifted so every copy is unique."""
    import psycopg

    name = f"zz_scale_{copies}x"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DELETE FROM raw_records WHERE tenant_id = 'green_valley' AND dataset = %s", (name,))
        conn.execute(
            "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
            "SELECT tenant_id, %s, 'copy_' || k || '.csv', source_row, "
            "jsonb_set(row_data, '{Roll_No}', "
            "to_jsonb(lpad(((row_data->>'Roll_No')::int + k * 10000)::text, 6, '0'))) "
            "FROM raw_records, generate_series(0, %s - 1) AS k "
            "WHERE tenant_id = 'green_valley' AND dataset = 'attendance'",
            (name, copies),
        )
        conn.execute("ANALYZE raw_records")
    return name


def main() -> int:
    dsn = os.environ["DATABASE_URL"]
    scale = int(sys.argv[sys.argv.index("--scale") + 1]) if "--scale" in sys.argv else 0
    app = create_app(Settings(database_url=dsn))
    with TestClient(app) as client:
        if scale:
            dataset = add_scaled_copy(dsn, scale)
            api = Api(client, "green_valley")
            cols = json.loads((ROOT / "suggestions" / "term_1" / "green_valley_attendance.json").read_text())[
                "columns"
            ]
            t = time.perf_counter()
            res = api.suggest(dataset, cols)
            check_s = time.perf_counter() - t
            t = time.perf_counter()
            job = build(api, dataset, res["version"], timeout=1800)
            print(
                f"{scale}x attendance rows={job['rows_received']:>9,} check={check_s:6.1f}s "
                f"build={time.perf_counter() - t:6.1f}s loaded={job['rows_loaded']:,} status={job['status']}"
            )
            return 0
        for tenant, dataset in [("green_valley", "attendance"), ("sunrise", "attendance")]:
            api = Api(client, tenant)
            cols = json.loads((ROOT / "suggestions" / "term_1" / f"{tenant}_{dataset}.json").read_text())[
                "columns"
            ]
            t = time.perf_counter()
            res = api.suggest(dataset, cols)
            check_s = time.perf_counter() - t
            if res["version"] is None:
                res = api.approve(res["suggestion_id"])
            t = time.perf_counter()
            job = build(api, dataset, res["version"], timeout=300)
            build_s = time.perf_counter() - t
            print(
                f"{tenant:13s} {dataset:11s} rows={job['rows_received']:>7,} "
                f"check={check_s:5.1f}s build={build_s:5.1f}s status={job['status']}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
