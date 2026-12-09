"""UI presenters (docs/MOBILE_AGENT_DESIGN.md D4/D5, §4.3) — one backend result, two views.

Pinned here: the app view keeps backend field names incl. images + blurhash (so the app's parsers
read it unchanged); the model view drops images/longDesc/T&C but keeps ids, dates (endDate,
timingType), availability and rsvp/contest flags; PII never passes; empty results emit no card;
filters the app applies (inactive slots, invisible tiers, hidden venues) are mirrored for the model.
"""
from __future__ import annotations

import json
from datetime import datetime

from agentic.agents.assistant.roles.customer import ui

EVENT_ID = "0b8f6a52-6a3e-4f0a-9d7c-1f2e3d4c5b6a"
SLOT_ID = "a1b2c3d4-0000-4000-8000-000000000001"
SLOT_ID_2 = "a1b2c3d4-0000-4000-8000-000000000002"


def _event(**over) -> dict:
    event = {
        "id": EVENT_ID, "slug": "sunrise-trek", "title": "Sunrise Trek",
        "shortDesc": "Early start, great views.", "longDesc": "<p>Very long…</p>",
        "termsAndConditions": "No refunds.", "note": "Carry water.",
        "portraitImageUrl": "https://x.supabase.co/storage/v1/object/public/e/p.jpg",
        "portraitBlurhash": "LEHV6nWB2yk8", "landscapeImageUrl": "https://x.supabase.co/l.jpg",
        "landscapeBlurhash": "L6PZfSi_.AyE", "previewImageUrl": "https://x.supabase.co/pv.jpg",
        "minimumBasePrice": 499, "clubName": "Trail Club", "clubId": "c-1", "clubImgUrl": "https://c.jpg",
        "hostName": "Asha", "tags": ["outdoors"], "communitieOriginal": True, "featured": False,
        "hideLocation": False, "rsvpEnabled": False, "rsvpInviteOnly": False, "contestOnly": False,
        "status": "LIVE", "ticketAvailability": "AVAILABLE", "vibe": "BREAK_A_SWEAT",
        "createdBy": "u-1", "createdDate": "2026-10-01T00:00:00Z", "modifiedBy": "u-2",
        "galleryImages": [{"id": "g-1", "imageUrl": "https://g.jpg", "blurHash": "Lx", "sortOrder": 1}],
        "timeSlots": [{
            "id": "ts-1", "venueName": "Ananthagiri", "address": "Vikarabad", "locationLink": "https://maps",
            "venueMode": "PHYSICAL", "latitude": 17.3, "longitude": 77.9,
            "scheduleSlots": [
                {"id": SLOT_ID, "slotDate": "2026-11-01", "startTime": "05:00", "endDate": "2026-11-02",
                 "endTime": "10:00", "durationMinutes": 300, "timingType": "NEXT_DAY", "active": True,
                 "salesClosed": False, "ticketAvailability": "AVAILABLE"},
                {"id": SLOT_ID_2, "slotDate": "2026-10-30", "startTime": "05:00", "active": False},
            ],
        }],
    }
    event.update(over)
    return event


def _model(result: ui.ToolResult) -> dict:
    return json.loads(result.text)


def test_search_row_keeps_images_for_app_but_not_for_model():
    page = {"data": [_event()], "page": 0, "size": 10, "totalElements": 23, "totalPages": 3,
            "hasNext": True, "hasPrevious": False}
    result = ui.present_event_page(page)

    assert len(result.ui) == 1
    event_list = result.ui[0]
    assert event_list["component"] == "event_list"
    assert event_list["data"]["page"] == 0 and event_list["data"]["hasNext"] is True
    assert event_list["data"]["totalElements"] == 23
    row = event_list["data"]["events"][0]
    assert row["portraitImageUrl"].startswith("https://") and row["portraitBlurhash"] == "LEHV6nWB2yk8"
    assert row["landscapeBlurhash"] == "L6PZfSi_.AyE"
    # Backend field names, schedule end fields preserved for the app's slot label.
    sched = row["timeSlots"][0]["scheduleSlots"][0]
    assert sched["endDate"] == "2026-11-02" and sched["timingType"] == "NEXT_DAY"
    assert row["timeSlots"][0]["id"] == "ts-1"
    for dropped in ("longDesc", "termsAndConditions", "createdBy", "createdDate", "modifiedBy"):
        assert dropped not in row

    model = _model(result)
    m_row = model["events"][0]
    assert model["shownToUser"] == 1 and model["hasNext"] is True
    assert m_row["id"] == EVENT_ID and m_row["slug"] == "sunrise-trek" and m_row["freeOption"] is False
    assert "minimumBasePrice" not in m_row
    assert ui.model_event_row(_event(minimumBasePrice=0))["freeOption"] is True
    assert m_row["rsvpEnabled"] is False and m_row["contestOnly"] is False
    # The column default must not read as invite-only to the model.
    assert ui.model_event_row(_event(rsvpEnabled=False, rsvpInviteOnly=True))["rsvpInviteOnly"] is False
    assert ui.model_event_row(_event(rsvpEnabled=True, rsvpInviteOnly=True))["rsvpInviteOnly"] is True
    assert m_row["slots"] == [{"id": SLOT_ID, "when": "Sun, 1 Nov, 5:00 AM to Mon, 2 Nov, 10:00 AM",
                               "salesClosed": False, "ticketAvailability": "AVAILABLE",
                               "venueName": "Ananthagiri", "venueMode": "PHYSICAL"}]  # inactive slot dropped
    text = result.text
    for absent in ("Blurhash", "ImageUrl", "longDesc", "termsAndConditions", "No refunds"):
        assert absent not in text
    # The executor learns each row's checkout-routing flags.
    assert result.facts["event_flags"][EVENT_ID]["slug"] == "sunrise-trek"


