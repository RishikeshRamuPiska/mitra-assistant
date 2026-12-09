"""ASGI middleware for the Agentic Service."""
from __future__ import annotations

import uuid

from agentic.core.logging import CORRELATION_ID_HEADER, bind_request_context
from agentic.core.utils import is_valid_uuid


class CorrelationIdMiddleware:
    """Pure-ASGI MDC binder (spec §12), mirroring the backend's RequestHeaderInterceptor.

    Reads an incoming `correlation_id` header if it is a well-formed UUID (else generates one, see
    resolve_correlation_id) and binds it to the logging context for the request. Internal-only: the id is never exposed
    back to the client. The user id (MDC `id`) is NOT bound here — it comes from the verified access
    token, so the route binds it via set_user_id() after core.auth succeeds; nothing a client merely
    claims in a header ever reaches the log context as an identity. Implemented as pure ASGI — NOT
    BaseHTTPMiddleware — so the contextvars set here propagate into the route handler
    (BaseHTTPMiddleware runs the endpoint in a separate task and would lose them).
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming: str | None = None
        for key, value in scope.get("headers", []):
            if key == CORRELATION_ID_HEADER.encode("latin-1"):
                incoming = value.decode("latin-1")
                break
        bind_request_context(resolve_correlation_id(incoming))
        await self.app(scope, receive, send)


def resolve_correlation_id(header_value: str | None) -> str:
    """The caller's correlation id if it is a well-formed UUID, a fresh one otherwise.

    Same rule as the backend's RequestHeaderInterceptor.resolveCorrelationId. Any client can set the
    header, and the value lands in every log line of the request: a UUID admits no delimiter and no
    unbounded length. It also keeps the id the same on both sides — the backend swaps a non-UUID
    for its own, which would split one turn's agent and backend logs apart.
    """
    if is_valid_uuid(header_value):
        return str(uuid.UUID(header_value.strip()))  # canonical form, like the backend's toString()
    return str(uuid.uuid4())
