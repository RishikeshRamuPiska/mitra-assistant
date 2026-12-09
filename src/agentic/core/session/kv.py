"""
The key-value store behind sessions, rate limits and the feature-flag cache: Redis, or one in-process stand-in.

`connect(url)` returns a Redis client for a redis:// URL. With no URL it returns the in-process store, so the
service runs on a single free instance with nothing else to provision (the hosted demo, a laptop). The in-process
store is shared by every caller in the process and lost on restart; with more than one instance, sessions and rate
limits need Redis, since any instance must serve any request (spec §9).

Only the commands this service uses are implemented, with Redis's semantics for them (string values, TTL in
seconds, INCR on a missing key starts at 0).
"""
from __future__ import annotations

import time

import redis.asyncio as redis


class MemoryStore:
    """An in-process async stand-in for the Redis commands used here: GET, SET (EX), INCR, EXPIRE, PING."""

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float | None]] = {}  # key -> (value, expires_at monotonic or None)

    def _live(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and time.monotonic() >= expires_at:
            del self._data[key]
            return None
        return value

    async def get(self, key: str) -> str | None:
        return self._live(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self._data[key] = (str(value), time.monotonic() + ex if ex else None)
        return True

    async def incr(self, key: str) -> int:
        current = self._live(key)
        count = int(current or 0) + 1
        expires_at = self._data[key][1] if current is not None else None  # INCR keeps the TTL
        self._data[key] = (str(count), expires_at)
        return count

    async def expire(self, key: str, seconds: int) -> bool:
        value = self._live(key)
        if value is None:
            return False
        self._data[key] = (value, time.monotonic() + seconds)
        return True

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        """Nothing to close; the data stays for the process's other users of the store."""


_memory = MemoryStore()


def connect(url: str) -> redis.Redis | MemoryStore:
    """A Redis client for `url`, or the process's one in-memory store when `url` is blank."""
    if not url:
        return _memory
    return redis.from_url(url, decode_responses=True)