def test_a_list_tells_the_model_to_name_only_its_pick():
    two = {"data": [_event(), _event(id="e-2", title="Sunset Ride")], "page": 0, "hasNext": False, "totalElements": 2}
    assert "name only the one you pick" in _model(ui.present_event_page(two))["pickOne"]
    one = {"data": [_event()], "page": 0, "hasNext": False, "totalElements": 1}
    assert "pickOne" not in _model(ui.present_event_page(one))
    # Its own key, so a search retry's note still reaches the model.
    retried = _model(ui.present_event_page(two, model_extra={"note": "These match 'trek'."}))
    assert retried["note"] == "These match 'trek'." and "pickOne" in retried


def test_empty_search_emits_no_card():
    result = ui.present_event_page({"data": [], "page": 0, "hasNext": False, "totalElements": 0})
    assert result.ui == ()
    assert _model(result)["shownToUser"] == 0
    # Told only "0 shown", the model named an experience no tool returned (2026-11-15 eval).
    assert "never name an experience" in _model(result)["note"]


def test_event_detail_views_and_hidden_location():
    result = ui.present_event_detail(_event(hideLocation=True, rsvpEnabled=True))
    detail = result.ui[0]["data"]["event"]
    assert result.ui[0]["component"] == "event_detail"
    assert detail["longDesc"] and detail["galleryImages"][0]["blurHash"] == "Lx"
    assert detail["timeSlots"][0]["locationLink"] == "https://maps"
    model = _model(result)
    assert "longDesc" not in model and "galleryImages" not in model
    assert model["rsvpEnabled"] is True and model["note"] == "Carry water."
    # Hidden physical venue: the model can't leak it (the app shows "Private location" too).
    assert "Ananthagiri" not in result.text and "Vikarabad" not in result.text
    assert result.facts["selected_event"]["id"] == EVENT_ID
    assert result.facts["selected_event"]["rsvpEnabled"] is True


def test_tiers_mirror_app_visibility_filter():
    tiers = [
        {"id": "t-1", "name": "Early bird", "price": 499, "isFree": False, "availableTickets": -1,
         "soldOut": False, "salesClosed": False, "minPerOrder": 1, "maxPerOrder": 4, "status": "ACTIVE",
         "isVisible": True, "totalTickets": 100},
        {"id": "t-2", "name": "Hidden", "price": 0, "status": "ACTIVE", "isVisible": False},
        {"id": "t-3", "name": "Old", "price": 0, "status": "INACTIVE", "isVisible": True},
    ]
    result = ui.present_tiers(tiers, schedule_slot_id=SLOT_ID, event_id=EVENT_ID)
    data = result.ui[0]["data"]
    assert result.ui[0]["component"] == "ticket_tiers"
    assert data["eventId"] == EVENT_ID and data["scheduleSlotId"] == SLOT_ID
    assert [t["id"] for t in data["tiers"]] == ["t-1"]
    assert "totalTickets" not in data["tiers"][0] and data["tiers"][0]["isVisible"] is True
    assert [t["id"] for t in _model(result)["tiers"]] == ["t-1"]
    # The model advises from flags; given prices and seat counts it quoted them.
    assert "price" not in _model(result)["tiers"][0] and "availableTickets" not in _model(result)["tiers"][0]
    assert result.facts == {"selected_slot_id": SLOT_ID, "selected_event_id": EVENT_ID}


def test_cart_wrapped_in_data_is_unwrapped():
    body = {"data": {
        "id": "cart-1", "customerId": "cust-9", "appliedCouponId": "cp-1", "eventId": EVENT_ID,
        "eventScheduleSlotId": SLOT_ID, "baseTicketAmount": 998, "ticketGstAmount": 0,
        "platformFeeAmount": 20, "platformFeeGstAmount": 3.6, "totalTaxAmount": 3.6,
        "grandTotalAmount": 1021.6, "appliedCouponCode": "CULTURE50", "discountBaseAmount": 0,
        "netTicketBaseAmount": 998, "paymentRequired": True, "createdDate": "2026-10-28",
        "cartTicketTiers": [{"ticketTierId": "t-1", "ticketTierName": "Early bird", "quantity": 2,
                             "unitPrice": 499, "ticketTierSubtotal": 998}],
    }}
    result = ui.present_cart(body)
    cart = result.ui[0]["data"]["cart"]
    assert result.ui[0]["component"] == "cart"
    assert cart["id"] == "cart-1" and cart["grandTotalAmount"] == 1021.6
    assert cart["cartTicketTiers"][0]["ticketTierSubtotal"] == 998
    for dropped in ("customerId", "appliedCouponId", "createdDate"):
        assert dropped not in cart
    model = _model(result)
    assert "id" not in model and "cart-1" not in result.text  # the cart id is executor-injected
    assert "grandTotal" not in model and model["tickets"][0]["quantity"] == 2  # chat: the card shows it
    assert _model(ui.present_cart(body, with_total=True))["grandTotal"] == "₹1,021.60"  # voice has no card
    # No raw amounts / unit prices for the model — it multiplied unitPrice x qty and quoted the base.
    assert "unitPrice" not in result.text and "grandTotalAmount" not in model and "couponDiscount" not in model
    assert result.facts["cart"] == {"id": "cart-1", "eventId": EVENT_ID, "eventScheduleSlotId": SLOT_ID}


