"""Places for slow work: a total, a limit per group, and a short bounded queue."""

from __future__ import annotations

import threading
import time

import pytest

from app.api.errors import Busy
from app.services.limits import Limiter


def test_one_group_cannot_take_every_place() -> None:
    lim = Limiter("checks", total=3, per_group=1)
    with lim.slot("a"):
        with pytest.raises(Busy), lim.slot("a"):
            pass
        with lim.slot("b"), lim.slot("c"):
            with pytest.raises(Busy), lim.slot("d"):
                pass  # the total is used up
        with lim.slot("d"):
            pass  # places come back


def test_a_place_comes_back_when_the_work_fails() -> None:
    lim = Limiter("checks", total=1, per_group=1)
    with pytest.raises(ValueError), lim.slot("a"):
        raise ValueError
    with lim.slot("a"):
        pass


def test_a_waiter_gets_the_place_as_soon_as_it_is_free() -> None:
    lim = Limiter("checks", total=1, per_group=1, max_waiting=1, wait_seconds=5)
    got = threading.Event()

    def wait() -> None:
        with lim.slot("b"):
            got.set()

    t = threading.Thread(target=wait)
    with lim.slot("a"):
        t.start()
        assert not got.wait(0.1)
    assert got.wait(2)
    t.join()


def test_waiting_ends_in_busy_and_one_group_cannot_fill_the_queue() -> None:
    lim = Limiter("checks", total=1, per_group=1, max_waiting=3, max_waiting_per_group=1, wait_seconds=0.5)
    errors: list[Exception] = []

    def wait() -> None:
        try:
            with lim.slot("a"):
                pass
        except Busy as e:
            errors.append(e)

    with lim.slot("a"):
        t = threading.Thread(target=wait)
        t.start()
        while not lim._waiting["a"]:
            time.sleep(0.01)
        started = time.monotonic()
        with pytest.raises(Busy), lim.slot("a"):
            pass
        assert time.monotonic() - started < 0.3  # refused at once, not after the wait
        t.join()
    assert len(errors) == 1 and errors[0].retry_after > 0
    assert lim._waiting["a"] == 0
