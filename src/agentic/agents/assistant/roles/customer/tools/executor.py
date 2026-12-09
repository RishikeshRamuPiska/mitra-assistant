"""
Tool executor — the real safety boundary (spec §8, docs/MOBILE_AGENT_DESIGN.md).

The system prompt is advisory; THIS is what prevents unsafe actions. Invariants enforced here,
not in the prompt:
  1. The Caller (the user's token) and the app's ClientContext are injected per call — never from
     the model, never in a schema. Model inputs are filtered to the handler's declared parameters.
  2. start_checkout cannot fire without the user's confirmation IN THIS TURN (D9: recomputed from
     every message, not sticky), a session cart_id captured from a real backend cart that the user
     has already seen (not built or changed in this same turn), and that cart belonging to the
     selected event. It routes RSVP events to the RSVP form and refuses invite-only
     and contest-only events with a reason — the executor decides the screen, not the model.
  3. open_in_app only emits allow-listed screens with validated ids/slugs and a server-chosen label.
  4. Server-side facts (selected event + its flags, slot, cart id) are written to the session from
     backend results, so a model-forged id can't reach checkout.
  5. Every tool call is audit-logged with PII redacted.

Returns a `ui.ToolResult` — `.text` (the tool message for the model) and `.ui` (ordered app events).
"""
from __future__ import annotations

import inspect
import json
import logging
from typing import Any

from opentelemetry.trace import SpanKind, Status, StatusCode

from agentic.agents.assistant.roles.customer import handles, ui
from agentic.agents.assistant.roles.customer.enums import ActionScreen
from agentic.agents.assistant.roles.customer.tools import backend  # ensures @tool decorators register on import
from agentic.agents.assistant.roles.customer.tools.backend import ClientContext
from agentic.agents.assistant.roles.customer.ui import ToolResult
from agentic.core import analytics, telemetry
from agentic.core.auth import Caller
from agentic.core.error_codes import ToolErrorCode
from agentic.core.logging import safe_error, safe_info, safe_warn
from agentic.core.session import audit
from agentic.core.tools.registry import get_spec
from agentic.core.utils import SLUG_RE, compact_json, is_valid_uuid, json_object, tool_error

logger = logging.getLogger(__name__)

# Handler parameters the executor injects; a model-supplied key with these names is dropped.
_INJECTED_PARAMS = frozenset({"caller", "ctx"})
_MAX_EVENT_FLAGS = 50  # bound the per-session flag cache (event_list rows add up to 10 per search)

# Executor-handled tools (no backend call). They must run AFTER the backend tools of the same batch
# so they read the state those just wrote (see agent.run_turn).
SPECIAL_TOOLS = frozenset({"start_checkout", "open_in_app"})


async def execute_tool(name: str, inputs: dict, session: dict, caller: Caller, *,
                       ctx: ClientContext | None = None, call_id: str | None = None) -> ToolResult:
    """Run a tool with gates + injection. `inputs` is the model-supplied object (untrusted).

    Traced as one `execute_tool <name>` span (child of the turn; no-op when tracing is off).
    The model works with short id handles ("e3"), never UUIDs: inputs are mapped to the real ids
    here, and the result text back to handles (see handles.py). Spans and audit keep the real ids.
    """
    with telemetry.tracer().start_as_current_span(f"execute_tool {name}", kind=SpanKind.INTERNAL) as span:
        telemetry.set_attrs(span, {"gen_ai.operation.name": "execute_tool", "gen_ai.tool.name": name,
                                   "gen_ai.tool.type": "function", "gen_ai.tool.call.id": call_id,
                                   "langfuse.observation.type": "tool"})
        inputs = handles.resolve(session, inputs)
        telemetry.set_content(span, "gen_ai.tool.call.arguments", json.dumps(inputs, ensure_ascii=False, default=str))
        result = await _execute(name, inputs, session, caller, ctx)
        _record_tool(span, name, result, session, caller)
        return ToolResult(handles.shorten(session, result.text, handles.tool_kind(name)), result.ui)


