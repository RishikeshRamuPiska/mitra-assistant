"""Short handles for the ids the model sees ("e3", "s3"), mapped back to the real UUIDs in code.

Sarvam garbles 36-character UUIDs when it copies them into a tool call. On 2026-11-04 it sent
the first half of one event's id joined to the second half of another's, plus a slot id with a
character dropped, three times running, and the booking failed. A two-character handle can't be
garbled like that, and it costs a fraction of the tokens.

The model only ever sees handles: every tool result and the context message are rewritten on the
way out, and every tool input on the way in. The real ids live in the session (`id_handles`), so a
handle means the same thing for the whole conversation. Cards for the app, audit logs and traces
keep the real ids. A raw UUID from the model still passes through (sessions from before handles).
"""
from __future__ import annotations

import json
import re
from typing import Any

from agentic.core.utils import compact_json

_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HANDLE_RE = re.compile(r"[a-z]\d+")

# The letter only helps the model (and a reader) tell ids apart; the mapping doesn't depend on it.
# It comes from the key holding the id, or for a bare "id", from the list or tool it sits in.
_KIND_BY_KEY = {
    "eventId": "e", "events": "e", "selectedEvent": "e",
    "scheduleSlotId": "s", "eventScheduleSlotId": "s", "slotId": "s", "slots": "s",
    "tierId": "t", "tiers": "t",
    "clubId": "c", "clubs": "c",
    "cityId": "y", "cities": "y",
    "registrationId": "b", "bookingId": "b", "bookings": "b",
}
_KIND_BY_TOOL = (("club", "c"), ("booking", "b"), ("cit", "y"), ("event", "e"))
_OTHER = "x"


def tool_kind(tool: str) -> str:
    """The kind of a top-level `id` in this tool's result (get_event -> an event)."""
    return next((kind for word, kind in _KIND_BY_TOOL if word in tool), _OTHER)


def handle_for(session: dict, real_id: str, kind: str = _OTHER) -> str:
    """This id's handle, minting the next one of its kind ("e4") the first time it's seen."""
    table: dict[str, str] = session.setdefault("id_handles", {})
    real_id = real_id.lower()
    for handle, value in table.items():
        if value == real_id:
            return handle
    count = sum(1 for handle in table if handle[0] == kind)
    handle = f"{kind}{count + 1}"
    table[handle] = real_id
    return handle


def shorten(session: dict, text: str, top_kind: str = _OTHER) -> str:
    """A tool message for the model, with every UUID replaced by its handle."""
    if not _UUID_RE.search(text or ""):
        return text
    try:
        body = json.loads(text)
    except ValueError:
        return _shorten_str(session, text, _OTHER)
    return compact_json(_walk(session, body, top_kind))


def resolve(session: dict, inputs: Any) -> Any:
    """The model's tool inputs, with every handle it was given swapped back for the real id."""
    table = session.get("id_handles") or {}
    if isinstance(inputs, dict):
        return {k: resolve(session, v) for k, v in inputs.items()}
    if isinstance(inputs, list):
        return [resolve(session, v) for v in inputs]
    if isinstance(inputs, str) and _HANDLE_RE.fullmatch(inputs.strip().lower()):
        return table.get(inputs.strip().lower(), inputs)
    return inputs


def _walk(session: dict, value: Any, kind: str) -> Any:
    if isinstance(value, dict):
        return {k: _walk(session, v, kind if k == "id" else _KIND_BY_KEY.get(k, _OTHER)) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(session, v, kind) for v in value]
    if isinstance(value, str):
        return _shorten_str(session, value, kind)
    return value


def _shorten_str(session: dict, text: str, kind: str) -> str:
    return _UUID_RE.sub(lambda m: handle_for(session, m.group(0), kind), text)
