"""
Every `error_code` this service sends, in one place (the backend's ErrorCodeMapping, the Python way).

Two audiences, so two enums:
  ApiErrorCode  — what the APP receives: the HTTP error envelope {error_code, message} and the
    stream's `error` frame code. A contract with app builds months old, so ADD ONLY: never rename
    or remove a value (the app today routes on the HTTP status and shows `message`, but it may
    start reading the code).
  ToolErrorCode — what the MODEL reads in a tool message. prompts/roles/customer.md tells it what
    to do for each of these; rename one and change the prompt with it (tests/test_error_codes.py
    checks that every code the prompt names exists here).

The backend's own codes ("400.156" contest-only, …) are not mirrored here: the agent only passes
them through as `backend_code` and never branches on them; the prompt names the ones it reacts to.
"""
from __future__ import annotations

from enum import StrEnum


class ApiErrorCode(StrEnum):
    # auth (core.auth.AuthError)
    LOGIN_REQUIRED = "login_required"
    TOKEN_EXPIRED = "token_expired"
    INVALID_TOKEN = "invalid_token"
    APP_ONLY = "app_only"
    # access: the backend's `assistant_chat` flag is off for this customer (agents/assistant/api/access.py)
    ASSISTANT_DISABLED = "assistant_disabled"
    # request
    RATE_LIMITED = "rate_limited"
    INVALID_SESSION_ID = "invalid_session_id"
    SERVICE_UNAVAILABLE = "service_unavailable"
    # voice
    VOICE_DISABLED = "voice_disabled"
    INVALID_OFFER = "invalid_offer"
    CALL_NOT_FOUND = "call_not_found"
    # stream `error` frame (chat SSE and the voice data channel)
    TURN_FAILED = "turn_failed"


class ToolErrorCode(StrEnum):
    # any tool
    UNKNOWN_TOOL = "unknown_tool"
    INVALID_ARGUMENTS = "invalid_arguments"
    INTERRUPTED = "interrupted"  # voice barge-in before the tool finished
    # backend responses (tools/backend.py _call)
    NOT_FOUND = "not_found"  # 404
    AUTH_EXPIRED = "auth_expired"  # 401: the app renews the token; the user must not hear of it
    FORBIDDEN = "forbidden"  # 403
    CONFLICT = "conflict"  # 409
    BACKEND_REJECTED = "backend_rejected"  # any other 4xx
    BACKEND_UNAVAILABLE = "backend_unavailable"  # 5xx, timeout or network, after any retry
    # customer role: what a tool needs first
    NEED_CITY = "need_city"
    LOCATION_UNAVAILABLE = "location_unavailable"
    NEED_EVENT = "need_event"
    NEED_CART = "need_cart"
    CART_MISMATCH = "cart_mismatch"
    NEED_CONFIRMATION = "need_confirmation"
    # customer role: booking not possible here
    INVITE_ONLY = "invite_only"
    CONTEST_ONLY = "contest_only"
