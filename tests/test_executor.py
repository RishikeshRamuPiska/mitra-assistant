"""Executor gates (the real safety boundary) — no network, no Redis, no model.

start_checkout: per-turn confirmation, a session cart for the selected event, and routing by the
event's flags (contest-only / invite-only refused, RSVP to the form, otherwise checkout).
open_in_app: allow-listed screens, validated ids/slugs, server-chosen labels.
Plus: Caller/ClientContext injection, model-supplied junk args dropped, facts written to the session.
"""
from __future__ import annotations

import dataclasses
import json

import pytest

from agentic.agents.assistant.roles.customer import ui
from agentic.agents.assistant.roles.customer.tools import executor
from agentic.agents.assistant.roles.customer.tools.backend import ClientContext
from agentic.core.auth import Caller
from agentic.core.session import audit
from agentic.core.tools import registry

CALLER = Caller(user_id="user-1", access_token="tok", app_headers={"X-App-Platform": "ios"})
EVENT_ID = "0b8f6a52-6a3e-4f0a-9d7c-1f2e3d4c5b6a"
OTHER_EVENT_ID = "9f8f6a52-6a3e-4f0a-9d7c-1f2e3d4c5b6a"
SLOT_ID = "a1b2c3d4-0000-4000-8000-000000000001"
CART_ID = "c0ffee00-0000-4000-8000-000000000001"
BOOKING_ID = "b0000000-0000-4000-8000-000000000001"


@pytest.fixture(autouse=True)
def _no_audit(monkeypatch):
    async def fake_write(user_id, tool, inputs, result):
        return None
    monkeypatch.setattr(audit, "write", fake_write)


def _session(**flags) -> dict:
    return {
        "session_id": "s-1", "user_id": "user-1", "selected_event_id": EVENT_ID, "selected_slot_id": SLOT_ID,
        "cart_id": CART_ID, "cart_event_id": EVENT_ID, "user_confirmed": True, "booking_id": None,
        "messages": [],
        "event_flags": {EVENT_ID: {"rsvpEnabled": False, "rsvpInviteOnly": False, "contestOnly": False,
                                   "slug": "sunrise-trek", **flags}},
    }


def _patch_handler(monkeypatch, name: str, fn) -> None:
    """Swap a tool's handler for a fake (ToolSpec is frozen, so replace the registry entry)."""
    monkeypatch.setitem(registry._REGISTRY, name, dataclasses.replace(registry._REGISTRY[name], handler=fn))


async def _run(name: str, inputs: dict, session: dict) -> ui.ToolResult:
    return await executor.execute_tool(name, inputs, session, CALLER)


def _code(result: ui.ToolResult) -> str | None:
    return json.loads(result.text).get("error_code")


# ---- start_checkout -------------------------------------------------------------------------

async def test_checkout_needs_confirmation_this_turn():
    session = _session()
    session["user_confirmed"] = False
    result = await _run("start_checkout", {}, session)
    assert _code(result) == "need_confirmation" and result.ui == ()


async def test_checkout_needs_a_cart():
    session = _session()
    session["cart_id"] = None
    result = await _run("start_checkout", {}, session)
    assert _code(result) == "need_cart" and result.ui == ()
    assert session["user_confirmed"] is False  # confirmation consumed either way


async def test_checkout_refuses_a_cart_the_user_has_not_seen():
    # "How many tickets, and shall I take you to checkout?" "yes": the model built a guessed cart of 1
    # and checked it out in the same turn (2026-11-15 eval). The yes must come after the cart.
    session = dict(_session(), cart_changed_this_turn=True)
    result = await _run("start_checkout", {}, session)
    assert _code(result) == "need_confirmation" and result.ui == ()
    assert session["user_confirmed"] is False


async def test_checkout_refuses_cart_for_another_event():
    session = _session()
    session["cart_event_id"] = OTHER_EVENT_ID
    assert _code(await _run("start_checkout", {}, session)) == "cart_mismatch"


async def test_checkout_contest_only_is_refused_with_event_button():
    result = await _run("start_checkout", {}, _session(contestOnly=True))
    assert _code(result) == "contest_only"
    assert result.ui[0]["data"]["target"] == {"screen": "event", "params": {"slug": "sunrise-trek"}}


async def test_checkout_invite_only_is_refused_with_event_button():
    result = await _run("start_checkout", {}, _session(rsvpEnabled=True, rsvpInviteOnly=True))
    assert _code(result) == "invite_only"
    assert result.ui[0]["component"] == "action"
    assert result.ui[0]["data"]["target"]["screen"] == "event"


