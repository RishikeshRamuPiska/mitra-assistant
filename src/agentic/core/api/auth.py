"""FastAPI glue for core.auth: a `Depends` that yields the verified Caller, and the AuthError handler.

Routes that authenticate from plain request headers take `caller: CurrentCaller` instead of a
try/except around authenticate(). The dependency resolves before the body is
validated, so an anonymous caller gets 401/403, never a 422 describing the request schema.

/voice/offer does NOT use this: its identity lives in the parsed offer's requestData, which only
exists after the body is read (and after the voice_enabled gate) — it calls authenticate() itself.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from agentic.core.api.errors import error_response
from agentic.core.auth import AuthError, Caller, authenticate
from agentic.core.logging import set_user_id


async def require_caller(request: Request) -> Caller:
    """Verify the caller from the request headers. Raises AuthError (→ auth_error_handler) on failure.

    Async on purpose: FastAPI awaits async dependencies in the route's own task, so set_user_id's
    contextvar is still bound when the handler runs (a sync dependency would run in a threadpool copy).
    """
    caller = await authenticate(request.headers)
    set_user_id(caller.user_id)  # MDC `id` = the Supabase user id from here on
    return caller


async def auth_error_handler(request: Request, exc: AuthError) -> JSONResponse:
    """Same {error_code, message} envelope as every other non-stream error."""
    return error_response(exc.status, exc.code, exc.message)


# Route parameter type: `caller: CurrentCaller`.
CurrentCaller = Annotated[Caller, Depends(require_caller)]


def install_auth_error_handler(app: FastAPI) -> None:
    app.add_exception_handler(AuthError, auth_error_handler)