def test_invite_only_and_contest_only_rows_say_how_they_are_booked():
    assert "Invite only" in ui.model_event_row(_event(rsvpEnabled=True, rsvpInviteOnly=True))["bookingNote"]
    assert "Contest only" in ui.model_event_row(_event(contestOnly=True))["bookingNote"]
    assert "bookingNote" not in ui.model_event_row(_event())  # an ordinary event needs no note


def test_finished_slots_are_dropped_from_cards_and_the_model(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 11, 4, 20, 19))
    event = _event(timeSlots=[{"id": "ts-1", "venueName": "Online", "venueMode": "ONLINE", "scheduleSlots": [
        {"id": "past", "slotDate": "2026-11-04", "startTime": "09:00", "durationMinutes": 120, "active": True},
        {"id": "next", "slotDate": "2026-11-07", "startTime": "09:00", "active": True},
    ]}])
    card = ui.ui_event_row(event)
    assert [s["id"] for s in card["timeSlots"][0]["scheduleSlots"]] == ["next"]
    assert [s["id"] for s in ui.model_event_row(event)["slots"]] == ["next"]

    # A slot still running is kept, and an event with every slot over is left alone.
    running = _event(timeSlots=[{"id": "ts-1", "scheduleSlots": [
        {"id": "now", "slotDate": "2026-11-04", "startTime": "19:00", "endTime": "21:00", "active": True}]}])
    assert ui.ui_event_row(running)["timeSlots"][0]["scheduleSlots"][0]["id"] == "now"
    ended = _event(timeSlots=[{"id": "ts-1", "scheduleSlots": [
        {"id": "gone", "slotDate": "2026-11-01", "startTime": "05:00", "active": True}]}])
    assert ui.ui_event_row(ended)["timeSlots"][0]["scheduleSlots"][0]["id"] == "gone"


def test_format_when_names_the_real_weekday_and_a_12_hour_time():
    assert ui.format_when("2026-11-08", "11:00:00") == "Sun, 8 Nov, 11:00 AM"
    assert ui.format_when("2026-11-07", "15:30") == "Sat, 7 Nov, 3:30 PM"
    assert ui.format_when("2026-11-07", "00:05") == "Sat, 7 Nov, 12:05 AM"
    assert ui.format_when("2026-11-07") == "Sat, 7 Nov"
    # An end on the same day adds nothing; the card has the duration.
    assert ui.format_when("2026-11-07", "15:30", "2026-11-07", "17:00") == "Sat, 7 Nov, 3:30 PM"
    assert ui.format_when("not-a-date", "15:30") is None and ui.format_when(None) is None


def test_tier_flags_mark_the_cheapest_and_nearly_gone():
    tier = {"status": "ACTIVE", "isVisible": True}
    tiers = [{**tier, "id": "a", "price": 799, "availableTickets": 6},
             {**tier, "id": "b", "price": 999, "availableTickets": -1}]
    model = _model(ui.present_tiers(tiers, schedule_slot_id=SLOT_ID, event_id=EVENT_ID))["tiers"]
    assert model[0]["cheapest"] is True and "cheapest" not in model[1]
    assert not any("fewLeft" in t for t in model)  # never told how many are left (26 Nov: "only a few left")
    # One price, or one tier: "the cheaper one" would mean nothing.
    same = [{**tier, "id": "a", "price": 799}, {**tier, "id": "b", "price": 799}]
    same_model = _model(ui.present_tiers(same, schedule_slot_id=SLOT_ID, event_id=EVENT_ID))["tiers"]
    assert all("cheapest" not in t for t in same_model)
    # No tiers: tell the model it probably mistyped, or it makes up a reason.
    assert "Copy the id" in _model(ui.present_tiers([], schedule_slot_id=SLOT_ID, event_id=EVENT_ID))["note"]


def _buttons(result: ui.ToolResult) -> list[dict]:
    return [e["data"]["target"] for e in result.ui if e["component"] == "action"]