async def test_checkout_ignores_the_default_invite_only_flag_on_a_non_rsvp_event():
    # rsvp_invite_only defaults to true, so ordinary events arrive as enabled=false, inviteOnly=true.
    result = await _run("start_checkout", {}, _session(rsvpEnabled=False, rsvpInviteOnly=True))
    assert _code(result) is None
    assert result.ui[0]["data"]["target"]["screen"] == "checkout"


async def test_checkout_rsvp_event_opens_the_form():
    result = await _run("start_checkout", {}, _session(rsvpEnabled=True))
    assert _code(result) is None
    action = result.ui[0]["data"]
    assert action == {"action": "open", "label": "Fill the RSVP form",
                      "target": {"screen": "rsvp", "params": {"eventId": EVENT_ID, "slotId": SLOT_ID}}}


async def test_checkout_happy_path_hands_off_and_resets_confirmation():
    session = _session()
    result = await _run("start_checkout", {"cartId": "forged"}, session)  # model args are ignored
    body = json.loads(result.text)
    assert body["handedOff"] == "checkout" and "booked" in body["note"].lower()
    assert result.ui == (ui.action("Review & pay", "checkout",
                                   {"eventId": EVENT_ID, "cartId": CART_ID, "slotId": SLOT_ID}),)
    assert session["user_confirmed"] is False
    # A second attempt in the same turn is blocked.
    assert _code(await _run("start_checkout", {}, session)) == "need_confirmation"


async def test_checkout_without_known_event_flags_asks_for_get_event():
    session = _session()
    session["event_flags"] = {}
    assert _code(await _run("start_checkout", {}, session)) == "need_event"


# ---- open_in_app ----------------------------------------------------------------------------

@pytest.mark.parametrize("inputs,screen,params", [
    ({"screen": "event", "slug": "Sunrise-Trek"}, "event", {"slug": "sunrise-trek"}),
    ({"screen": "event", "eventId": EVENT_ID}, "event", {"eventId": EVENT_ID}),
    ({"screen": "club", "slug": "trail-club"}, "club", {"slug": "trail-club"}),
    ({"screen": "booking", "bookingId": BOOKING_ID}, "booking", {"bookingId": BOOKING_ID}),
    ({"screen": "tickets"}, "tickets", {}),
    ({"screen": "explore_map", "label": "Click me!"}, "explore_map", {}),
    # The WhatsApp link is the app's own: nothing the model passes reaches it.
    ({"screen": "support", "url": "https://evil.example", "slug": "x"}, "support", {}),
])
async def test_open_in_app_valid(inputs, screen, params):
    result = await _run("open_in_app", inputs, _session())
    data = result.ui[0]["data"]
    assert data["target"] == {"screen": screen, "params": params}
    assert data["label"] != "Click me!"  # label is server-chosen


@pytest.mark.parametrize("inputs", [
    {"screen": "checkout"},
    {"screen": "settings"},
    {"screen": "event", "slug": "../admin"},
    {"screen": "event"},
    {"screen": "club", "slug": "a/b"},
    {"screen": "booking", "bookingId": "not-a-uuid"},
    {},
])
async def test_open_in_app_rejects_bad_input(inputs):
    result = await _run("open_in_app", inputs, _session())
    assert _code(result) == "invalid_arguments" and result.ui == ()


# ---- dispatch + facts -----------------------------------------------------------------------

async def test_dispatch_injects_caller_and_ctx_and_drops_junk(monkeypatch):
    seen = {}

    async def fake_search(caller, citySlug, *, ctx=None, page=0):
        seen.update(caller=caller, citySlug=citySlug, ctx=ctx, page=page)
        return ui.ToolResult("{}")

    _patch_handler(monkeypatch, "search_events", fake_search)
    ctx = ClientContext.parse({"citySlug": "hyderabad", "lat": 17.43, "lng": 78.41})
    await executor.execute_tool("search_events",
                                {"citySlug": "hyderabad", "lat": 1.0, "caller": "evil", "ctx": "evil", "size": 100},
                                _session(), CALLER, ctx=ctx)
    assert seen == {"caller": CALLER, "citySlug": "hyderabad", "ctx": ctx, "page": 0}


async def test_missing_required_argument_is_an_envelope_not_a_crash():
    result = await _run("get_event", {}, _session())
    assert _code(result) == "invalid_arguments"


