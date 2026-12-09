"""Request models + the SSE wire helper shared by the HTTP routers (docs/MOBILE_AGENT_DESIGN.md §4).

There is no contact model any more: the assistant hands checkout to the app's own payment screen (D3), which
collects invoice/contact details itself, so no PII form ever posts to this service.
"""
from __future__ import annotations

import json

from pydantic import BaseModel, ConfigDict, Field

from agentic.core.utils import SLUG_PATTERN


class ClientContext(BaseModel):
    """What the app already knows about the user's situation (D8), sent on every turn.

    Goes into the volatile per-turn context message, never the cached prompt prefix. Every field is
    optional; unknown keys are ignored so a newer app build can't 422 an older service.
    """

    model_config = ConfigDict(extra="ignore")

    citySlug: str | None = Field(default=None, pattern=SLUG_PATTERN)  # app wire name (camelCase)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    timezone: str | None = Field(default=None, max_length=64)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    session_id: str | None = None
    client_context: ClientContext | None = None


def sse(obj: dict) -> str:
    """Format a dict as one Server-Sent Events `data:` frame. Every frame carries a `type` (§4.2)."""
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"
