"""
What the MODEL reads from each tool result (docs/MOBILE_AGENT_DESIGN.md D4, D5): the slim view.

The other half of contracts.py. A card there is what the app draws; a view here is the JSON the
model gets in the tool message, built by ui.py from the SAME backend rows. Same base
(contracts.Projection): declared fields are the allowlist, a field reaches the model only once
it's added here, types are checked and empty values dropped.

Not a contract with anyone: this is prompt tuning, and a change shows up in the model's replies,
not in a parser, so fields can be renamed or removed freely. Kept small on purpose: ids/slugs the
model needs for its next call, title, price, dates, availability and rsvp/contest flags. No image
URLs, blurhash, longDesc or T&C (tokens the model has nothing to say about), and no raw money it
could do its own sums with (ModelCart).

Fields marked "built" are computed by ui.py (slot lists, formatted totals), not copied.
"""
from __future__ import annotations

from pydantic import OnErrorOmit, field_validator

from agentic.agents.assistant.roles.customer.contracts import Projection
from agentic.agents.assistant.roles.customer.enums import (
    BookingStatus,
    CourseAudience,
    CourseSkillLevel,
    EventStatus,
    QrImageStatus,
    RsvpStatus,
    TicketAvailability,
    VenueMode,
)
from agentic.core.utils import clip

MODEL_TEXT_MAX = 400  # long free text (club description) is clipped for the model only
MODEL_ITEM_MAX = 200  # one learning outcome (the host may write 255)


# ---- courses --------------------------------------------------------------------------------

class ModelCourseSession(Projection):
    """One session still ahead, as the model may repeat it, and only what differs from the course."""

    when: str | None = None  # built: "Sat, 5 Dec, 6:00 PM to 7:00 PM" (ui.session_when)
    cancelled: bool | None = None  # built: true only
    # built: only when this session meets away from the course's own venue. The name alone, as the app's
    # session list shows it: with addresses, one prod course's detail doubled to ~1,000 tokens.
    venueName: str | None = None
    attended: bool | None = None  # built, bookings only: true when their pass was scanned


class ModelCourse(Projection):
    """What a course (eventKind COURSE) adds: one registration covers every session. Events have none.

    Built by ui.py. Rows get the count and the labels; the detail adds what the course page shows and the
    sessions ahead; a booking adds when and where it meets next and how many they've been to.
    """

    sessions: int | None = None  # scheduled sessions; cancelled ones don't count
    # Only ADULTS_ONLY or KIDS_ONLY: the app shows no badge for ALL_AGES, so neither does the model.
    audience: CourseAudience | str | None = None
    skillLevel: CourseSkillLevel | str | None = None
    instructor: str | None = None
    learningOutcomes: list[OnErrorOmit[str]] | None = None
    whatToBring: str | None = None
    schedule: list[ModelCourseSession] | None = None  # built: sessions not yet over, earliest first, capped
    moreSessions: int | None = None  # built: how many the cap left out
    nextSession: str | None = None  # built, bookings: the next session not yet over
    nextSessionVenue: str | None = None  # built, bookings: only when it isn't the course's own venue
    attended: int | None = None  # bookings: sessions their pass was scanned at

    @field_validator("whatToBring")
    @classmethod
    def _clip_text(cls, value: str | None) -> str | None:
        return clip(value, MODEL_TEXT_MAX) if value else value

    @field_validator("learningOutcomes")
    @classmethod
    def _clip_items(cls, value: list[str] | None) -> list[str] | None:
        return [clip(item, MODEL_ITEM_MAX) for item in value] if value else value


# ---- events ---------------------------------------------------------------------------------

class ModelSlot(Projection):
    """One active schedule slot, flattened with its venue (inactive slots dropped, like the app)."""

    id: str | None = None
    when: str | None = None  # built: "Sun, 8 Nov, 11:00 AM" (ui.format_when), not raw date + time
    salesClosed: bool | None = None
    ticketAvailability: TicketAvailability | str | None = None
    # From the slot's venue, not the schedule slot: "Private location (shared after booking)" when
    # the event hides its location; address on the detail view only.
    venueName: str | None = None
    venueMode: VenueMode | str | None = None
    address: str | None = None


class ModelEvent(Projection):
    """An event row (search, recommended, suggested)."""

    id: str | None = None
    slug: str | None = None
    title: str | None = None
    shortDesc: str | None = None
    # built: the cheapest ticket type costs nothing (minimumBasePrice 0). Not that all do: the event row
    # has no other price, and named "free", it got Kite Flying Festival (free kids, ₹299 adults) called
    # free (2026-11-24 eval). Only the tiers' `isFree` says whether every option is.
    freeOption: bool | None = None
    clubName: str | None = None
    tags: list[OnErrorOmit[str]] | None = None
    communitieOriginal: bool | None = None
    ticketAvailability: TicketAvailability | str | None = None
    rsvpEnabled: bool | None = None
    rsvpInviteOnly: bool | None = None
    contestOnly: bool | None = None
    # built: ui.booking_note for invite-only and contest-only; on the detail view, the Choose tickets button
    bookingNote: str | None = None
    forYou: str | None = None  # built: ui.for_you, recommendations only, and only on a real match
    # built: a course's one slot is the whole run, so its `when` counts the sessions ("8 sessions from …")
    slots: list[ModelSlot] = []  # built: earliest first, capped (ui.MODEL_*_MAX_SLOTS)
    moreSlots: int | None = None  # built: how many the cap left out
    course: ModelCourse | None = None  # built: courses only


