"""Many school groups at once, against a real server on a throwaway database. Not part of `make test`.

    python scripts/loadtest.py --workers 2                       # 50 groups, 3 of them 25x bigger
    python scripts/loadtest.py --groups 50 --rows 250000 ...     # needs the disk space: see below
    python scripts/loadtest.py --processes 2 --repeats 2 --redis redis://localhost:6379/0

--processes starts that many API servers on one database (the limits are per process without Redis).
--repeats makes every group check and join again that many times (what the caches are for).
--redis gives every server that REDIS_URL (use a URL nothing listens on to see the fallback).

Every group checks two suggestions, builds both and checks a join, all at the same time, while readers
page through one finished dataset. Prints how long the round took, how quick reads stayed, how many
checks and join scans PostgreSQL ran at the same time (most, and most for one group), and every status
code seen. 503 is expected when a limit is reached (the client waits and retries); 500 never is.

Needs DATABASE_URL (same server, only to create and drop the database `schoolsync_loadtest`). Allow about
1 KB of disk per row in total.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.db.migrate import migrate  # noqa: E402
from scripts.run_public_tests import _free_port, _wait_up  # noqa: E402
from tests.support import RAW_DDL, col  # noqa: E402

DB = "schoolsync_loadtest"
STUDENTS = [col("Roll_No", "student_id", pid=True), col("Name", "student_name")]
ATTENDANCE = [
    col("Roll_No", "student_id", pid=True),
    col("Date", "date", "date", pid=True, format="DD/MM/YYYY"),
    col("Status", "attendance_status"),
]


class Stats:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.codes: Counter[tuple[str, int]] = Counter()
        self.seconds: defaultdict[str, list[float]] = defaultdict(list)

    def add(self, what: str, code: int, seconds: float) -> None:
        with self.lock:
            self.codes[what, code] += 1
            self.seconds[what].append(seconds)


class Sampler:
    """Looks at pg_stat_activity many times a second: how many profile scans and join scans run at once,
    in all server processes together. The limits are meant to cap exactly this."""

    KINDS = {
        "checks": 'CREATE TEMP TABLE "prof_rows"%',
        "joins": "WITH lc AS (SELECT%",
    }

    def __init__(self, dsn: str) -> None:
        self.dsn, self.stop = dsn, threading.Event()
        self.most: Counter[str] = Counter()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        with psycopg.connect(self.dsn, autocommit=True) as c:
            while not self.stop.wait(0.05):
                for kind, like in self.KINDS.items():
                    n = c.execute(
                        "SELECT count(*) FROM pg_stat_activity WHERE state = 'active' AND query LIKE %s "
                        "AND pid <> pg_backend_pid()",
                        (like,),
                    ).fetchone()[0]  # type: ignore[index]
                    self.most[kind] = max(self.most[kind], n)

    def __enter__(self) -> Sampler:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.thread.join()


def load_rows(dsn: str, sizes: dict[str, int]) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(RAW_DDL)
        for tenant, n in sizes.items():
            students = max(20, n // 125)
            c.execute(
                "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                "SELECT %s, 'students', 's.csv', g + 1, "
                "jsonb_build_object('Roll_No', lpad(g::text, 6, '0'), 'Name', 'n' || g) "
                "FROM generate_series(0, %s - 1) g",
                (tenant, students),
            )
            c.execute(
                "INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                "SELECT %s, 'attendance', 'a.csv', g + 1, "
                "jsonb_build_object('Roll_No', lpad((g %% %s)::text, 6, '0'), "
                "'Date', to_char(date '2026-01-01' + (g / %s), 'DD/MM/YYYY'), 'Status', 'P') "
                "FROM generate_series(0, %s - 1) g",
                (tenant, students, students, n),
            )
        c.execute("VACUUM ANALYZE raw_records")


class Group:
    def __init__(self, http: httpx.Client, tenant: str, stats: Stats) -> None:
        self.http, self.tenant, self.stats = http, tenant, stats

    def call(self, what: str, method: str, path: str, body: Any = None) -> dict[str, Any]:
        while True:
            t = time.perf_counter()
            r = self.http.request(
                method, f"/v1/tenants/{self.tenant}{path}", json=body, headers={"X-Api-Key": self.tenant}
            )
            self.stats.add(what, r.status_code, time.perf_counter() - t)
            if r.status_code != 503:
                r.raise_for_status()
                return r.json()
            time.sleep(min(5, int(r.headers["retry-after"])))

    def round(self) -> None:
        for dataset, columns in (("students", STUDENTS), ("attendance", ATTENDANCE)):
            res = self.call("check", "POST", "/suggestions", {"dataset": dataset, "columns": columns})
            assert res["version"] == 1, res
            job = self.call("enqueue", "POST", f"/datasets/{dataset}/builds", {"version": 1})["job_id"]
            while (j := self.call("job", "GET", f"/jobs/{job}"))["status"] in ("queued", "running"):
                time.sleep(0.5)
            assert j["status"] == "succeeded", j
        sides = [{"dataset": d, "column": "student_id"} for d in ("attendance", "students")]
        join = self.call("join", "POST", "/joins/check", {"left": sides[0], "right": sides[1]})
        assert join["decision"] == "safe", join

    def again(self) -> None:
        """The same questions asked again: what a person does when re-checking before approving."""
        for dataset, columns in (("students", STUDENTS), ("attendance", ATTENDANCE)):
            self.call("recheck", "POST", "/suggestions", {"dataset": dataset, "columns": columns})
        sides = [{"dataset": d, "column": "student_id"} for d in ("attendance", "students")]
        self.call("rejoin", "POST", "/joins/check", {"left": sides[0], "right": sides[1]})


def run(urls: list[str], sizes: dict[str, int], repeats: int) -> Stats:
    stats = Stats()
    limits = httpx.Limits(max_connections=200)
    clients = [httpx.Client(base_url=u, timeout=600, limits=limits) for u in urls]
    http = clients[0]
    try:
        Group(http, "reader", Stats()).round()  # a finished dataset to read from
        stop = threading.Event()

        def read() -> None:
            g, cursor = Group(http, "reader", stats), None
            while not stop.is_set():
                page = g.call("rows", "GET", f"/datasets/attendance/rows?cursor={cursor or ''}")
                cursor = page["next_cursor"]
                time.sleep(0.02)

        groups = [t for t in sizes if t != "reader"]

        def work(i: int, name: str) -> None:
            g = Group(clients[i % len(clients)], name, stats)  # groups spread over the processes
            g.round()
            for _ in range(repeats):
                g.again()

        with ThreadPoolExecutor(len(groups) + 4) as ex:
            readers = [ex.submit(read) for _ in range(4)]
            t = time.perf_counter()
            try:
                for f in [ex.submit(work, i, g) for i, g in enumerate(groups)]:
                    f.result()
            finally:
                stop.set()
            print(f"all {len(groups)} groups done in {time.perf_counter() - t:.1f} s")
            for f in readers:
                f.result()
    finally:
        for c in clients:
            c.close()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--groups", type=int, default=50)
    ap.add_argument("--rows", type=int, default=4_000, help="attendance rows of an ordinary group")
    ap.add_argument("--big-groups", type=int, default=3)
    ap.add_argument("--big-rows", type=int, default=100_000)
    ap.add_argument("--workers", type=int, default=2, help="BUILD_WORKER_THREADS")
    ap.add_argument("--processes", type=int, default=1, help="API servers on the one database")
    ap.add_argument("--repeats", type=int, default=0, help="times each group checks and joins again")
    ap.add_argument("--redis", default=None, help="REDIS_URL for every server (default: none)")
    args = ap.parse_args()

    sizes = {f"g{i:02d}": args.big_rows if i < args.big_groups else args.rows for i in range(args.groups)}
    sizes["reader"] = args.rows
    admin_dsn = os.environ["DATABASE_URL"]
    dsn = make_conninfo(admin_dsn, dbname=DB)
    name = sql.Identifier(DB)
    with psycopg.connect(admin_dsn, autocommit=True) as admin, tempfile.TemporaryDirectory() as tmp:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {d} WITH (FORCE)").format(d=name))
        admin.execute(sql.SQL("CREATE DATABASE {d}").format(d=name))
        servers: list[subprocess.Popen[bytes]] = []
        try:
            migrate(dsn)
            load_rows(dsn, sizes)
            tenants, log = Path(tmp) / "tenants.json", Path(tmp) / "server.log"
            tenants.write_text(json.dumps({t: t for t in sizes}))
            env = {
                **os.environ,
                "DATABASE_URL": dsn,
                "TENANTS_FILE": str(tenants),
                "BUILD_WORKER_THREADS": str(args.workers),
            }
            env.pop("REDIS_URL", None)
            if args.redis:
                env["REDIS_URL"] = args.redis
            urls = []
            with log.open("w") as out:
                for _ in range(args.processes):
                    port = _free_port()
                    cmd = [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port)]
                    servers.append(
                        subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
                    )
                    urls.append(f"http://127.0.0.1:{port}")
                for u in urls:
                    _wait_up(f"{u}/openapi.json")
                with Sampler(dsn) as sampler:
                    stats = run(urls, sizes, args.repeats)
                for srv in servers:
                    srv.terminate()
                for srv in servers:
                    srv.wait(timeout=60)
        finally:
            for srv in servers:
                if srv.poll() is None:
                    srv.kill()
                    srv.wait()
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {d} WITH (FORCE)").format(d=name))
    print(f"most at once in PostgreSQL: {dict(sampler.most)}  ({args.processes} process(es))")
    for what, s in stats.seconds.items():
        s.sort()
        codes = {code: n for (w, code), n in sorted(stats.codes.items()) if w == what}
        p50, p95, top = (x * 1000 for x in (statistics.median(s), s[int(len(s) * 0.95)], s[-1]))
        print(f"{what:8s} p50={p50:8.0f} ms  p95={p95:8.0f} ms  max={top:8.0f} ms  {codes}")
    return 1 if any(code >= 500 and code != 503 for _, code in stats.codes) else 0


if __name__ == "__main__":
    sys.exit(main())