async def _execute(name: str, inputs: dict, session: dict, caller: Caller, ctx: ClientContext | None) -> ToolResult:
    safe_info(logger, "--Inside execute_tool method-- tool=%s", name)
    inputs = inputs if isinstance(inputs, dict) else {}

    spec = get_spec(name)
    if spec is None:
        return ToolResult(tool_error(ToolErrorCode.UNKNOWN_TOOL, f"Unknown tool '{name}'."))

    if name == "start_checkout":
        result = _start_checkout(session)
    elif name == "open_in_app":
        result = _open_in_app(inputs)
    else:
        assert spec.handler is not None  # special tools are handled above
        result = await _dispatch(spec.handler, name, inputs, caller, ctx or ClientContext())
        _apply_facts(session, result.facts)

    await audit.write(caller.user_id, name, audit.redact(inputs), audit.redact_text(result.text))
    return ToolResult(result.text, result.ui)


# Hand-offs worth a product event: the funnel step after the agent (the app owns payment and booking).
_HANDOFF_EVENTS = {ActionScreen.CHECKOUT: "assistant_checkout_handed_off",
                   ActionScreen.RSVP: "assistant_rsvp_handed_off"}
# Real failures (vs. a gate or a business rule saying no, which is the tool working as designed).
_FAILURE_CODES = frozenset({ToolErrorCode.BACKEND_UNAVAILABLE, ToolErrorCode.UNKNOWN_TOOL,
                            ToolErrorCode.INVALID_ARGUMENTS})


def _record_tool(span, name: str, result: ToolResult, session: dict, caller: Caller) -> None:
    """Outcome attributes + product events for one tool call. Never raises."""
    body = json_object(result.text)
    error_code = body.get("error_code") if isinstance(body.get("error_code"), str) else None
    telemetry.set_attrs(span, {
        "app.tool.error_code": error_code,
        "app.tool.backend_code": body.get("backend_code") if isinstance(body.get("backend_code"), str) else None,
        "app.ui.components": [e.get("component") for e in result.ui if isinstance(e, dict)] or None,
    })
    telemetry.set_content(span, "gen_ai.tool.call.result", result.text)
    if error_code in _FAILURE_CODES:
        span.set_status(Status(StatusCode.ERROR, error_code))
        span.set_attribute("error.type", error_code)

    analytics.capture("assistant_tool_called", caller, {"tool": name, "error_code": error_code})
    handed_off = body.get("handedOff")
    if handed_off in _HANDOFF_EVENTS:
        analytics.capture(_HANDOFF_EVENTS[handed_off], caller, {"event_id": session.get("selected_event_id")})


async def _dispatch(handler, name: str, inputs: dict, caller: Caller, ctx: ClientContext) -> ToolResult:
    params = inspect.signature(handler).parameters
    kwargs = {k: v for k, v in inputs.items() if k in params and k not in _INJECTED_PARAMS}
    dropped = set(inputs) - set(kwargs)
    if dropped:
        safe_warn(logger, "tool %s: dropped unexpected argument(s) %s", name, sorted(dropped))
    if "ctx" in params:
        kwargs["ctx"] = ctx
    try:
        inspect.signature(handler).bind(caller, **kwargs)
    except TypeError:
        missing = [p for p, v in params.items()
                   if p != "caller" and v.default is inspect.Parameter.empty and p not in kwargs]
        return ToolResult(tool_error(ToolErrorCode.INVALID_ARGUMENTS,
                                     f"Missing required argument(s): {', '.join(missing)}."))
    try:
        return await handler(caller, **kwargs)
    except Exception as e:  # a bad model value (e.g. page="two") must not end the turn
        safe_error(logger, "tool %s failed", name, e)
        return ToolResult(tool_error(ToolErrorCode.INVALID_ARGUMENTS,
                                     "That request couldn't be processed. Check the arguments."))


