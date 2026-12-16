"""Optional Redis. Nothing in the service needs it for correctness: without it, or when it is down, every
user of this module falls back to what the service did before (PostgreSQL, or the process's own memory).

Two rules keep a Redis outage from becoming a service outage:
  * Every call has a short timeout (a hung Redis must not hold request threads).
  * After a failure the circuit stays open for a few seconds, so requests skip Redis at once instead of each
    waiting out its own timeout.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any, TypeVar

import redis

log = logging.getLogger(__name__)
T = TypeVar("T")


class RedisUnavailable(Exception):
    """Redis could not be used right now. Callers fall back; they never show this to a client."""


class RedisGate:
    """The one door to Redis: timeouts come from the client, the circuit breaker from here."""

    def __init__(self, client: Any, prefix: str = "schoolsync", cooloff_seconds: float = 5) -> None:
        self.client, self.prefix, self.cooloff = client, prefix, cooloff_seconds
        self._lock = threading.Lock()
        self._open_until = 0.0  # monotonic time before which Redis is not tried

    def key(self, *parts: str) -> str:
        return ":".join((self.prefix, *parts))

    def call(self, fn: Callable[[Any], T]) -> T:
        """Run fn(client). Raises RedisUnavailable if the circuit is open or the call fails."""
        if time.monotonic() < self._open_until:
            raise RedisUnavailable("circuit open")
        try:
            result = fn(self.client)
        except redis.RedisError as e:
            self._trip(e)
            raise RedisUnavailable(str(e)) from e
        if self._open_until:
            self._close()
        return result

    def _trip(self, e: Exception) -> None:
        with self._lock:
            first = not self._open_until
            self._open_until = time.monotonic() + self.cooloff
        if first:  # one line per outage, not one per request
            log.warning("redis unavailable, falling back to in-process behaviour", exc_info=e)

    def _close(self) -> None:
        with self._lock:
            was_open, self._open_until = bool(self._open_until), 0.0
        if was_open:
            log.info("redis is back")

    def close(self) -> None:
        try:
            self.client.close()
        except redis.RedisError:
            pass


def create_gate(url: str, prefix: str, timeout_seconds: float, cooloff_seconds: float) -> RedisGate:
    """A lazy client: it connects on first use, so a Redis that is down at start does not stop the app."""
    client = redis.Redis.from_url(
        url,
        socket_timeout=timeout_seconds,
        socket_connect_timeout=timeout_seconds,
        decode_responses=True,
        health_check_interval=30,
    )
    return RedisGate(client, prefix, cooloff_seconds)
