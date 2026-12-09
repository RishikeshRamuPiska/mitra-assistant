"""
Per-user rate limiting (spec §13) — a fixed-window counter in Redis. Bounds spend/abuse.

Keyed by the verified Supabase user id (core.auth.Caller.user_id), not a client-chosen header, so
a caller can't dodge the limit by minting new ids (the old X-Guest-Id model allowed exactly that).
Fixed window is intentional: it's atomic with a single INCR + EXPIRE and good enough to cap
per-user request volume. Swap for a token bucket if you need burst smoothing.

In demo mode (auth.mode=demo) anyone can mint a new browser id, so every turn also counts against one
shared window, demo.global-per-minute: that caps what a public demo link can spend on the model.
"""
from __future__ import annotations

import logging

import redis.asyncio as redis

from agentic.core.config import settings
from agentic.core.session import kv

logger = logging.getLogger(__name__)

_KEY_PREFIX = "chat:ratelimit:"
_DEMO_KEY = "demo:all"  # every demo user's turns, one window
_pool: redis.Redis | kv.MemoryStore | None = None


def init_redis() -> None:
    global _pool
    if _pool is None:
        _pool = kv.connect(settings.redis_url)


async def aclose_redis() -> None:
    global _pool
    if _pool is not None:
        await _pool.aclose()
        _pool = None


async def check(user_id: str) -> bool:
    """Return True if the request is allowed; False if the per-minute limit is exceeded."""
    if _pool is None:
        return True  # fail-open if Redis isn't wired (dev)
    if not await _within(user_id, settings.rate_limit_per_minute):
        return False
    if settings.auth_mode == "demo":
        return await _within(_DEMO_KEY, settings.demo_global_per_minute)
    return True


async def _within(name: str, limit: int) -> bool:
    """Count one request in `name`'s current minute; True while it is at or under `limit`."""
    assert _pool is not None
    key = f"{_KEY_PREFIX}{name}"
    try:
        count = await _pool.incr(key)
        if count == 1:
            await _pool.expire(key, 60)
        return count <= limit
    except Exception:
        logger.warning("rate-limit check failed; allowing request")
        return True  # fail-open: never block a user because Redis hiccuped
