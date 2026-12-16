"""Where "how many slow requests are running" is kept: in this process, or shared through Redis.

A backend only answers "may this group start one more?" (`try_acquire`) and takes the place back
(`release`). Waiting, queue limits and the 503 live in app.services.limits.Limiter, the same for all.
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from collections import Counter
from typing import Any, Protocol

from app.infra.redis import RedisGate, RedisUnavailable

log = logging.getLogger(__name__)


class SlotBackend(Protocol):
    def try_acquire(self, group: str) -> Any | None:
        """A token if there was room (and the place is now taken), else None. Never blocks for long."""

    def release(self, group: str, token: Any) -> None: ...


class LocalSlots:
    """Counts in this process's memory. The default, and the fallback when Redis is down."""

    def __init__(self, total: int, per_group: int) -> None:
        self.total, self.per_group = total, per_group
        self._lock = threading.Lock()
        self._running: Counter[str] = Counter()

    def try_acquire(self, group: str) -> object | None:
        with self._lock:
            if self._running.total() >= self.total or self._running[group] >= self.per_group:
                return None
            self._running[group] += 1
            return True

    def release(self, group: str, token: object) -> None:
        with self._lock:
            self._running[group] -= 1


# Atomic: expire stale holders, check both limits, take the place. Scores are expiry times (ms), so a
# process that dies while holding a place gives it back when its lease runs out.
_ACQUIRE = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[1]) then return 0 end
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then return 0 end
local expires = now + tonumber(ARGV[4])
redis.call('ZADD', KEYS[1], expires, ARGV[3])
redis.call('ZADD', KEYS[2], expires, ARGV[3])
redis.call('PEXPIRE', KEYS[1], ARGV[4])
redis.call('PEXPIRE', KEYS[2], ARGV[4])
return 1
"""


class RedisSlots:
    """Counts shared by every process that uses the same Redis, so the limits hold for the whole fleet.

    `lease_seconds` must be longer than the longest a place is legitimately held (the request's own
    timeout plus a margin). Too short and a slow request loses its place and the limit can be exceeded;
    too long and a crashed process keeps a place for that long.
    """

    def __init__(self, gate: RedisGate, name: str, total: int, per_group: int, lease_seconds: float) -> None:
        self.gate, self.total, self.per_group = gate, total, per_group
        self.lease_ms = int(lease_seconds * 1000)
        # {name} is a hash tag: both keys land on one shard, which a multi-key script needs on a cluster.
        base = gate.key("{" + re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") + "}")
        self._total_key, self._group_prefix = f"{base}:total", f"{base}:group:"
        self._acquire = gate.client.register_script(_ACQUIRE)

    def try_acquire(self, group: str) -> str | None:
        token = uuid.uuid4().hex
        ok = self.gate.call(
            lambda _c: self._acquire(
                keys=[self._total_key, self._group_prefix + group],
                args=[self.total, self.per_group, token, self.lease_ms],
            )
        )
        return token if ok else None

    def release(self, group: str, token: str) -> None:
        def drop(c: Any) -> None:
            pipe = c.pipeline(transaction=False)
            pipe.zrem(self._total_key, token)
            pipe.zrem(self._group_prefix + group, token)
            pipe.execute()

        self.gate.call(drop)


class ResilientSlots:
    """Prefers the shared counts; when Redis is unusable, uses this process's own. The service is then as
    it was before Redis: limits per process, still safe, just not fleet-wide."""

    def __init__(self, shared: SlotBackend, local: SlotBackend) -> None:
        self.shared, self.local = shared, local

    def try_acquire(self, group: str) -> tuple[SlotBackend, Any] | None:
        try:
            token = self.shared.try_acquire(group)
            backend: SlotBackend = self.shared
        except RedisUnavailable:
            token = self.local.try_acquire(group)
            backend = self.local
        return None if token is None else (backend, token)

    def release(self, group: str, token: tuple[SlotBackend, Any]) -> None:
        backend, inner = token
        try:
            backend.release(group, inner)
        except RedisUnavailable:
            # The place frees itself when its lease runs out.
            log.warning("could not give a shared place back; its lease will expire")