async def test_cart_and_event_facts_are_written_to_session(monkeypatch):
    async def fake_get_event(caller, slug):
        return ui.present_event_detail({"id": OTHER_EVENT_ID, "slug": "other", "title": "Other",
                                        "rsvpEnabled": True, "timeSlots": []})

    async def fake_upsert(caller, eventId, eventScheduleSlotId, tickets, couponCode=None):
        return ui.present_cart({"data": {"id": "cart-2", "eventId": eventId,
                                         "eventScheduleSlotId": eventScheduleSlotId}})

    _patch_handler(monkeypatch, "get_event", fake_get_event)
    _patch_handler(monkeypatch, "upsert_cart", fake_upsert)

    session = _session()
    await _run("get_event", {"slug": "other"}, session)
    assert session["selected_event_id"] == OTHER_EVENT_ID and session["selected_slot_id"] is None
    assert session["event_flags"][OTHER_EVENT_ID]["rsvpEnabled"] is True
    # The old cart is for another event now — checkout refuses it.
    assert _code(await _run("start_checkout", {}, dict(session, user_confirmed=True))) == "cart_mismatch"

    await _run("upsert_cart", {"eventId": OTHER_EVENT_ID, "eventScheduleSlotId": SLOT_ID,
                               "tickets": [{"tierId": SLOT_ID, "quantity": 1}]}, session)
    assert session["cart_id"] == "cart-2" and session["cart_event_id"] == OTHER_EVENT_ID
    assert session["selected_slot_id"] == SLOT_ID
    # Built in this turn, so this turn's yes can't check it out.
    assert session["cart_changed_this_turn"] is True
    assert _code(await _run("start_checkout", {}, dict(session, user_confirmed=True))) == "need_confirmation"


def test_client_context_is_validated_and_clipped():
    ctx = ClientContext.parse({"citySlug": "Hyderabad", "lat": 17.4321987, "lng": 78.41, "timezone": "Asia/Kolkata"})
    assert ctx.city_slug == "hyderabad" and ctx.lat == 17.4322 and ctx.has_location
    bad = ClientContext.parse({"citySlug": "../x", "lat": 95, "lng": 78.4, "timezone": "a b"})
    assert bad.city_slug is None and not bad.has_location and bad.timezone is None
    assert not ClientContext.parse({"lat": 17.4}).has_location  # half a location is none
    assert not ClientContext.parse({"lat": True, "lng": 1.0}).has_location
    assert ClientContext.parse(None) == ClientContext()


# ---- id handles -----------------------------------------------------------------------------

async def test_the_model_sees_short_handles_and_tools_get_the_real_ids(monkeypatch):
    seen = {}

    async def fake_get_event(caller, slug):
        return ui.ToolResult(json.dumps({"id": EVENT_ID, "title": "Sunrise Trek", "slots": [{"id": SLOT_ID}]}),
                             [{"component": "event_detail", "props": {"id": EVENT_ID}}])

    async def fake_tiers(caller, eventId, scheduleSlotId):
        seen.update(eventId=eventId, scheduleSlotId=scheduleSlotId)
        return ui.ToolResult(json.dumps({"scheduleSlotId": scheduleSlotId, "tiers": [{"id": CART_ID}]}))

    _patch_handler(monkeypatch, "get_event", fake_get_event)
    _patch_handler(monkeypatch, "get_ticket_tiers", fake_tiers)
    session = _session()

    detail = await _run("get_event", {"slug": "sunrise-trek"}, session)
    model = json.loads(detail.text)
    assert (model["id"], model["slots"][0]["id"]) == ("e1", "s1")
    assert EVENT_ID not in detail.text and EVENT_ID in json.dumps(detail.ui)  # cards keep the real id

    tiers = await _run("get_ticket_tiers", {"eventId": "e1", "scheduleSlotId": "s1"}, session)
    assert seen == {"eventId": EVENT_ID, "scheduleSlotId": SLOT_ID}
    assert json.loads(tiers.text) == {"scheduleSlotId": "s1", "tiers": [{"id": "t1"}]}  # same id, same handle


async def test_unknown_handles_are_refused_and_raw_uuids_still_work(monkeypatch):
    session = _session()
    # Never handed out, so it stays as written and the tool's own id check refuses it.
    assert _code(await _run("get_ticket_tiers", {"eventId": "e9", "scheduleSlotId": "s9"}, session)) \
        == "invalid_arguments"

    seen = []

    async def fake_tiers(caller, eventId, scheduleSlotId):
        seen.append(scheduleSlotId)
        return ui.ToolResult("{}")

    _patch_handler(monkeypatch, "get_ticket_tiers", fake_tiers)
    await _run("get_ticket_tiers", {"eventId": EVENT_ID, "scheduleSlotId": SLOT_ID}, session)  # pre-handle session
    assert seen == [SLOT_ID]


def test_context_message_names_the_selection_by_handle():
    from agentic.agents.assistant import agent

    session = _session()
    text = agent.render_context(session)
    assert "Event selected: e1" in text and "Slot selected: s1" in text and EVENT_ID not in text
    assert session["id_handles"] == {"e1": EVENT_ID, "s1": SLOT_ID}