def test_event_detail_offers_the_apps_ticket_screen_instead_of_asking(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 10, 25, 9, 0))
    result = ui.present_event_detail(_event())
    # The one open slot (the other is inactive) is preselected, so the app asks only tier and quantity.
    assert _buttons(result) == [{"screen": "choose_tickets", "params": {"eventId": EVENT_ID, "slotId": SLOT_ID}}]
    assert "Choose tickets" in _model(result)["bookingNote"]

    slots = _event()["timeSlots"][0]["scheduleSlots"]
    later = {**slots[0], "id": SLOT_ID_2, "slotDate": "2026-11-08", "endDate": "2026-11-09"}
    two = ui.present_event_detail(_event(timeSlots=[{**_event()["timeSlots"][0], "scheduleSlots": [slots[0], later]}]))
    assert _buttons(two) == [{"screen": "choose_tickets", "params": {"eventId": EVENT_ID}}]  # the app asks which


def test_no_ticket_button_where_tickets_cant_be_bought(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 10, 25, 9, 0))
    for event in (_event(contestOnly=True), _event(rsvpEnabled=True, rsvpInviteOnly=True),
                  _event(ticketAvailability="SOLD_OUT")):
        result = ui.present_event_detail(event)
        assert _buttons(result) == [] and "Choose tickets" not in result.text
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 11, 5, 9, 0))  # every slot is over
    assert _buttons(ui.present_event_detail(_event())) == []


def test_tiers_on_sale_offer_the_ticket_screen_for_that_date():
    tier = {"status": "ACTIVE", "isVisible": True, "price": 499}
    result = ui.present_tiers([{**tier, "id": "a"}], schedule_slot_id=SLOT_ID, event_id=EVENT_ID)
    assert _buttons(result) == [{"screen": "choose_tickets", "params": {"eventId": EVENT_ID, "slotId": SLOT_ID}}]
    note = _model(result)["note"]
    # The typed-quantity path still builds the cart; an asked-for date no slot has stops it.
    assert "call upsert_cart now" in note and "don't ask how many" in note and "date and time they asked" in note
    gone = [{**tier, "id": "a", "soldOut": True}, {**tier, "id": "b", "salesClosed": True}]
    assert _buttons(ui.present_tiers(gone, schedule_slot_id=SLOT_ID, event_id=EVENT_ID)) == []


def test_format_inr_uses_indian_grouping():
    assert ui.format_inr(1109.2) == "₹1,109.20"
    assert ui.format_inr(450) == "₹450"
    assert ui.format_inr(125000) == "₹1,25,000"
    assert ui.format_inr(12345678.5) == "₹1,23,45,678.50"
    assert ui.format_inr(0) == "₹0"
    assert ui.format_inr(None) is None and ui.format_inr(True) is None


def test_booking_drops_customer_pii_from_both_views():
    body = {"bookingId": "b-1", "bookingReference": "CMT-123", "eventId": EVENT_ID, "eventTitle": "Sunrise Trek",
            "eventDate": "2026-11-01", "eventTime": "05:00", "eventEndDate": "2026-11-02", "timingType": "NEXT_DAY",
            "customerName": "Ravi Kumar", "customerEmail": "ravi@example.com", "customerPhone": "+919876543210",
            "qrImageUrl": "https://qr.png", "qrImageStatus": "READY", "amount": 998,
            "tickets": [{"ticketTierName": "Early bird", "quantity": 2, "pricePerTicketAtPurchase": 499}],
            "chat": {"channelId": "ch-1", "joined": False}}
    result = ui.present_booking(body)
    booking = result.ui[0]["data"]["booking"]
    assert result.ui[0]["component"] == "booking" and booking["qrImageUrl"] == "https://qr.png"
    for text in (json.dumps(result.ui), result.text):
        assert "Ravi" not in text and "ravi@example.com" not in text and "9876543210" not in text
    model = _model(result)
    assert "qrImageUrl" not in model and model["when"] == "Sun, 1 Nov, 5:00 AM to Mon, 2 Nov"
    assert "amount" not in model
    assert model["chatJoined"] is False


def test_booking_list_and_club_views():
    bookings = ui.present_booking_page({"data": [{
        "registrationId": "r-1", "bookingReference": "CMT-1", "eventTitle": "Trek", "eventSlug": "trek",
        "posterUrl": "https://p.jpg", "posterBlurhash": "Lp", "slotDate": "2026-11-01", "status": "CONFIRMED"}],
        "page": 0, "hasNext": False})
    assert bookings.ui[0]["component"] == "booking_list"
    assert bookings.ui[0]["data"]["bookings"][0]["posterBlurhash"] == "Lp"
    assert "posterUrl" not in bookings.text and _model(bookings)["bookings"][0]["registrationId"] == "r-1"

    club_detail = {"id": "c-1", "name": "Trail Club", "slug": "trail-club", "tagline": "Walk with us",
                   "imgUrl": "https://c.jpg", "imgBlurhash": "Lc", "memberCount": 42, "founderId": "f-1",
                   "description": "x" * 1000, "categories": [{"id": "k", "name": "Outdoors", "slug": "outdoors"}],
                   "createdBy": "u-1"}
    club = ui.present_club(club_detail)
    row = club.ui[0]["data"]["clubs"][0]
    assert club.ui[0]["component"] == "club_list"
    assert row["categories"] == ["Outdoors"]  # the app's club card parser wants strings
    assert "founderId" not in row and "createdBy" not in row
    model = _model(club)
    assert "imgUrl" not in model and len(model["description"]) <= 401


