"""Taking an exclusive lock on a table people are reading, without making everyone queue.

A DROP or RENAME waits for running readers, and every later reader waits behind it. So we wait only
briefly, step aside to let the readers through, and try again.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

import psycopg

T = TypeVar("T")
LOCK_TIMEOUT = "2s"
PAUSE_SECONDS = 0.5


def with_short_locks(conn: psycopg.Connection, change: Callable[[], T], attempts: int) -> T:
    """Run `change` in a transaction (a savepoint, if one is open) that gives up its locks between tries.

    Raises psycopg.errors.LockNotAvailable when every attempt timed out; nothing is changed then.
    """
    for left in range(attempts - 1, -1, -1):
        try:
            with conn.transaction():
                conn.execute("SELECT set_config('lock_timeout', %s, true)", (LOCK_TIMEOUT,))
                return change()
        except psycopg.errors.LockNotAvailable:
            if not left:
                raise
        time.sleep(PAUSE_SECONDS)
    raise AssertionError("attempts must be at least 1")
