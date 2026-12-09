"""
Tool registry — a lightweight registration pattern (not a full GoF factory).

Each tool's JSON schema and its handler are declared together via the `@tool(...)` decorator,
so the schema list (what the model sees) and the dispatch map (what runs) cannot drift apart
— there is exactly one place per tool. The executor reads `tool_schemas()` and `get_handler()`
from here.

Schemas deliberately omit the caller (user token), the app's client context (lat/lng) and cartId —
those are injected by the executor from the request/session (spec §8); the model can never supply them.

`status` (the friendly "tool is running" text) is declared here too, for the same reason: it used
to live in a parallel dict in agents/assistant/agent.py and had already drifted — a tool
was missing and silently fell back to "Working…". It is a REQUIRED keyword on both registration
helpers, so a new tool cannot be added without one (TypeError at import, not a silent fallback).

ORDERING CONTRACT (§13): tool_schemas() returns registry-insertion order, which is decorator
execution order, which is line order in agents/assistant/roles/customer/tools/backend.py. That list is serialized into
the `tools` payload at the HEAD of the prompt-cache prefix, so inserting a tool in the MIDDLE of
backend.py silently invalidates the cache for every live session. Append new tools at the END.
tests/test_tool_registry.py pins the expected sequence so a reorder fails CI, not the bill.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

# A handler takes (caller, **inputs) and returns a ToolResult (agents/<name>/ui.py): the model's
# JSON view plus ui events. Typed loosely so core stays agent-agnostic.
Handler = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict
    handler: Handler | None  # None => handled specially by the executor (no backend call)
    status: str  # friendly "tool is running" text, streamed to the chat UI / TTS
    requires_confirmation: bool = False  # gate: needs the user's confirmation THIS turn (executor-enforced)


_REGISTRY: dict[str, ToolSpec] = {}


def tool(name: str, description: str, input_schema: dict, *, status: str,
         requires_confirmation: bool = False) -> Callable[[Handler], Handler]:
    """Register a backend-calling tool. Decorate the async handler in tools/backend.py.

    `status` is required on purpose — see the module docstring.
    """
    def decorator(fn: Handler) -> Handler:
        _register(ToolSpec(name, description, input_schema, fn, status, requires_confirmation))
        return fn
    return decorator


def register_special(name: str, description: str, input_schema: dict, *, status: str,
                     requires_confirmation: bool = False) -> None:
    """Register a tool with NO backend handler (executor handles it, e.g. start_checkout)."""
    _register(ToolSpec(name, description, input_schema, None, status, requires_confirmation))


def _register(spec: ToolSpec) -> None:
    if spec.name in _REGISTRY:
        raise ValueError(f"duplicate tool registration: {spec.name}")
    if not spec.status.strip():
        raise ValueError(f"tool {spec.name} registered with an empty status")
    _REGISTRY[spec.name] = spec


def tool_schemas() -> list[dict]:
    """Tool schema list (name/description/input_schema).

    Insertion order, byte-stable across processes (§13) — read the ORDERING CONTRACT above before
    adding or moving a tool.
    """
    return [
        {"name": s.name, "description": s.description, "input_schema": s.input_schema}
        for s in _REGISTRY.values()
    ]


def get_spec(name: str) -> ToolSpec | None:
    return _REGISTRY.get(name)


def tool_names() -> list[str]:
    """Registered tool names in registry order (see the ORDERING CONTRACT above)."""
    return list(_REGISTRY)


def tool_status(name: str) -> str:
    """Friendly "tool is running" text. The fallback only ever applies to an unregistered name."""
    spec = _REGISTRY.get(name)
    return spec.status if spec else "Working…"
