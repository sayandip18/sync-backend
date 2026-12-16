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
from typing import Any

from app.api.errors import Busy
from app.config import Settings
from app.infra.redis import RedisGate
from app.infra.slots import LocalSlots, RedisSlots, ResilientSlots, SlotBackend


class Limiter:
    """`backend` keeps the running counts (this process's memory by default, or shared through Redis). The
    waiting queue is always this process's own: what it protects is this process's request threads."""

    # How often a waiter looks again. Needed because a place freed in another process sends no signal.
    SHARED_POLL_SECONDS = 0.1

    def __init__(
        self,
        what: str,
        total: int,
        per_group: int,
        max_waiting: int = 0,
        max_waiting_per_group: int = 3,  # with the one running: a group's four datasets at once
        wait_seconds: float = 0,
        retry_after: int = 30,
        backend: SlotBackend | None = None,
        poll_seconds: float | None = None,
    ) -> None:
        self.what, self.total, self.per_group = what, total, per_group
        self.max_waiting, self.max_waiting_per_group = max_waiting, max_waiting_per_group
        self.wait_seconds, self.retry_after = wait_seconds, retry_after
        self.backend: SlotBackend = backend or LocalSlots(total, per_group)
        # None: wait for a local release to wake us (exact). A number: also look again this often.
        self.poll_seconds = poll_seconds
        self._changed = threading.Condition()
        self._freed = 0  # counts releases, so a release between "no room" and "wait" is not missed
        self._waiting: Counter[str] = Counter()

    def _busy(self) -> Busy:
        return Busy(
            f"Too many {self.what} are running right now. Nothing was changed; try again shortly.",
            retry_after=self.retry_after,
        )

    @contextmanager
    def slot(self, group: str) -> Iterator[None]:
        token = self._acquire(group)
        try:
            yield
        finally:
            self.backend.release(group, token)
            with self._changed:
                self._freed += 1
                self._changed.notify_all()

    def _acquire(self, group: str) -> Any:
        token = self.backend.try_acquire(group)
        if token is not None:
            return token
        return self._wait(group)

    def _wait(self, group: str) -> Any:
        with self._changed:
            if (
                self._waiting.total() >= self.max_waiting
                or self._waiting[group] >= self.max_waiting_per_group
            ):
                raise self._busy()
            self._waiting[group] += 1
        try:
            deadline = time.monotonic() + self.wait_seconds
            while True:
                with self._changed:
                    seen = self._freed
                token = self.backend.try_acquire(group)  # not under the lock: it may be a network call
                if token is not None:
                    return token
                left = deadline - time.monotonic()
                if left <= 0:
                    raise self._busy()
                with self._changed:
                    if self._freed == seen:
                        self._changed.wait(
                            left if self.poll_seconds is None else min(left, self.poll_seconds)
                        )
        finally:
            with self._changed:
                self._waiting[group] -= 1


@dataclass(frozen=True)
class Limits:
    """Places plus queues add up to well under the 40 threads the framework runs requests on, so quick
    requests always find one."""

    checks: Limiter
    aggregates: Limiter  # joins and activation guards: full scans of clean tables
    activations: Limiter  # requests waiting for a build

    @classmethod
    def from_settings(cls, s: Settings, gate: RedisGate | None = None) -> Limits:
        """With a Redis gate, the limits that protect PostgreSQL hold across every process. `activations`
        protects this process's request threads, so it always counts locally."""

        def backend(name: str, total: int, per_group: int, hold_seconds: float) -> SlotBackend | None:
            if gate is None:
                return None
            # A place is held for several statements, each with its own timeout: leave generous room.
            lease = 2 * hold_seconds + 60
            return ResilientSlots(
                RedisSlots(gate, name, total, per_group, lease), LocalSlots(total, per_group)
            )

        def poll(shared: SlotBackend | None) -> float | None:
            return None if shared is None else Limiter.SHARED_POLL_SECONDS

        checks = backend("checks", s.check_max_concurrent, s.check_max_per_tenant, s.check_timeout_seconds)
        aggregates = backend("aggregates", s.aggregate_max_concurrent, 1, s.aggregate_timeout_seconds)
        return cls(
            checks=Limiter(
                "suggestion checks",
                s.check_max_concurrent,
                s.check_max_per_tenant,
                max_waiting=6,
                wait_seconds=30,
                backend=checks,
                poll_seconds=poll(checks),
            ),
            aggregates=Limiter(
                "join checks and activations",
                s.aggregate_max_concurrent,
                1,
                max_waiting=6,
                wait_seconds=15,
                retry_after=10,
                backend=aggregates,
                poll_seconds=poll(aggregates),
            ),
            activations=Limiter("activations", s.activation_max_waiting, 2),
        )
