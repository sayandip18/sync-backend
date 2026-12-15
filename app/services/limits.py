"""Room for slow work, shared out between school groups.

Some requests take seconds to minutes by contract (a check, a join, an activation that waits for a build).
Each kind gets a few places, with a limit per group, so one group's large files cannot use up the
connections and request threads everyone needs. A short queue absorbs bursts; beyond it the caller is
told to retry. The limits are per process: two processes allow twice as much.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from app.api.errors import Busy
from app.config import Settings


class Limiter:
    def __init__(
        self,
        what: str,
        total: int,
        per_group: int,
        max_waiting: int = 0,
        max_waiting_per_group: int = 3,  # with the one running: a group's four datasets at once
        wait_seconds: float = 0,
        retry_after: int = 30,
    ) -> None:
        self.what, self.total, self.per_group = what, total, per_group
        self.max_waiting, self.max_waiting_per_group = max_waiting, max_waiting_per_group
        self.wait_seconds, self.retry_after = wait_seconds, retry_after
        self._changed = threading.Condition()
        self._running: Counter[str] = Counter()
        self._waiting: Counter[str] = Counter()

    def _room(self, group: str) -> bool:
        return self._running.total() < self.total and self._running[group] < self.per_group

    def _busy(self) -> Busy:
        return Busy(
            f"Too many {self.what} are running right now. Nothing was changed; try again shortly.",
            retry_after=self.retry_after,
        )

    @contextmanager
    def slot(self, group: str) -> Iterator[None]:
        with self._changed:
            if not self._room(group):
                self._wait(group)
            self._running[group] += 1
        try:
            yield
        finally:
            with self._changed:
                self._running[group] -= 1
                self._changed.notify_all()

    def _wait(self, group: str) -> None:
        if self._waiting.total() >= self.max_waiting or self._waiting[group] >= self.max_waiting_per_group:
            raise self._busy()
        self._waiting[group] += 1
        try:
            deadline = time.monotonic() + self.wait_seconds
            while not self._room(group):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise self._busy()
                self._changed.wait(left)
        finally:
            self._waiting[group] -= 1


@dataclass(frozen=True)
class Limits:
    """Places plus queues add up to well under the 40 threads the framework runs requests on, so quick
    requests always find one."""

    checks: Limiter
    aggregates: Limiter  # joins and activation guards: full scans of clean tables
    activations: Limiter  # requests waiting for a build

    @classmethod
    def from_settings(cls, s: Settings) -> Limits:
        return cls(
            checks=Limiter(
                "suggestion checks",
                s.check_max_concurrent,
                s.check_max_per_tenant,
                max_waiting=6,
                wait_seconds=30,
            ),
            aggregates=Limiter(
                "join checks and activations",
                s.aggregate_max_concurrent,
                1,
                max_waiting=6,
                wait_seconds=15,
                retry_after=10,
            ),
            activations=Limiter("activations", s.activation_max_waiting, 2),
        )