def _apply_facts(session: dict, facts: Any) -> None:
    """Write server-derived state from a backend result into the session."""
    if not facts:
        return
    flags: dict = session.setdefault("event_flags", {})
    for event_id, f in (facts.get("event_flags") or {}).items():
        flags.pop(event_id, None)  # re-insert = most recent last
        flags[event_id] = f
    selected = facts.get("selected_event")
    if selected:
        event_id = selected["id"]
        flags.pop(event_id, None)
        flags[event_id] = {k: selected.get(k) for k in ui.EVENT_FLAG_FIELDS}
        if session.get("selected_event_id") != event_id:
            session["selected_slot_id"] = None  # a slot of another event is meaningless now
        session["selected_event_id"] = event_id
    if facts.get("selected_slot_id"):
        if facts.get("selected_event_id"):
            session["selected_event_id"] = facts["selected_event_id"]
        session["selected_slot_id"] = facts["selected_slot_id"]
    cart = facts.get("cart")
    if cart:
        # The cart defines what is being bought: its event + slot become the selection.
        session["cart_id"] = cart["id"]
        session["cart_changed_this_turn"] = True
        session["cart_event_id"] = cart.get("eventId")
        if cart.get("eventId"):
            session["selected_event_id"] = cart["eventId"]
        if cart.get("eventScheduleSlotId"):
            session["selected_slot_id"] = cart["eventScheduleSlotId"]
    while len(flags) > _MAX_EVENT_FLAGS:
        flags.pop(next(iter(flags)))


# ---- start_checkout -------------------------------------------------------------------------

def _start_checkout(session: dict) -> ToolResult:
    """GATE: per-turn confirmation + a real session cart for the selected event (D3, D9)."""
    try:
        return _checkout_gate(session)
    finally:
        # One confirmation arms at most one checkout attempt, whatever the outcome.
        session["user_confirmed"] = False


def _checkout_gate(session: dict) -> ToolResult:
    if not session.get("user_confirmed"):
        safe_warn(logger, "gate: start_checkout blocked — user not confirmed this turn")
        return ToolResult(tool_error(ToolErrorCode.NEED_CONFIRMATION,
                               "Ask the user to confirm (a clear yes) before opening checkout."))
    cart_id = session.get("cart_id")
    if not cart_id:
        safe_warn(logger, "gate: start_checkout blocked — no cart_id in session")
        return ToolResult(tool_error(ToolErrorCode.NEED_CART, "Build the cart with upsert_cart before checkout."))
    if session.get("cart_changed_this_turn"):
        # The yes came before the cart existed: asked "how many, and shall I check out?", a "yes" got a
        # guessed quantity of 1 built and checked out in one turn (2026-11-15 eval).
        safe_warn(logger, "gate: start_checkout blocked — cart built or changed this turn, not yet seen")
        return ToolResult(tool_error(ToolErrorCode.NEED_CONFIRMATION,
                               "The cart was just built and the user hasn't seen it. Say what's in it and ask "
                               "for a yes before checkout."))
    event_id = session.get("selected_event_id")
    if not event_id or session.get("cart_event_id") != event_id:
        safe_warn(logger, "gate: start_checkout blocked — cart is not for the selected event")
        return ToolResult(tool_error(ToolErrorCode.CART_MISMATCH,
                               "The cart is for a different experience. Rebuild it with upsert_cart for this one."))
    flags = (session.get("event_flags") or {}).get(event_id)
    if flags is None:
        return ToolResult(tool_error(ToolErrorCode.NEED_EVENT, "Load the experience with get_event first."))
    slot_id = session.get("selected_slot_id")
    event_target = {"slug": flags["slug"]} if flags.get("slug") else {"eventId": event_id}
    open_event = ui.action("View experience", ActionScreen.EVENT, event_target)

    if flags.get("contestOnly"):
        return ToolResult(tool_error(ToolErrorCode.CONTEST_ONLY,
                               "Tickets for this experience are only won through its contest — they can't "
                               "be bought. A button to the experience page is shown."), (open_event,))
    if ui.is_invite_only(flags):
        return ToolResult(tool_error(ToolErrorCode.INVITE_ONLY,
                               "This experience is invite-only: the user requests a spot on its page and the "
                               "host approves. A button to the experience page is shown."), (open_event,))
    if flags.get("rsvpEnabled"):
        params = {"eventId": event_id, **({"slotId": slot_id} if slot_id else {})}
        return ToolResult(compact_json({
            "handedOff": ActionScreen.RSVP,
            "note": "The app's RSVP form is now open. The user fills it in there and the app handles any "
                    "payment and the confirmation. Nothing is booked yet — don't say it is."}),
            (ui.action("Fill the RSVP form", ActionScreen.RSVP, params),))
    safe_info(logger, "start_checkout: handing off to app checkout")
    return ToolResult(compact_json({
        "handedOff": ActionScreen.CHECKOUT,
        "note": "The app's checkout screen is now open with this cart. The app handles coupons, payment "
                "and confirmation. Nothing is booked yet — don't say it is."}),
        (ui.action("Review & pay", ActionScreen.CHECKOUT,
                   {"eventId": event_id, "cartId": cart_id, "slotId": slot_id}),))


