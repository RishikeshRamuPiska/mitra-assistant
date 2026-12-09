"""Small shared utilities: phone and id checks, and reading the backend's JSON (any agent or role)."""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping
from typing import Any

from agentic.core.error_codes import ToolErrorCode


def normalize_phone_e164(phone: str | None) -> str | None:
    """
    Normalize an Indian mobile to +91 E.164, matching the backend's PhoneUtil.normalizeForStorage
    convention (DB stores +91XXXXXXXXXX). Best-effort; returns None for empty input.
    """
    if not phone:
        return None
    digits = "".join(c for c in phone if c.isdigit())
    if not digits:
        return None
    if digits.startswith("91") and len(digits) == 12:
        return f"+{digits}"
    if len(digits) == 10:
        return f"+91{digits}"
    return f"+{digits}"  # already includes a country code, or non-standard — keep digits


# Backend slugs (events, clubs, cities): lower-case letters, digits and dashes. One definition for
# request validation (pydantic `pattern=`) and tool arguments (SLUG_RE).
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,99}$"
SLUG_RE = re.compile(SLUG_PATTERN)


def is_valid_uuid(value: str | None) -> bool:
    if not value:
        return False
    try:
        uuid.UUID(str(value).strip())
        return True
    except (ValueError, AttributeError):
        return False


# ---- untrusted values (model tool arguments, client JSON) -------------------------------------

def is_number(value: Any) -> bool:
    """An int or float, but not a bool (Python counts True as 1)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def is_int(value: Any) -> bool:
    """A whole int, but not a bool."""
    return isinstance(value, int) and not isinstance(value, bool)


def clean_text(value: Any, max_len: int) -> str | None:
    """A stripped, non-empty string cut to `max_len`, else None. For values sent on to the backend."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:max_len] if text else None


def clip(text: str, max_chars: int) -> str:
    """`text` cut to `max_chars` with an ellipsis, for text a person or the model reads."""
    return text if len(text) <= max_chars else text[:max_chars] + "…"


def json_object(text: str | None) -> dict:
    """Parse a JSON object; anything else (empty, invalid, a list) is an empty dict."""
    try:
        value = json.loads(text) if text else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ---- backend JSON --------------------------------------------------------------------------
# Backend responses are read tolerantly: plain dicts, missing or odd values skipped, never a
# validation error. The backend owns those shapes; a strict copy here would turn one renamed field
# into a failed chat turn.

def dicts(value: Any) -> list[dict]:
    """The dict items of a list; anything else (None, a dict, a string) is an empty list."""
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def has_value(value: Any) -> bool:
    """Present and not empty: None, "" and [] are treated as absent (0 and False are values)."""
    return value is not None and value != "" and value != []


def pick(obj: Mapping, fields: tuple[str, ...]) -> dict:
    """Project `obj` to `fields`, dropping absent and empty values (the allowlist step)."""
    return {k: obj[k] for k in fields if k in obj and has_value(obj[k])}


def unwrap(body: Any) -> Any:
    """Unwrap a possible {data: {...}} envelope, like the app's api client does."""
    if isinstance(body, dict) and isinstance(body.get("data"), dict):
        return body["data"]
    return body


# ---- tool results ---------------------------------------------------------------------------

def compact_json(obj: Any) -> str:
    """JSON for a tool message: no spaces (fewer tokens), real UTF-8 (₹, …), dates as strings."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


def error_body(code: str, message: str, backend_code: str | None = None) -> dict:
    """The one error envelope, {error_code, message[, backend_code]}: tool errors and HTTP errors alike.

    `backend_code` is the backend's own code (e.g. "400.156" contest-only, "400.153"–"400.155"
    coupon rules), so the model can react to the specific rule, not just "rejected".
    """
    body = {"error_code": code, "message": message}
    if backend_code:
        body["backend_code"] = backend_code
    return body


def tool_error(code: ToolErrorCode, message: str, backend_code: str | None = None) -> str:
    """A tool error as the model reads it (the tool message text)."""
    return compact_json(error_body(code, message, backend_code))
