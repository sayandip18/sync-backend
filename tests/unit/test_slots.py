"""Shared slow-request limits: the circuit breaker, the fallback, and a Limiter on a shared backend."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest
import redis as redis_lib

from app.api.errors import Busy
from app.infra.redis import RedisGate, RedisUnavailable
from app.infra.slots import LocalSlots, ResilientSlots
from app.services.limits import Limiter


class DeadClient:
    calls = 0

    def ping(self) -> None:
        DeadClient.calls += 1
        raise redis_lib.ConnectionError("down")


class SharedFake:
    """Stands in for RedisSlots: counts kept outside any Limiter, so two Limiters share them."""

    def __init__(self, total: int, per_group: int) -> None:
        self._local = LocalSlots(total, per_group)
        self.down = False

    def try_acquire(self, group: str) -> Any:
        if self.down:
            raise RedisUnavailable("down")
        return self._local.try_acquire(group)

    def release(self, group: str, token: Any) -> None:
        if self.down:
            raise RedisUnavailable("down")
        self._local.release(group, token)


def test_failed_call_opens_the_circuit_and_later_calls_skip_redis() -> None:
    DeadClient.calls = 0
    gate = RedisGate(DeadClient(), cooloff_seconds=60)
    for _ in range(3):
        with pytest.raises(RedisUnavailable):
            gate.call(lambda c: c.ping())
    assert DeadClient.calls == 1  # the other two never reached the client


def test_circuit_closes_again_after_the_cooloff() -> None:
    DeadClient.calls = 0
    gate = RedisGate(DeadClient(), cooloff_seconds=0.05)
    with pytest.raises(RedisUnavailable):
        gate.call(lambda c: c.ping())
    time.sleep(0.1)
    with pytest.raises(RedisUnavailable):
        gate.call(lambda c: c.ping())
    assert DeadClient.calls == 2


def test_two_limiters_on_one_shared_backend_respect_one_limit() -> None:
    shared = SharedFake(total=2, per_group=1)
    a = Limiter("checks", 2, 1, backend=shared)  # "process A"
    b = Limiter("checks", 2, 1, backend=shared)  # "process B"
    with a.slot("g"):
        with pytest.raises(Busy), b.slot("g"):
            pass  # B sees A's running check for the same group
        with b.slot("h"):
            with pytest.raises(Busy), a.slot("i"):
                pass  # the total of 2 is used up across both


def test_a_waiter_sees_a_place_freed_by_another_process() -> None:
    shared = SharedFake(total=1, per_group=1)
    a = Limiter("checks", 1, 1, backend=shared)
    b = Limiter("checks", 1, 1, max_waiting=1, wait_seconds=5, backend=shared, poll_seconds=0.02)
    got = threading.Event()

    def wait() -> None:
        with b.slot("x"):
            got.set()

    t = threading.Thread(target=wait)
    with a.slot("g"):
        t.start()
        assert not got.wait(0.15)
    assert got.wait(2)
    t.join()


def test_when_redis_is_down_the_limiter_counts_locally() -> None:
    shared = SharedFake(total=1, per_group=1)
    shared.down = True
    lim = Limiter("checks", 1, 1, backend=ResilientSlots(shared, LocalSlots(1, 1)))
    with lim.slot("g"):
        with pytest.raises(Busy), lim.slot("g"):
            pass  # still limited, by this process's own count
    with lim.slot("g"):
        pass


def test_a_place_taken_in_redis_is_given_back_there_even_if_redis_then_fails() -> None:
    shared = SharedFake(total=1, per_group=1)
    lim = Limiter("checks", 1, 1, backend=ResilientSlots(shared, LocalSlots(1, 1)))
    with lim.slot("g"):
        shared.down = True  # fails while the work runs; release must not raise
    shared.down = False
    # (a real lease expires on its own; the fake keeps the place, which is what we can observe)
    with pytest.raises(Busy), lim.slot("g"):
        pass