def test_club_next_event_time_is_given_in_ist_words():
    page = ui.present_club_page({"data": [{"id": "c-1", "name": "Women Communitie", "slug": "women-communitie",
                                           "nextEventTitle": "Shimmer & Spice",
                                           "nextEventStartsAt": "2026-11-07T09:30:00Z"}]})
    club = _model(page)["clubs"][0]
    # 09:30 UTC is 3 PM in Hyderabad; given the raw string the model said "Saturday morning".
    assert club["nextEvent"] == "Shimmer & Spice, Sat, 7 Nov, 3:00 PM" and "nextEventStartsAt" not in club
    assert ui.format_instant("not a time") is None and ui.format_instant(None) is None
    # No next event is said outright: left blank, the model gave the club its neighbour's.
    assert ui.club_next_event({"name": "High Altitude Trek Club"}) == "none listed"


def test_cities_model_only():
    result = ui.present_cities({"cities": [
        {"id": "1", "name": "Hyderabad", "slug": "hyderabad", "state": "TS", "active": True, "latitude": 17.3},
        {"id": "2", "name": "Old", "slug": "old", "active": False}]})
    assert result.ui == ()
    assert _model(result) == {"cities": [{"id": "1", "name": "Hyderabad", "slug": "hyderabad"}]}


def test_event_detail_passes_club_slug_to_both_views():
    result = ui.present_event_detail(_event(clubSlug="trail-club"))
    assert result.ui[0]["data"]["event"]["clubSlug"] == "trail-club"
    assert _model(result)["clubSlug"] == "trail-club"


def test_booking_history_status_reaches_the_model_but_refund_amount_does_not():
    detail = ui.present_booking({"bookingId": "b-1", "eventTitle": "Trek", "status": "REFUNDED",
                                 "eventStatus": "LIVE", "admissionAllowed": False, "refundedAmount": 499})
    model = _model(detail)
    assert model["status"] == "REFUNDED" and model["admissionAllowed"] is False  # False survives pick()
    assert "refundedAmount" not in model
    assert detail.ui[0]["data"]["booking"]["refundedAmount"] == 499

    page = ui.present_booking_page({"data": [{"registrationId": "r-1", "eventTitle": "Trek",
                                              "status": "CONFIRMED", "eventStatus": "CANCELLED"}]})
    assert _model(page)["bookings"][0]["eventStatus"] == "CANCELLED"
    assert page.ui[0]["data"]["bookings"][0]["eventStatus"] == "CANCELLED"


def test_rsvp_request_is_model_only_without_email_or_payment_url():
    result = ui.present_rsvp_request(
        {"eventId": EVENT_ID, "status": "INVITED", "customerEmail": "ravi@example.com",
         "paymentLinkUrl": "https://rzp.io/l/abc", "invitedAt": "2026-10-30T10:00:00Z"}, event_id=EVENT_ID)
    assert result.ui == ()
    assert "ravi@example.com" not in result.text and "rzp.io" not in result.text
    assert _model(result) == {"requested": True, "eventId": EVENT_ID, "status": "INVITED",
                              "invitedAt": "2026-10-30T10:00:00Z", "paymentLinkSent": True}
    assert _model(ui.present_rsvp_request(None, event_id=EVENT_ID)) == {"eventId": EVENT_ID, "requested": False}


def _list_card(*titles: str) -> dict:
    return ui.ui_event("event_list", {"events": [{"id": f"e{i}", "title": t} for i, t in enumerate(titles)]})


def test_one_rounds_experience_lists_join_into_one_carousel():
    picnic = ui.ui_event("event_list", {"events": [{"id": "p", "title": "Sisterhood Picnic"}], "page": 0,
                                        "hasNext": False, "totalElements": 1})
    music = ui.ui_event("event_list", {"events": [{"id": "m", "title": "Paatala Pravaaham"},
                                                  {"id": "p", "title": "Sisterhood Picnic"}],
                                       "page": 0, "hasNext": True, "totalElements": 14})
    club = {"component": "club_list", "data": {"clubs": [{"slug": "ananda"}]}}
    assert ui.merge_event_lists([picnic, club, music]) == [
        {"component": "event_list", "data": {"events": [{"id": "p", "title": "Sisterhood Picnic"},
                                                        {"id": "m", "title": "Paatala Pravaaham"}],
                                             "page": 0, "hasNext": False, "totalElements": 2}},
        club]


def test_a_single_list_keeps_its_paging_and_a_shared_title_survives_the_join():
    page_two = ui.ui_event("event_list", {"events": [{"id": "a"}], "page": 1, "hasNext": True, "totalElements": 23})
    assert ui.merge_event_lists([page_two]) == [page_two]
    assert ui.merge_event_lists([]) == []
    first = ui.ui_event("event_list", {"title": "For you", "events": [{"id": "a"}]})
    second = ui.ui_event("event_list", {"title": "For you", "events": [{"id": "b"}]})
    assert ui.merge_event_lists([first, second])[0]["data"]["title"] == "For you"
    other = ui.ui_event("event_list", {"title": "Trending", "events": [{"id": "c"}]})
    assert "title" not in ui.merge_event_lists([first, other])[0]["data"]


