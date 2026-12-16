"""RedisSlots against a real Redis. Skipped unless TEST_REDIS_URL is set (never uses REDIS_URL)."""

from __future__ import annotations

import os
import threading
import time
import uuid

import pytest
import redis as redis_lib

from app.api.errors import Busy
from app.infra.redis import RedisGate, create_gate
from app.infra.slots import LocalSlots, RedisSlots, ResilientSlots
from app.services.limits import Limiter

URL = os.environ.get("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_REDIS_URL is not set")


@pytest.fixture
def gate():
    g = create_gate(URL, f"test-{uuid.uuid4().hex[:8]}", 0.5, 0.2)
    yield g
    for k in g.client.scan_iter(match=g.prefix + ":*"):
        g.client.delete(k)
    g.close()


def slots(gate: RedisGate, total: int, per_group: int, lease: float = 30) -> RedisSlots:
    return RedisSlots(gate, "checks", total, per_group, lease)


def test_limits_hold_across_two_independent_limiters(gate) -> None:
    a = Limiter("checks", 2, 1, backend=slots(gate, 2, 1))
    b = Limiter("checks", 2, 1, backend=slots(gate, 2, 1))  # a second process
    with a.slot("g"):
        with pytest.raises(Busy), b.slot("g"):
            pass
        with b.slot("h"):
            with pytest.raises(Busy), a.slot("i"):
                pass
    with b.slot("g"):  # everything was given back
        pass


def test_groups_do_not_share_places_across_prefixes(gate) -> None:
    other = create_gate(URL, gate.prefix + "-other", 0.5, 0.2)
    try:
        with Limiter("c", 1, 1, backend=slots(gate, 1, 1)).slot("g"):
            with Limiter("c", 1, 1, backend=slots(other, 1, 1)).slot("g"):
                pass
    finally:
        other.close()


def test_a_crashed_holder_gives_its_place_back_when_the_lease_runs_out(gate) -> None:
    s = slots(gate, 1, 1, lease=0.3)
    token = s.try_acquire("g")
    assert token is not None
    assert s.try_acquire("g") is None  # held; the holder "crashes" and never releases
    time.sleep(0.4)
    assert s.try_acquire("g") is not None


def test_concurrent_acquires_never_exceed_the_limit(gate) -> None:
    s = slots(gate, 3, 3)
    won: list[object] = []
    lock = threading.Lock()

    def grab() -> None:
        t = s.try_acquire("g")
        if t is not None:
            with lock:
                won.append(t)

    threads = [threading.Thread(target=grab) for _ in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 3


def test_a_waiter_gets_a_place_another_limiter_frees(gate) -> None:
    a = Limiter("checks", 1, 1, backend=slots(gate, 1, 1))
    b = Limiter("checks", 1, 1, max_waiting=1, wait_seconds=5, backend=slots(gate, 1, 1), poll_seconds=0.05)
    got = threading.Event()

    def wait() -> None:
        with b.slot("x"):
            got.set()

    t = threading.Thread(target=wait)
    with a.slot("g"):
        t.start()
        assert not got.wait(0.2)
    assert got.wait(3)
    t.join()


def test_an_unreachable_redis_falls_back_to_local_counts() -> None:
    dead = create_gate("redis://127.0.0.1:1/0", "nope", 0.2, 30)
    lim = Limiter(
        "checks", 1, 1, backend=ResilientSlots(RedisSlots(dead, "checks", 1, 1, 30), LocalSlots(1, 1))
    )
    with lim.slot("g"):
        with pytest.raises(Busy), lim.slot("g"):
            pass
    with lim.slot("g"):
        pass
    dead.close()


def test_the_script_uses_one_key_slot_for_a_cluster(gate) -> None:
    s = slots(gate, 1, 1)
    assert s._total_key.split("{")[1].split("}")[0] == "checks"
    assert s._group_prefix.split("{")[1].split("}")[0] == "checks"
    assert isinstance(gate.client, redis_lib.Redis)
