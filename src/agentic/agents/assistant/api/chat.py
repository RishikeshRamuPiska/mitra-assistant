"""
Chat surface: the /chat SSE endpoint (docs/MOBILE_AGENT_DESIGN.md §3–§4).

The assistant is mobile-app-only and signed-in (D1): every request is authenticated via core.auth (the
require_caller dependency; rejections become the {error_code, message} envelope app-wide), and the
verified Caller — not a client-chosen header — is the session owner, the rate-limit key and the
identity forwarded to the backend. Each message is then checked against the backend's `assistant_chat`
flag (api/access.py) before the session loads, so a refused caller costs no model call. The agent loop
itself lives in agent.run_turn (shared with the voice orchestrator); this router maps that turn's events
onto the typed SSE wire format and persists the session after each turn.

There is no /contact route any more: checkout hands off to the app's own payment screen (D3),
which collects contact details itself.
"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from agentic.agents.assistant import agent
from agentic.agents.assistant.api import access
from agentic.agents.assistant.api.schemas import ChatRequest, sse
from agentic.core.api.auth import CurrentCaller
from agentic.core.api.errors import error_response
from agentic.core.error_codes import ApiErrorCode
from agentic.core.llm import chat_client
from agentic.core.logging import safe_error, safe_info, safe_warn
from agentic.core.session import ratelimit
from agentic.core.session import store as session_store
from agentic.core.utils import is_valid_uuid

router = APIRouter(tags=["chat"])
logger = logging.getLogger(__name__)


def _to_frame(kind: str, payload: object) -> dict | None:
    """Map one run_turn event onto its §4.2 wire frame. None = unknown kind (skipped, forward-compat)."""
    if kind == "token":
        return {"type": "text_delta", "text": payload}
    if kind == "tool_status":
        return {"type": "status", **payload}  # {"tool", "text"}
    if kind == "ui":
        return {"type": "ui", **payload}  # {"component", "data"}
    if kind == "done":
        return {"type": "done"}
    if kind == "error":
        # `payload` is already a user-safe message from run_turn; internals went to the logs.
        return {"type": "error", "code": ApiErrorCode.TURN_FAILED, "message": payload}
    return None


@router.post("/chat")
async def chat(req: ChatRequest, caller: CurrentCaller):
    safe_info(logger, "--Inside chat method--")

    if not await ratelimit.check(caller.user_id):
        return error_response(429, ApiErrorCode.RATE_LIMITED, "Too many requests. Please slow down.")

    if req.session_id is not None and not is_valid_uuid(req.session_id):
        return error_response(400, ApiErrorCode.INVALID_SESSION_ID, "session_id must be a UUID.")
    session_id = req.session_id.strip() if req.session_id else str(uuid.uuid4())

    if (refused := await access.refusal(caller)) is not None:
        return refused

    try:
        session = await session_store.load_session(session_id, caller.user_id)
    except Exception as e:
        safe_error(logger, "session load failed (redis unavailable)", e)
        return error_response(503, ApiErrorCode.SERVICE_UNAVAILABLE,
                              "Service temporarily unavailable. Please try again.")

    agent.add_user_message(session, req.message)
    client_context = (req.client_context.model_dump(exclude_none=True) or None) if req.client_context else None

    async def stream_response():
        yield sse({"type": "session", "session_id": session_id})
        try:
            async for kind, payload in agent.run_turn(
                session, chat_client, caller, surface=agent.Surface.CHAT, client_context=client_context
            ):
                frame = _to_frame(kind, payload)
                if frame is None:
                    safe_warn(logger, "skipping unknown turn event kind=%s", kind)
                    continue
                yield sse(frame)
        finally:
            try:
                await session_store.save_session(session_id, session)
            except Exception as e:
                # Don't crash the stream on a save failure; the turn's reply already went out.
                safe_error(logger, "session save failed (redis unavailable)", e)

    return StreamingResponse(stream_response(), media_type="text/event-stream")
