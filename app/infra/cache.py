"""A small JSON cache on Redis for results that are expensive to compute and safe to recompute.

It never raises and never returns something it cannot read: a Redis that is down, a value that does not
decode, or a value of the wrong shape is a miss, and the caller computes the answer as it always did.
Values are compressed (profiles carry up to thousands of failing values).
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import zlib
from collections.abc import Mapping, Sequence
from typing import Any

from app.infra.redis import RedisGate, RedisUnavailable

log = logging.getLogger(__name__)
MAX_STORED_BYTES = 4 * 1024 * 1024  # bigger than this is not worth shipping to Redis on every miss


def digest(*parts: Any) -> str:
    """A stable fingerprint of JSON-able parts, for keys that would otherwise be long or unsafe."""
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:40]


class ResultCache:
    def __init__(self, gate: RedisGate, ttl_seconds: int) -> None:
        self.gate, self.ttl = gate, ttl_seconds

    def key(self, *parts: str) -> str:
        return self.gate.key("cache", *parts)

    def get_many(self, keys: Sequence[str]) -> dict[str, Any]:
        """The values found (undecodable ones left out). Missing keys are simply absent."""
        if not keys:
            return {}
        try:
            raw = self.gate.call(lambda c: c.mget(list(keys)))
        except RedisUnavailable:
            return {}
        out: dict[str, Any] = {}
        for k, v in zip(keys, raw, strict=True):
            if v is None:
                continue
            try:
                out[k] = json.loads(zlib.decompress(base64.b64decode(v)))
            except (ValueError, zlib.error):
                log.warning("unreadable cache entry ignored", extra={"fields": {"key": k}})
        return out

    def get(self, key: str) -> Any | None:
        return self.get_many([key]).get(key)

    def set_many(self, items: Mapping[str, Any]) -> None:
        encoded: dict[str, str] = {}
        for k, v in items.items():
            blob = base64.b64encode(zlib.compress(json.dumps(v).encode(), 3)).decode()
            if len(blob) <= MAX_STORED_BYTES:
                encoded[k] = blob
        if not encoded:
            return

        def store(c: Any) -> None:
            pipe = c.pipeline(transaction=False)
            for k, blob in encoded.items():
                pipe.set(k, blob, ex=self.ttl)
            pipe.execute()

        try:
            self.gate.call(store)
        except RedisUnavailable:
            pass

    def set(self, key: str, value: Any) -> None:
        self.set_many({key: value})