def test_a_long_title_shortened_in_the_reply_still_names_its_card():
    # 2026-11-23 dev: 3 of the title's 8 words, so the pick stayed second with no badge.
    cards = [_list_card("School volunteering online or offline",
                        "12th Edition of Indian Photo Festival, India's Longest Running Photography Festival",
                        "Japanese Speed Date")]
    assert ui.highlight_event(cards, "Indian Photo Festival andi, adi free: photos chusthu relax.") == {
        "component": "highlight", "data": {"eventId": "e1"}}
    # One word in common, or the same run in two titles, still names none.
    assert ui.highlight_event(cards, "Anything with a festival feel?") is None
    twins = [_list_card("Indian Photo Festival: Week One", "Indian Photo Festival: Week Two")]
    assert ui.highlight_event(twins, "Indian Photo Festival is my pick.") is None


def test_highlight_names_the_card_the_reply_recommends():
    cards = [_list_card("School volunteering online or offline", "Trinket Tray Painting", "Stand-up Night Live")]
    assert ui.highlight_event(cards, "Trinket Tray Painting is my pick if you like making things.") == {
        "component": "highlight", "data": {"eventId": "e1"}}
    # Lower-case and partial titles still match on the distinctive words.
    assert ui.highlight_event(cards, "the trinket tray one is lovely")["data"]["eventId"] == "e1"


def test_a_title_written_in_full_wins_over_word_overlap():
    cards = [_list_card("Diwali party", "Diwali Banger", "Candle Painting at The Diwali Banger", "DIWALI PARTY")]
    # "Diwali" + "rooftop party" covered "Diwali party" as fully as "Diwali Banger": a tie, no highlight.
    reply = "The Diwali Banger on Saturday at Padel HY is a rooftop party with food and fireworks."
    assert ui.highlight_event(cards, reply)["data"]["eventId"] == "e1"
    # Of two titles written out, the longer one is the pick.
    assert ui.highlight_event(cards, "Candle Painting at The Diwali Banger is my pick.")["data"]["eventId"] == "e2"


def test_no_highlight_without_a_clear_single_match():
    cards = [_list_card("Trinket Tray Painting", "Pottery Painting Workshop")]
    assert ui.highlight_event(cards, "Saturday's packed, the sunrise trek is my pick.") is None  # not on screen
    assert ui.highlight_event(cards, "Both painting ones are fun.") is None  # tie
    assert ui.highlight_event([], "Trinket Tray Painting") is None
    # Generic words ("workshop", "night") never count as naming an experience.
    assert ui.highlight_event([_list_card("Comedy Night", "Board Game Night")], "a fun night out") is None
    # Only event lists: a single detail card has nothing to reorder.
    detail = ui.ui_event("event_detail", {"event": {"id": "e9", "title": "Trinket Tray Painting"}})
    assert ui.highlight_event([detail], "Trinket Tray Painting it is") is None


# ---- courses (Backend-Service docs/COURSES_FRONTEND.md §8, §9) ----------------------------------

RUN_ID = "a1b2c3d4-0000-4000-8000-0000000000c1"


def _session(day: str, start: str = "18:00:00", end: str = "19:00:00", **over) -> dict:
    return {"id": f"cs-{day}", "sessionDate": day, "startTime": start, "endTime": end, "status": "SCHEDULED", **over}


HALL_B = {"id": "v-2", "venueName": "Hall B", "address": "Madhapur", "locationLink": "https://maps/b"}
SESSIONS = [_session("2026-12-05"), _session("2026-12-06", "10:00:00", "12:00:00"),
            _session("2026-12-12", status="CANCELLED"),
            _session("2026-12-13", venue=HALL_B, courseSessionVenueId="v-2"), _session("2026-12-19")]


def _course(sessions: list[dict] | None = SESSIONS, **over) -> dict:
    """A course as the backend sends it: one slot, the run (first session start to last session end).
    Only the detail and the booking carry the sessions; pass sessions=None for a search row."""
    run = {"id": RUN_ID, "slotDate": "2026-12-05", "startTime": "18:00:00", "endDate": "2026-12-19",
           "endTime": "19:00:00", "timingType": "MULTI_DAY", "active": True, "salesClosed": False,
           "ticketAvailability": "AVAILABLE", **({"courseSessions": sessions} if sessions is not None else {})}
    return _event(**{"eventKind": "COURSE", "courseSessionCount": 4, "audience": "ADULTS_ONLY",
                     "skillLevel": "BEGINNER_FRIENDLY", "instructorName": "Asha Rao",
                     "learningOutcomes": ["Hold the pen at the right angle", "x" * 300],
                     "whatToBring": "A notebook; pens are provided.",
                     "timeSlots": [{"id": "ts-1", "venueName": "Studio A", "address": "Banjara Hills",
                                    "venueMode": "PHYSICAL", "scheduleSlots": [run]}], **over})


