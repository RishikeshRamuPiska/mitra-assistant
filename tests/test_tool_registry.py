"""Registry guard-rails — no Redis/Sarvam/backend needed (importing backend.py only registers tools).

Two things are pinned here, both of which fail silently in production if they regress:

1. TOOL ORDER. tool_schemas() order is serialized into the `tools` payload at the head of the
   prompt-cache prefix (registry.py ORDERING CONTRACT). Inserting a tool mid-file in
   agents/assistant/roles/customer/tools/backend.py shifts every later tool, breaks the prefix, and costs money on
   every turn of every live session — with no error anywhere. Append new tools at the END of
   backend.py and add the name to the END of EXPECTED_ORDER.

2. STATUS COVERAGE. The friendly "tool is running" text used to live in a parallel TOOL_STATUS
   dict in agent.py and had drifted (a tool was missing, silently showing "Working…"). It is now a
   required field on ToolSpec; these tests keep it real text.
"""
import agentic.agents.assistant.roles.customer.tools.backend  # noqa: F401 — import triggers @tool registration
from agentic.core.tools.registry import get_spec, tool_names, tool_schemas, tool_status

# The frozen `tools` payload order. Append-only — see the docstring.
EXPECTED_ORDER = [
    "list_active_cities",
    "search_events",
    "get_recommended_events",
    "get_event",
    "get_ticket_tiers",
    "get_suggested_events",
    "upsert_cart",
    "get_cart",
    "start_checkout",
    "open_in_app",
    "list_my_bookings",
    "get_booking",
    "search_clubs",
    "get_club",
    "get_club_events",
    "get_my_rsvp_request",
    "list_my_clubs",
    "get_my_club_events",
]


def test_tool_order_is_frozen():
    assert tool_names() == EXPECTED_ORDER
    assert [s["name"] for s in tool_schemas()] == EXPECTED_ORDER


def test_every_tool_has_a_real_status():
    for name in tool_names():
        status = tool_status(name)
        assert status.strip(), f"{name} has a blank status"
        assert status != "Working…", f"{name} is falling back instead of declaring a status"


def test_unregistered_name_falls_back():
    assert tool_status("no_such_tool") == "Working…"


def test_injected_fields_never_appear_in_a_schema():
    """CLAUDE.md rule 3 / spec §8: the model must never be able to supply these — the caller's token,
    the app's coordinates and the session cart id are injected by the executor."""
    forbidden = {"guest_id", "guestId", "cartId", "access_token", "accessToken", "user_id", "userId",
                 "lat", "lng", "caller", "ctx"}
    for schema in tool_schemas():
        props = set(schema["input_schema"].get("properties", {}))
        leaked = {p for p in props if p in forbidden or p.lower().startswith("customer")}
        assert not leaked, f"{schema['name']} exposes injected field(s): {leaked}"


def test_only_start_checkout_is_gated():
    gated = [n for n in tool_names() if get_spec(n).requires_confirmation]
    assert gated == ["start_checkout"]


def test_hand_offs_have_no_backend_handler():
    assert get_spec("start_checkout").handler is None
    assert get_spec("open_in_app").handler is None


def test_search_size_is_not_a_model_choice():
    """D5: the page size is settings.search_max_size, never the model's."""
    props = {s["name"]: s["input_schema"]["properties"] for s in tool_schemas()}
    assert "size" not in props["search_events"]