class ModelEventDetail(ModelEvent):
    note: str | None = None
    hostName: str | None = None
    clubId: str | None = None
    # Present only when the club's public profile is reachable: the model's cue that get_club /
    # get_club_events / open_in_app(club) will work for this event.
    clubSlug: str | None = None
    status: EventStatus | str | None = None


# ---- tiers / cart ---------------------------------------------------------------------------

class ModelTier(Projection):
    """A visible, non-INACTIVE tier (the app's parseTicketTier rule).

    No price or seat count: given them, the model quoted both in chat and worked out totals of its
    own (2026-11-04 live eval), whatever the prompt said. The flags are what it needs to advise.
    """

    id: str | None = None
    name: str | None = None
    description: str | None = None
    isFree: bool | None = None
    cheapest: bool | None = None  # built: the lowest price among tiers with different prices
    # No fewLeft: given it, the model wrote "only a few left, so it's worth grabbing" while the prompt says it's
    # never told how many are left (26 Nov judge). The app's ticket screen shows what's left.
    soldOut: bool | None = None
    salesClosed: bool | None = None
    minPerOrder: int | None = None
    maxPerOrder: int | None = None


class ModelCartTicket(Projection):
    ticketTierName: str | None = None
    quantity: int | None = None


class ModelCart(Projection):
    """No cart id (the executor injects it), no raw amounts and no unit prices.

    Given unitPrice x quantity the model did its own math and quoted the pre-GST base (Rs 900) as
    "the total" instead of grandTotalAmount (Rs 1,109.20) in a 2026-10-28 live eval. It now gets
    only pre-formatted strings to quote verbatim.
    """

    eventId: str | None = None
    eventScheduleSlotId: str | None = None
    appliedCouponCode: str | None = None
    paymentRequired: bool | None = None
    tickets: list[OnErrorOmit[ModelCartTicket]] = []  # built from cartTicketTiers
    grandTotal: str | None = None  # built, voice only: "₹1,109.20", incl. GST + platform fee (ui.format_inr)
    couponDiscount: str | None = None  # built: only when a coupon took something off


# ---- cities / clubs -------------------------------------------------------------------------

class ModelCity(Projection):
    id: str | None = None
    name: str | None = None
    slug: str | None = None


class ModelClub(Projection):
    id: str | None = None
    name: str | None = None
    slug: str | None = None
    tagline: str | None = None
    memberCount: int | None = None
    joined: bool | None = None
    communitieOriginal: bool | None = None
    categories: list[OnErrorOmit[str]] | None = None
    nextEvent: str | None = None  # built: ui.club_next_event, "The Discovery Trail, Sat, 7 Nov, 5:30 AM"


class ModelClubDetail(ModelClub):
    description: str | None = None
    cityName: str | None = None
    captainName: str | None = None

    @field_validator("description", "cityName", "captainName")
    @classmethod
    def _clip(cls, value: str | None) -> str | None:
        return clip(value, MODEL_TEXT_MAX) if value else value


# ---- bookings -------------------------------------------------------------------------------

class ModelBookingRow(Projection):
    registrationId: str | None = None
    bookingReference: str | None = None
    eventTitle: str | None = None
    eventSlug: str | None = None
    when: str | None = None  # built: see ModelSlot.when
    venueName: str | None = None
    status: BookingStatus | str | None = None
    eventStatus: EventStatus | str | None = None
    course: ModelCourse | None = None  # built: course bookings only


class ModelBookingTicket(Projection):
    ticketTierName: str | None = None
    quantity: int | None = None


class ModelBookingDetail(Projection):
    """status/eventStatus/admissionAllowed: a refunded or cancelled booking is still listed (as
    history), so the model must not call it "you're going". refundedAmount stays app-only."""

    bookingId: str | None = None
    bookingReference: str | None = None
    eventId: str | None = None
    eventTitle: str | None = None
    eventSlug: str | None = None
    when: str | None = None  # built: see ModelSlot.when
    venueName: str | None = None
    eventLocationAddress: str | None = None
    meetingLink: str | None = None
    bookedOn: str | None = None
    eventContactName: str | None = None
    qrImageStatus: QrImageStatus | str | None = None
    status: BookingStatus | str | None = None
    eventStatus: EventStatus | str | None = None
    admissionAllowed: bool | None = None
    tickets: list[OnErrorOmit[ModelBookingTicket]] = []
    chatJoined: bool | None = None  # built from chat.joined
    course: ModelCourse | None = None  # built: course bookings only


class ModelPastExperience(Projection):
    """Handed to the model alongside recommendations (~20 tokens each), so it can pick which card
    to highlight and say why. Model-only; never a card."""

    title: str | None = None
    date: str | None = None


class ModelRsvpRequest(Projection):
    """CustomerRsvpSubmissionResponseDTO minus customerEmail (PII) and paymentLinkUrl (the model
    never relays a URL; the event page shows the pay button). There is no RSVP-request card."""

    requested: bool | None = None  # built: False = no request (backend 404); then only eventId
    eventId: str | None = None
    slotId: str | None = None
    status: RsvpStatus | str | None = None
    createdDate: str | None = None
    invitedAt: str | None = None
    rejectedAt: str | None = None
    expiredAt: str | None = None
    bookingReference: str | None = None
    registrationStatus: BookingStatus | str | None = None
    paymentLinkSent: bool | None = None  # built: INVITED only