def test_a_course_row_counts_its_sessions_instead_of_one_long_date(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 10, 25, 9, 0))
    result = ui.present_event_page({"data": [_course(sessions=None), _event()], "page": 0, "hasNext": False,
                                    "totalElements": 2})
    course, event = _model(result)["events"]
    # Printed like any slot, the run read as one event lasting two weeks ("…6:00 PM to Sat, 19 Dec, 7:00 PM").
    assert course["slots"][0]["when"] == "4 sessions from Sat, 5 Dec, 6:00 PM to Sat, 19 Dec"
    assert course["course"] == {"sessions": 4, "audience": "ADULTS_ONLY", "skillLevel": "BEGINNER_FRIENDLY"}
    assert "course" not in event and event["slots"][0]["when"] == "Sun, 1 Nov, 5:00 AM to Mon, 2 Nov, 10:00 AM"
    # The card keeps the backend's names for the app (rows carry no sessions or course details).
    row = result.ui[0]["data"]["events"][0]
    assert row["eventKind"] == "COURSE" and row["courseSessionCount"] == 4 and "instructorName" not in row
    # ALL_AGES is no label at all, in the app or for the model.
    assert "audience" not in ui.model_event_row(_course(sessions=None, audience="ALL_AGES"))["course"]


def test_a_course_detail_gives_the_sessions_ahead_with_any_other_venue(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 6, 11, 0))  # during the second session
    result = ui.present_event_detail(_course())
    course = _model(result)["course"]
    assert course["instructor"] == "Asha Rao" and course["whatToBring"] == "A notebook; pens are provided."
    assert course["learningOutcomes"][0] == "Hold the pen at the right angle"
    assert len(course["learningOutcomes"][1]) == 201  # clipped, with the ellipsis
    assert course["schedule"] == [
        {"when": "Sun, 6 Dec, 10:00 AM to 12:00 PM"},  # still on: not over until it ends
        {"when": "Sat, 12 Dec, 6:00 PM to 7:00 PM", "cancelled": True},
        {"when": "Sun, 13 Dec, 6:00 PM to 7:00 PM", "venueName": "Hall B"},  # the name only, as the app lists it
        {"when": "Sat, 19 Dec, 6:00 PM to 7:00 PM"}]
    assert "moreSessions" not in course
    # The card has every session, past and cancelled ones too, under the backend's names (parseCourseSession).
    detail = result.ui[0]["data"]["event"]
    assert (detail["instructorName"], detail["audience"], detail["skillLevel"]) == (
        "Asha Rao", "ADULTS_ONLY", "BEGINNER_FRIENDLY")
    assert len(detail["learningOutcomes"][1]) == 300  # the app shows the host's whole line
    sessions = detail["timeSlots"][0]["scheduleSlots"][0]["courseSessions"]
    assert [s["sessionDate"] for s in sessions] == [s["sessionDate"] for s in SESSIONS]
    assert sessions[3]["venue"]["venueName"] == "Hall B" and sessions[3]["courseSessionVenueId"] == "v-2"
    assert sessions[2]["status"] == "CANCELLED"


def test_a_course_with_a_hidden_location_never_names_a_session_venue(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 1, 9, 0))
    result = ui.present_event_detail(_course(hideLocation=True))
    assert "Hall B" not in result.text and "Madhapur" not in result.text and "Studio A" not in result.text
    assert _model(result)["course"]["schedule"][3] == {"when": "Sun, 13 Dec, 6:00 PM to 7:00 PM"}


def test_a_long_course_shows_the_first_sessions_and_counts_the_rest(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 11, 1, 9, 0))
    days = [f"2026-12-{d:02d}" for d in range(1, 26)]
    course = _model(ui.present_event_detail(_course([_session(d) for d in days], courseSessionCount=25)))["course"]
    assert len(course["schedule"]) == ui.MODEL_COURSE_MAX_SESSIONS and course["moreSessions"] == 5
    assert course["schedule"][0]["when"] == "Tue, 1 Dec, 6:00 PM to 7:00 PM"


def test_a_course_is_booked_on_its_run(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 1, 9, 0))
    assert _buttons(ui.present_event_detail(_course())) == [
        {"screen": "choose_tickets", "params": {"eventId": EVENT_ID, "slotId": RUN_ID}}]
    # Registration closes by the first session; the course stays listed until the last one.
    closed = _course()
    closed["timeSlots"][0]["scheduleSlots"][0]["salesClosed"] = True
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 6, 11, 0))
    result = ui.present_event_detail(closed)
    assert _buttons(result) == [] and _model(result)["slots"][0]["salesClosed"] is True


def test_course_dates_in_words():
    assert ui.course_when("2026-12-05", "18:00:00", "2026-12-05", 1) == "1 session: Sat, 5 Dec, 6:00 PM"
    assert ui.course_when("2026-12-05", "18:00:00", "2026-12-19", None) == (
        "Sessions from Sat, 5 Dec, 6:00 PM to Sat, 19 Dec")
    assert ui.course_when("2026-12-05", "18:00", "2026-12-05", 2) == "2 sessions from Sat, 5 Dec, 6:00 PM"
    assert ui.course_when(None, "18:00", "2026-12-05", 2) is None
    assert ui.session_when({"sessionDate": "2026-12-05", "startTime": "18:00:00"}) == "Sat, 5 Dec, 6:00 PM"
    assert ui.session_when({"sessionDate": "bad", "startTime": "18:00:00"}) is None


