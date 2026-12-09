"""The card contract (contracts.py), model views (model_views.py), enums and core.utils helpers.

Pinned: cards and views carry only declared fields and no customer PII; types are strict (no
silent coercion) but a bad backend value drops that field or list item, never the card; backend
enum values we don't list yet pass through; values we author (screens, components) must be
listed; the contract exports as JSON Schema; the helpers read backend JSON tolerantly and the
tool-error envelope keeps its shape.
"""
from __future__ import annotations

import json
import logging

import pytest
from pydantic import ValidationError

from agentic.agents.assistant.roles.customer import contracts as c
from agentic.agents.assistant.roles.customer import model_views as mv
from agentic.agents.assistant.roles.customer import ui
from agentic.agents.assistant.roles.customer.enums import ActionScreen, BookingStatus, TicketAvailability
from agentic.core.utils import compact_json, dicts, has_value, pick, tool_error, unwrap

PII_KEYS = {"customerName", "customerEmail", "customerPhone", "customerId", "email", "phone"}
CARD_TYPES = (c.EventRowCard, c.EventDetailCard, c.TimeSlotDetailCard, c.ScheduleSlotCard, c.TierCard,
              c.CartCard, c.CartTierCard, c.ClubCard, c.BookingRowCard, c.BookingDetailCard,
              c.CourseSessionCard, c.CourseSessionVenueCard)
VIEW_TYPES = tuple(getattr(mv, name) for name in dir(mv)
                   if name.startswith("Model") and isinstance(getattr(mv, name), type))


def _fields(model: type) -> set[str]:
    return set(model.model_fields)


def test_no_card_or_view_type_carries_customer_pii():
    assert len(VIEW_TYPES) == 16
    for model in CARD_TYPES + VIEW_TYPES:
        assert not PII_KEYS & _fields(model), model.__name__


def test_projection_types_are_strict_but_a_bad_backend_value_drops_only_that_field(caplog):
    row = {"id": "e1", "title": "Trek", "minimumBasePrice": 499, "createdBy": "audit", "shortDesc": "",
           "communitieOriginal": "yes", "clubName": 7, "tags": ["outdoors", None, 3],
           "ticketAvailability": "FEW_LEFT",
           "timeSlots": ["junk", {"id": "t1", "venueMode": "HYBRID", "scheduleSlots": [None, {"id": "s1"}]}]}
    with caplog.at_level(logging.WARNING, logger=c.__name__):
        card = c.project(c.EventRowCard, row)
    assert card == {"id": "e1", "title": "Trek", "minimumBasePrice": 499, "tags": ["outdoors"],
                    "ticketAvailability": "FEW_LEFT",  # a backend value we don't list yet passes through
                    "timeSlots": [{"id": "t1", "venueMode": "HYBRID", "scheduleSlots": [{"id": "s1"}]}]}
    assert isinstance(card["minimumBasePrice"], int)  # 499, not 499.0
    # "yes" is not coerced to True, 7 not to "7": both dropped, and only their NAMES are logged.
    assert "clubName" in caplog.text and "communitieOriginal" in caplog.text and "yes" not in caplog.text
    assert TicketAvailability.SOLD_OUT == "SOLD_OUT" and BookingStatus.CONFIRMED == "CONFIRMED"


def test_built_cards_use_only_contract_keys():
    backend_row = {
        "id": "e1", "slug": "s", "title": "T", "createdBy": "audit", "customerEmail": "x@y.z",
        "timeSlots": [{"id": "t1", "venueName": "V", "address": "A", "secret": 1,
                       "scheduleSlots": [{"id": "s1", "slotDate": "2026-11-08", "internal": True}]}],
        "galleryImages": [{"id": "g1", "imageUrl": "https://x/i.jpg", "uploader": "u"}],
    }
    row = ui.ui_event_row(backend_row)
    detail = ui.ui_event_detail(backend_row)
    assert set(row) <= _fields(c.EventRowCard) and set(detail) <= _fields(c.EventDetailCard)
    assert set(row["timeSlots"][0]) <= _fields(c.TimeSlotCard) and "address" not in row["timeSlots"][0]
    assert set(detail["timeSlots"][0]) <= _fields(c.TimeSlotDetailCard)
    assert set(row["timeSlots"][0]["scheduleSlots"][0]) <= _fields(c.ScheduleSlotCard)
    assert set(detail["galleryImages"][0]) <= _fields(c.GalleryImageCard)
    assert ui.action("Open", "tickets") == {"component": "action", "data": {
        "action": "open", "label": "Open", "target": {"screen": "tickets", "params": {}}}}


