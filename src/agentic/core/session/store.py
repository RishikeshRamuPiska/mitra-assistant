"""
Redis-backed session store (spec §9). Stateless pods; any pod serves any request. With no redis.url the
store is in-process (core/session/kv.py): fine for one instance, lost on restart.

The session object is the durable state-of-record — booking-critical facts (selected event,
slot, cart_id, user_confirmed) live here, not in the transcript, so the message history can be
pruned safely (spec §13). `messages` holds full OpenAI-style chat messages (incl. tool_calls /
tool role results) so the agent loop resumes correctly.

Ownership (docs/MOBILE_AGENT_DESIGN.md §3): a session belongs to the signed-in Supabase user who
created it (`user_id`). session_id is client-supplied, so a caller presenting someone else's id
— or a legacy guest-era session — gets a FRESH session under that id, never the stored data. The
caller's access token is request-scoped (core.auth.Caller) and is never written here; contact PII
isn't either (the app's own checkout collects it).
"""
from __future__ import annotations

import json
import logging

import redis.asyncio as redis

from agentic.core.config import settings
from agentic.core.logging import safe_info, safe_warn
from agentic.core.session import kv

logger = logging.getLogger(__name__)

_KEY_PREFIX = "chat:session:"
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


async def ping() -> bool:
    try:
        assert _pool is not None
        return bool(await _pool.ping())
    except Exception as e:
        safe_warn(logger, "redis ping failed (cache unreachable)", e)
        return False


def _new_session(session_id: str, user_id: str) -> dict:
    return {
        "session_id": session_id,
        "user_id": user_id,  # owner — Supabase auth user id (JWT sub)
        "selected_event_id": None,
        "selected_slot_id": None,
        "cart_id": None,
        "user_confirmed": False,
        "cart_changed_this_turn": False,
        "booking_id": None,
        "messages": [],
    }


async def load_session(session_id: str, user_id: str) -> dict:
    """Load the caller's session, or a fresh one if it is missing, corrupt, or not theirs."""
    safe_info(logger, "--Inside load_session method--")
    assert _pool is not None
    raw = await _pool.get(_KEY_PREFIX + session_id)
    if not raw:
        return _new_session(session_id, user_id)
    try:
        session = json.loads(raw)
    except json.JSONDecodeError:
        safe_warn(logger, "corrupt session %s; starting fresh", session_id)
        return _new_session(session_id, user_id)
    if not isinstance(session, dict) or session.get("user_id") != user_id:
        # Another user's session, or a legacy guest session (no user_id). Never hand back its
        # transcript/cart; the fresh session overwrites the key on save. No ids in the line (PII).
        safe_warn(logger, "session not owned by caller (legacy or foreign); starting fresh")
        return _new_session(session_id, user_id)
    return session


async def save_session(session_id: str, session: dict) -> None:
    assert _pool is not None
    await _pool.set(
        _KEY_PREFIX + session_id,
        json.dumps(session, ensure_ascii=False, default=str),
        ex=settings.session_ttl_seconds,  # refresh TTL on every write
    )
