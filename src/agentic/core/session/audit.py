"""
Audit log — one record per tool call, PII redacted (spec §8, §14).

For the POC this writes a structured log line. In production, point `write()` at a durable
sink (e.g. a `chat_audit` table or a log pipeline) — the shape is already redaction-safe.
"""
from __future__ import annotations

import json
import logging

from agentic.core.logging import redact as _redact
from agentic.core.utils import clip

logger = logging.getLogger("audit")

# Re-export so callers use audit.redact(...) consistently.
redact = _redact


def redact_text(result: str) -> object:
    """Redact a tool result that is a JSON string; truncate if it isn't parseable."""
    try:
        return _redact(json.loads(result))
    except Exception:
        return clip(result, 200)


async def write(user_id: str, tool: str, inputs: object, result: object) -> None:
    record = {
        "user_id": user_id,  # Supabase auth user id (an opaque UUID, not PII); never the token
        "tool": tool,
        "inputs": inputs,   # already redacted by caller
        "result": result,   # already redacted by caller
    }
    # Single-line JSON; CR/LF in values were stripped by the redactor's string handling upstream.
    logger.info("tool_call %s", json.dumps(record, ensure_ascii=False, default=str))