def test_values_we_author_must_be_listed():
    assert ui.action("Pay", ActionScreen.CHECKOUT)["data"]["target"]["screen"] == "checkout"
    with pytest.raises(ValidationError):
        ui.action("Open", "settings")  # the app has no route for it
    with pytest.raises(ValueError):
        ui.ui_event("carousel", {})  # the app has no card for it
    with pytest.raises(ValidationError):
        c.HighlightCard(eventId="e1", extra="x")


def test_model_views_use_only_declared_keys():
    backend_row = {
        "id": "e1", "slug": "s", "title": "T", "note": "N", "portraitImageUrl": "https://x/p.jpg",
        "longDesc": "long", "createdBy": "audit", "customerEmail": "x@y.z", "hideLocation": False,
        "timeSlots": [{"id": "t1", "venueName": "V", "venueMode": "PHYSICAL", "address": "A",
                       "scheduleSlots": [{"id": "s1", "slotDate": "2026-11-08", "internal": True}]}],
    }
    row, detail = ui.model_event_row(backend_row), ui.model_event_detail(backend_row)
    assert set(row) <= _fields(mv.ModelEvent) and set(detail) <= _fields(mv.ModelEventDetail)
    assert set(row["slots"][0]) <= _fields(mv.ModelSlot) and "address" not in row["slots"][0]
    assert detail["slots"][0]["address"] == "A"  # the detail view only
    club = c.project(mv.ModelClubDetail, {"id": "c1", "description": "x" * 1000})
    assert len(club["description"]) == mv.MODEL_TEXT_MAX + 1  # clipped, with the ellipsis


def test_contract_exports_as_json_schema():
    schema = c.json_schema()
    defs = schema["$defs"]
    assert {"EventRowCard", "CartCard", "ActionCard", "HighlightCard"} <= set(defs)
    assert set(defs["ActionScreen"]["enum"]) == {s.value for s in ActionScreen}
    json.dumps(schema)  # serialisable as-is (the app-side fixture)


def test_backend_json_helpers_are_tolerant():
    assert dicts([{"a": 1}, "x", None, {"b": 2}]) == [{"a": 1}, {"b": 2}]
    assert dicts(None) == [] and dicts({"a": 1}) == []
    assert [has_value(v) for v in (None, "", [], 0, False, "x")] == [False, False, False, True, True, True]
    assert pick({"a": 1, "b": "", "c": None, "d": 0, "e": 5}, ("a", "b", "c", "d", "z")) == {"a": 1, "d": 0}
    assert unwrap({"data": {"id": 1}}) == {"id": 1}
    assert unwrap({"data": [1]}) == {"data": [1]} and unwrap([1]) == [1]


def test_tool_error_envelope_and_compact_json():
    assert json.loads(tool_error("not_found", "Gone.")) == {"error_code": "not_found", "message": "Gone."}
    assert json.loads(tool_error("rejected", "No.", "400.156"))["backend_code"] == "400.156"
    assert compact_json({"total": "₹1,109.20", "n": [1, 2]}) == '{"total":"₹1,109.20","n":[1,2]}'


def test_untrusted_value_helpers():
    from agentic.core.utils import SLUG_RE, clean_text, clip, is_int, is_number, json_object

    assert [is_number(v) for v in (1, 2.5, True, "1", None)] == [True, True, False, False, False]
    assert [is_int(v) for v in (3, 3.0, False)] == [True, False, False]
    assert clean_text("  yoga  ", 3) == "yog" and clean_text("   ", 10) is None and clean_text(5, 10) is None
    assert clip("abcdef", 3) == "abc…" and clip("abc", 3) == "abc"
    assert json_object('{"error_code":"not_found"}') == {"error_code": "not_found"}
    assert json_object("[1]") == {} and json_object("nope") == {} and json_object(None) == {}
    assert SLUG_RE.match("hyd-runners") and not SLUG_RE.match("../x") and not SLUG_RE.match("Hyd")


def test_http_errors_use_the_same_envelope_as_tool_errors():
    from agentic.core.api.errors import error_response

    response = error_response(429, "rate_limited", "Slow down.")
    assert response.status_code == 429
    assert json.loads(response.body) == json.loads(tool_error("rate_limited", "Slow down."))