def test_a_course_booking_says_when_and_where_it_meets_next():
    row = {"registrationId": "r-9", "bookingReference": "CMT-9", "eventTitle": "Calligraphy Basics",
           "eventSlug": "calligraphy-basics", "slotDate": "2026-11-17", "slotStartTime": "18:00:00",
           "slotEndDate": "2026-12-10", "slotEndTime": "19:00:00", "slotTimingType": "MULTI_DAY",
           "venueName": "Studio A", "status": "CONFIRMED", "eventStatus": "LIVE", "eventKind": "COURSE",
           "courseSessionCount": 8, "sessionsAttended": 1, "nextSessionDate": "2026-11-24",
           "nextSessionStartTime": "18:00:00", "nextSessionEndTime": "19:30:00", "nextSessionVenue": HALL_B}
    plain = {"registrationId": "r-1", "eventTitle": "Trek", "slotDate": "2026-11-01", "slotStartTime": "05:00",
             "status": "CONFIRMED", "eventKind": "EVENT"}
    result = ui.present_booking_page({"data": [row, plain], "hasNext": False})
    course, event = _model(result)["bookings"]
    assert course["when"] == "8 sessions from Tue, 17 Nov, 6:00 PM to Thu, 10 Dec"
    assert course["course"] == {"sessions": 8, "nextSession": "Tue, 24 Nov, 6:00 PM to 7:30 PM",
                                "nextSessionVenue": "Hall B", "attended": 1}
    assert "course" not in event and event["when"] == "Sun, 1 Nov, 5:00 AM"
    # None attended yet is still said; with no venue the next session is at the course's own.
    first = _model(ui.present_booking_page({"data": [{**row, "sessionsAttended": 0, "nextSessionVenue": None}]}))
    assert first["bookings"][0]["course"]["attended"] == 0
    assert "nextSessionVenue" not in first["bookings"][0]["course"]
    # The ticket card: parseRegisteredEventCard's eventKind / courseSessionCount / sessionsAttended, and next*.
    card = result.ui[0]["data"]["bookings"][0]
    assert (card["eventKind"], card["courseSessionCount"], card["sessionsAttended"]) == ("COURSE", 8, 1)
    assert card["nextSessionDate"] == "2026-11-24" and card["nextSessionVenue"]["venueName"] == "Hall B"


def test_a_course_pass_gives_its_sessions_ahead_with_their_venues(monkeypatch):
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 6, 9, 0))
    sessions = [{**SESSIONS[0], "attended": True, "checkedInAt": "2026-12-05T12:35:00Z"},
                *({**s, "attended": False} for s in SESSIONS[1:])]
    body = {"bookingId": "b-9", "bookingReference": "CMT-9", "eventTitle": "Calligraphy Basics",
            "eventDate": "2026-12-05", "eventTime": "18:00:00", "eventEndDate": "2026-12-19",
            "eventEndTime": "19:00:00", "venueName": "Studio A", "status": "CONFIRMED", "eventStatus": "LIVE",
            "admissionAllowed": True, "eventKind": "COURSE", "sessionsAttended": 1, "courseSessions": sessions}
    result = ui.present_booking(body)
    model = _model(result)
    assert model["when"] == "4 sessions from Sat, 5 Dec, 6:00 PM to Sat, 19 Dec"  # cancelled ones don't count
    course = model["course"]
    assert (course["sessions"], course["attended"]) == (4, 1)
    assert course["nextSession"] == "Sun, 6 Dec, 10:00 AM to 12:00 PM" and "nextSessionVenue" not in course
    assert [s["when"][:11] for s in course["schedule"]] == ["Sun, 6 Dec,", "Sat, 12 Dec", "Sun, 13 Dec", "Sat, 19 Dec"]
    assert course["schedule"][1]["cancelled"] is True and course["schedule"][2]["venueName"] == "Hall B"
    # The pass card keeps every session with the caller's own attendance (parseCourseSession).
    card = result.ui[0]["data"]["booking"]
    assert card["eventKind"] == "COURSE" and card["sessionsAttended"] == 1
    assert card["courseSessions"][0]["attended"] is True and card["courseSessions"][0]["checkedInAt"]
    # Next is the next one still on: a cancelled session is skipped, and a moved one names its venue.
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 12, 7, 9, 0))
    later = _model(ui.present_booking(body))["course"]
    assert later["nextSession"] == "Sun, 13 Dec, 6:00 PM to 7:00 PM" and later["nextSessionVenue"] == "Hall B"
    # Refunded: the backend sends no sessions, and nothing is made up.
    refunded = _model(ui.present_booking({**body, "status": "REFUNDED", "admissionAllowed": False,
                                          "courseSessions": None}))
    assert refunded["course"] == {"attended": 1}
    assert refunded["when"] == "Sessions from Sat, 5 Dec, 6:00 PM to Sat, 19 Dec"
