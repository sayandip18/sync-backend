"""In-process build workers. Jobs live in PostgreSQL (no external queue); threads poll for them.

A production system would use a real queue (see the ADR); this keeps the service runnable with only
Python and PostgreSQL while still being fair across tenants and bounded per tenant.
"""

from __future__ import annotations

import logging
import threading

from psycopg_pool import ConnectionPool

from app.db.repositories import builds
from app.logging import tenant_var
from app.services.builds import BuildService

log = logging.getLogger(__name__)
POLL_SECONDS = 0.5


class JobRunner:
    def __init__(
        self, pool: ConnectionPool, service: BuildService, threads: int, per_tenant_cap: int
    ) -> None:
        self.pool, self.service = pool, service
        self.threads_n, self.cap = threads, per_tenant_cap
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        self.service.recover()
        for n in range(self.threads_n):
            t = threading.Thread(target=self._loop, name=f"build-worker-{n}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        for t in self._threads:
            t.join(timeout=30)

    def _claim(self) -> dict | None:
        with self.pool.connection() as conn:
            return builds.claim_job(conn, self.cap)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._claim()
            except Exception as e:  # a database blip must not kill the worker
                log.error("could not claim a job", exc_info=e)
                self._stop.wait(2)
                continue
            if job is None:
                self._wake.wait(POLL_SECONDS)
                self._wake.clear()
                continue
            tenant_var.set(job["tenant_id"])
            self.service.run_job(job)
            tenant_var.set("-")