# ---- open_in_app ----------------------------------------------------------------------------

# The screens the model may open (checkout and rsvp are start_checkout's, behind its gates).
_SCREEN_LABELS = {ActionScreen.EVENT: "View experience", ActionScreen.CLUB: "View club",
                  ActionScreen.BOOKING: "View ticket", ActionScreen.TICKETS: "My tickets",
                  ActionScreen.EXPLORE_MAP: "Open the map", ActionScreen.SUPPORT: "Chat on WhatsApp"}


def _open_in_app(inputs: dict) -> ToolResult:
    screen = inputs.get("screen")
    if screen not in _SCREEN_LABELS:
        screens = sorted(s.value for s in _SCREEN_LABELS)
        return ToolResult(tool_error(ToolErrorCode.INVALID_ARGUMENTS, f"screen must be one of {screens}."))
    slug = inputs.get("slug").strip().lower() if isinstance(inputs.get("slug"), str) else None
    params: dict[str, str] = {}
    if screen == ActionScreen.EVENT:
        if slug and SLUG_RE.match(slug):
            params["slug"] = slug
        elif is_valid_uuid(inputs.get("eventId")):
            params["eventId"] = str(inputs["eventId"]).strip()
        else:
            return ToolResult(tool_error(ToolErrorCode.INVALID_ARGUMENTS,
                                   "Opening an experience needs its slug or eventId from a tool result."))
    elif screen == ActionScreen.CLUB:
        if not (slug and SLUG_RE.match(slug)):
            return ToolResult(tool_error(ToolErrorCode.INVALID_ARGUMENTS,
                                         "Opening a club needs its slug from a tool result."))
        params["slug"] = slug
    elif screen == ActionScreen.BOOKING:
        if not is_valid_uuid(inputs.get("bookingId")):
            return ToolResult(tool_error(ToolErrorCode.INVALID_ARGUMENTS,
                                         "Opening a booking needs its bookingId from a tool result."))
        params["bookingId"] = str(inputs["bookingId"]).strip()
    label = _SCREEN_LABELS[screen]
    # "Nothing has opened": told only that a button was shown, the model still said "I've opened their WhatsApp chat"
    # and "the map's open" (26 Nov judge, 12 conversations). Only checkout and the RSVP form open by themselves.
    return ToolResult(compact_json({"shown": screen, "note": f"A '{label}' button is shown to the user. Nothing has "
                                                             "opened: the screen opens when they tap it."}),
                      (ui.action(label, screen, params),))


def support_action() -> dict:
    """The WhatsApp support button, exactly as `open_in_app(support)` shows it."""
    return ui.action(_SCREEN_LABELS[ActionScreen.SUPPORT], ActionScreen.SUPPORT)


__all__ = ["SPECIAL_TOOLS", "ToolResult", "backend", "execute_tool", "support_action"]
