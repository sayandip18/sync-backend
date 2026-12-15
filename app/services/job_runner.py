"""In-process build workers. Jobs live in PostgreSQL (no external queue); threads poll for them.

Any number of processes may run these workers against one database: a worker holds its job's lock for as
long as it works on it, so nobody else can mistake a live build for an abandoned one.
"""

from __future__ import annotations

import logging
import threading
import time

import psycopg

from app.db.repositories import builds
from app.logging import tenant_var
from app.services.builds import BuildService

log = logging.getLogger(__name__)
POLL_SECONDS = 0.5
RECOVER_EVERY_SECONDS = 30
RETRY_SECONDS = 2  # after a database error
CANCEL_SECONDS = 10  # how long a cancelled build may take to put its job back


class JobRunner:
    def __init__(
        self, service: BuildService, threads: int, per_tenant_cap: int, shutdown_grace: float = 30
    ) -> None:
        self.service = service
        self.threads_n, self.cap, self.grace = threads, per_tenant_cap, shutdown_grace
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._conns: dict[int, psycopg.Connection] = {}  # by worker number, so stop() can cancel
        self._recover_lock = threading.Lock()
        self._recover_at = 0.0

    def wake(self) -> None:
        self._wake.set()

    def start(self) -> None:
        self._stop.clear()
        self._recover_at = 0.0  # the first worker up recovers at once
        for n in range(self.threads_n):
            t = threading.Thread(target=self._loop, args=(n,), name=f"build-worker-{n}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        """Let running builds finish within the grace period, then cancel them and queue them again."""
        self._stop.set()
        self._wake.set()
        self._join(time.monotonic() + self.grace)
        deadline = time.monotonic() + CANCEL_SECONDS
        # Repeated: a cancel that lands between two statements does nothing.
        while any(t.is_alive() for t in self._threads) and time.monotonic() < deadline:
            for conn in list(self._conns.values()):
                try:
                    conn.cancel_safe(timeout=2)
                except psycopg.Error as e:
                    log.warning("could not cancel a build", exc_info=e)
            self._join(time.monotonic() + 0.5)
        self._threads.clear()

    def _join(self, deadline: float) -> None:
        for t in self._threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))

    def _recover_if_due(self, conn: psycopg.Connection) -> None:
        with self._recover_lock:
            if time.monotonic() < self._recover_at:
                return
            self._recover_at = time.monotonic() + RECOVER_EVERY_SECONDS
        self.service.recover(conn)

    def _loop(self, n: int) -> None:
        """Nothing that goes wrong in one job or one connection may end the thread."""
        while not self._stop.is_set():
            try:
                with self.service.connect() as conn:
                    self._conns[n] = conn
                    self._work(conn)
            except Exception as e:
                log.error("build worker lost its connection or could not record a job", exc_info=e)
                self._recover_at = 0.0  # the job it was running, if any, is free to pick up now
                self._stop.wait(RETRY_SECONDS)
            finally:
                self._conns.pop(n, None)
                tenant_var.set("-")

    def _work(self, conn: psycopg.Connection) -> None:
        while not self._stop.is_set():
            self._recover_if_due(conn)
            job = builds.claim_job(conn, self.cap)
            if job is None:
                self._wake.wait(POLL_SECONDS)
                self._wake.clear()
                continue
            tenant_var.set(job["tenant_id"])
            self.service.run_job(conn, job, self._stop.is_set)
            tenant_var.set("-")
