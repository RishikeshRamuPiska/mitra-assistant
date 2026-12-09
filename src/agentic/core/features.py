"""
Per-customer feature flags, as the backend evaluates them (Backend-Service docs/FEATURE_FLAGS_DESIGN.md §8).

The backend owns every flag: who it is on for, the kill switch, the rollout percentage. It evaluates them for the
caller on `GET /users/me` (`features: {"assistant_chat": true, ...}`), which this module calls with the caller's own
token, CUSTOMER persona and X-App-* headers (`Caller.backend_headers()`), so the platform and build rules apply too.
The agent needs no secret and keeps no copy of the rules: it asks, caches the answer, and its caller enforces it.

One Redis key per user, `chat:flags:<user_id>`, holds the whole map and when it was read:
  - younger than features.cache-seconds (60 s): used as is, so a check costs one Redis GET;
  - older: read again from the backend;
  - the backend can't answer (an error status, a timeout, or no `features` because it couldn't evaluate them): the
    last answer is used while it is younger than features.stale-seconds (10 min), so a backend blip doesn't cut a
    tester off mid-chat. Past that the answer is unknown (None) and the caller decides; the assistant's gate fails
    closed (agents/assistant/api/access.py).
With Redis down every check asks the backend. Log lines carry a status or an exception's type, never its text
(it can carry the URL); the token stays in the request-scoped Caller.
"""
from __future__ import annotations

import json
import logging
import time

import httpx
import redis.asyncio as redis

from agentic.core.auth import Caller
from agentic.core.config import settings
from agentic.core.logging import CORRELATION_ID_HEADER, get_correlation_id, safe_info
from agentic.core.session import kv
from agentic.core.utils import unwrap

logger = logging.getLogger(__name__)

_KEY_PREFIX = "chat:flags:"
_ME_PATH = "/users/me"
# Bounded waits (spec §5). The read wait is config (features.timeout-seconds): this check sits in front of every
# uncached message, so it gives up sooner than a tool call does.
_WRITE_TIMEOUT_S = 2.0
_POOL_TIMEOUT_S = 2.0
_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)

_client: httpx.AsyncClient | None = None
_pool: redis.Redis | kv.MemoryStore | None = None


def init_clients() -> None:
    global _client, _pool
    if _client is None:
        from agentic.demo.backend import client_target  # the demo backend, when backend.api-url is "demo"

        base_url, transport = client_target()
        _client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=httpx.Timeout(connect=settings.backend_connect_timeout_seconds,
                                  read=settings.features_timeout_seconds,
                                  write=_WRITE_TIMEOUT_S, pool=_POOL_TIMEOUT_S),
            limits=_LIMITS,
        )
    if _pool is None:
        _pool = kv.connect(settings.redis_url)


async def aclose_clients() -> None:
    global _client, _pool
    if _client is not None:
        await _client.aclose()
        _client = None
    if _pool is not None:
        await _pool.aclose()
        _pool = None


async def is_enabled(caller: Caller, key: str) -> bool | None:
    """Whether flag `key` is on for this caller.

    True or False is the backend's answer, fresh or cached. None means unknown: the backend can't answer and no
    answer younger than features.stale-seconds is cached. A flag missing from the backend's map is off (archived
    or never created), and so is any value that isn't a boolean.
    """
    cached = await _read(caller.user_id)
    if cached is not None and cached[1] < settings.features_cache_seconds:
        return cached[0].get(key) is True
    features = await _fetch(caller)
    if features is not None:
        await _write(caller.user_id, features)
        return features.get(key) is True
    if cached is not None:
        safe_info(logger, "feature flags: backend unavailable, using the answer from %ds ago", int(cached[1]))
        return cached[0].get(key) is True
    return None


async def _read(user_id: str) -> tuple[dict, float] | None:
    """The cached map and its age in seconds; None when absent, unreadable, too old to use, or Redis is down."""
    if _pool is None:
        return None
    try:
        raw = await _pool.get(_KEY_PREFIX + user_id)
    except Exception as e:
        logger.warning("feature flags cache read failed (%s)", type(e).__name__)
        return None
    if not raw:
        return None
    try:
        entry = json.loads(raw)
        features, read_at = entry["features"], float(entry["at"])
    except (ValueError, KeyError, TypeError):
        return None
    age = max(0.0, time.time() - read_at)
    if not isinstance(features, dict) or age >= settings.features_stale_seconds:
        return None
    return features, age


async def _write(user_id: str, features: dict[str, bool]) -> None:
    if _pool is None:
        return
    entry = json.dumps({"features": features, "at": time.time()}, separators=(",", ":"))
    try:
        await _pool.set(_KEY_PREFIX + user_id, entry, ex=settings.features_stale_seconds)
    except Exception as e:
        logger.warning("feature flags cache write failed (%s)", type(e).__name__)


async def _fetch(caller: Caller) -> dict[str, bool] | None:
    """The caller's flags from `GET /users/me`, or None when the backend can't say."""
    assert _client is not None, "features client not initialized"
    # Forward the correlation id so the backend's log line for this read joins the turn's.
    headers = {**caller.backend_headers(), CORRELATION_ID_HEADER: get_correlation_id()}
    try:
        resp = await _client.get(_ME_PATH, headers=headers)
    except httpx.TransportError as e:  # includes every timeout
        logger.warning("feature flags read failed (%s)", type(e).__name__)
        return None
    if not resp.is_success:
        logger.warning("feature flags read failed (status=%s)", resp.status_code)
        return None
    try:
        body = unwrap(resp.json())
    except ValueError:
        body = None
    features = body.get("features") if isinstance(body, dict) else None
    if not isinstance(features, dict):
        # The backend leaves `features` out when it couldn't evaluate them: that is unknown, not off.
        logger.warning("feature flags missing from users/me")
        return None
    return {k: v for k, v in features.items() if isinstance(k, str) and isinstance(v, bool)}
