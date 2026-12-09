"""
Who may talk to the assistant: the backend's `assistant_chat` flag (Backend-Service docs/FEATURE_FLAGS_DESIGN.md
§8, §10: the closed beta, then the rollout). The backend decides; this only enforces.

Checked on every chat message and every voice offer, after auth and the rate limit and before the session loads,
so a refused caller costs no model call. It fails closed, with an honest code:
  - off      -> 403 assistant_disabled. The app shows its "not available" notice and stops sending (§9.1).
  - unknown  -> 503 service_unavailable. The backend couldn't answer and no recent answer is cached (core/features.py).
                The app shows its usual "try again", so an outage never reads as "you lost access".
"""
from __future__ import annotations

import logging

from fastapi.responses import JSONResponse

from agentic.core import features
from agentic.core.api.errors import error_response
from agentic.core.auth import Caller
from agentic.core.config import settings
from agentic.core.error_codes import ApiErrorCode
from agentic.core.logging import safe_info

logger = logging.getLogger(__name__)

_FLAG = "assistant_chat"  # the backend's flag key (cn_feature_flags.key)


async def refusal(caller: Caller) -> JSONResponse | None:
    """The error response when this caller may not use the assistant right now; None when they may."""
    enabled = await features.is_enabled(caller, _FLAG)
    if enabled:
        return None
    if enabled is None:
        return error_response(503, ApiErrorCode.SERVICE_UNAVAILABLE,
                              "Service temporarily unavailable. Please try again.")
    safe_info(logger, "assistant refused: %s is off for this customer", _FLAG)
    return error_response(403, ApiErrorCode.ASSISTANT_DISABLED,
                          f"{settings.persona_name} isn't available for you right now.")
