"""
The card contract with the app (docs/MOBILE_AGENT_DESIGN.md §4.3): what each `ui` event carries.

Response DTOs, the Python way: a pydantic model per card. Every card is a projection of a backend
DTO that keeps the BACKEND's field names, so the app's own parsers read it unchanged
(features/events/api/events-api.ts parseEvent, clubs-api.ts parseClubCard, tickets-api.ts
parseRegisteredEventCard). Each model names the DTO it projects and the app parser that reads it.

The declared fields are the allowlist (Jackson's ignoreUnknown): ui.py validates a backend row
into the card model and only these fields come out, so nothing else reaches the app (no audit
fields, no customer PII). A field is added to a card by adding it here.

The app runs builds that are months old, so this contract only grows: add fields or cards, never
rename, remove or change the meaning of one (a new meaning gets a new name). model_views.py has no
such rule: only this deploy reads it.

Two bases:
  Projection — backend rows. Strict types (no silent coercion: True is not 1, "9" is not 9), but
    tolerant of the backend: absent/empty values are dropped (never sent as null), a field with an
    unexpected type is dropped and logged rather than failing the card, a bad item in a list is
    dropped, and backend enum fields accept values this copy doesn't list yet (enums.py).
  AgentPayload — cards this service writes itself (action, highlight). Strict and closed: a wrong
    value is our bug, so it raises.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, OnErrorOmit, ValidationError, field_validator, model_validator
from pydantic.json_schema import models_json_schema

from agentic.agents.assistant.roles.customer.enums import (
    ActionScreen,
    BookingStatus,
    CourseAudience,
    CourseSessionStatus,
    CourseSkillLevel,
    EventKind,
    EventStatus,
    QrImageStatus,
    TicketAvailability,
    TierStatus,
    TimingType,
    VenueMode,
)
from agentic.core.utils import has_value

logger = logging.getLogger(__name__)

Number = int | float  # rupees, coordinates: an int stays an int (499, not 499.0)


class Projection(BaseModel):
    """Base of every projection of a backend row (cards here, model views in model_views.py)."""

    model_config = ConfigDict(extra="ignore", strict=True)

    @model_validator(mode="wrap")
    @classmethod
    def _tolerate_backend(cls, data: Any, handler: Any) -> Any:
        if not isinstance(data, Mapping):
            return handler(data)  # not an object: fails, and a list item is then dropped (OnErrorOmit)
        data = {k: v for k, v in data.items() if has_value(v)}
        try:
            return handler(data)
        except ValidationError as exc:
            # Field names only: values can be customer data.
            bad = {str(err["loc"][0]) for err in exc.errors() if err["loc"]}
            logger.warning("%s: dropped backend fields with unexpected types: %s", cls.__name__, sorted(bad))
            return handler({k: v for k, v in data.items() if k not in bad})


class AgentPayload(BaseModel):
    """Base of payloads this service authors: closed, and enum values must be listed."""

    model_config = ConfigDict(extra="forbid")


def project(view: type[BaseModel], row: Any) -> dict:
    """`row` as `view` declares it — declared fields only, in declaration order, empty ones dropped."""
    return view.model_validate(row).model_dump(mode="json", exclude_none=True)


# ---- courses (Backend-Service docs/COURSES_FRONTEND.md §8, §9, §14.3) -------------------------

class CourseSessionVenueCard(Projection):
    """A session's own venue (CourseSessionVenueResponseDTO). Absent = the course's venue."""

    id: str | None = None
    venueName: str | None = None
    address: str | None = None
    locationLink: str | None = None
    latitude: Number | None = None
    longitude: Number | None = None


class CourseSessionCard(Projection):
    """One session of a course's run (CourseSessionResponseDTO) — parseCourseSession, on the event
    detail and the booking. Cancelled sessions are listed too; the host's attendedCount is not."""

    id: str | None = None
    title: str | None = None
    sessionDate: str | None = None  # "2026-12-05"
    startTime: str | None = None  # "18:00:00"
    endTime: str | None = None
    status: CourseSessionStatus | str | None = None
    attended: bool | None = None  # the booking only: the caller's own pass was scanned
    checkedInAt: str | None = None  # the booking only, UTC
    courseSessionVenueId: str | None = None
    venue: CourseSessionVenueCard | None = None


# ---- events ---------------------------------------------------------------------------------

class ScheduleSlotCard(Projection):
    """One date/time of a time slot (EventScheduleSlotResponseDTO)."""

    id: str | None = None
    slotDate: str | None = None  # "2026-11-08"
    startTime: str | None = None  # "18:00:00"
    endDate: str | None = None
    endTime: str | None = None
    timingType: TimingType | str | None = None
    active: bool | None = None
    salesClosed: bool | None = None
    ticketAvailability: TicketAvailability | str | None = None
    # A course's one slot is its run (first session start to last session end); the detail lists its
    # sessions here. Search rows never carry them.
    courseSessions: list[OnErrorOmit[CourseSessionCard]] | None = None


class TimeSlotCard(Projection):
    """A venue with its dates. `id` is required by the app's parseVenue (detail screen)."""

    id: str | None = None
    venueName: str | None = None
    venueMode: VenueMode | str | None = None
    scheduleSlots: list[OnErrorOmit[ScheduleSlotCard]] = []


class TimeSlotDetailCard(TimeSlotCard):
    address: str | None = None
    locationLink: str | None = None
    latitude: Number | None = None
    longitude: Number | None = None


class EventRowCard(Projection):
    """A row of `event_list` (EventSummaryDTO) — parseEvent → EventCard."""

    id: str | None = None
    slug: str | None = None
    title: str | None = None
    shortDesc: str | None = None
    portraitImageUrl: str | None = None
    portraitBlurhash: str | None = None
    landscapeImageUrl: str | None = None
    landscapeBlurhash: str | None = None
    minimumBasePrice: Number | None = None
    clubName: str | None = None
    tags: list[OnErrorOmit[str]] | None = None
    communitieOriginal: bool | None = None
    ticketAvailability: TicketAvailability | str | None = None
    hideLocation: bool | None = None
    timeSlots: list[OnErrorOmit[TimeSlotCard]] = []
    eventKind: EventKind | str | None = None  # COURSE: one booking covers every session
    courseSessionCount: int | None = None  # a course's scheduled sessions


class GalleryImageCard(Projection):
    id: str | None = None
    imageUrl: str | None = None
    blurHash: str | None = None
    sortOrder: int | None = None


class EventDetailCard(EventRowCard):
    """`event_detail.event` (EventResponseDTO) — the row plus the detail page's fields."""

    timeSlots: list[OnErrorOmit[TimeSlotDetailCard]] = []  # with address, map link, coordinates
    longDesc: str | None = None
    note: str | None = None
    termsAndConditions: str | None = None
    previewImageUrl: str | None = None
    hostName: str | None = None
    clubId: str | None = None
    clubImgUrl: str | None = None
    status: EventStatus | str | None = None
    rsvpEnabled: bool | None = None
    rsvpInviteOnly: bool | None = None
    contestOnly: bool | None = None
    contestIds: list[OnErrorOmit[str]] | None = None
    clubSlug: str | None = None  # present only when the club's public profile is reachable
    galleryImages: list[OnErrorOmit[GalleryImageCard]] | None = None
    # A course's details (parseCourseDetails); an event never has them.
    instructorName: str | None = None
    learningOutcomes: list[OnErrorOmit[str]] | None = None
    audience: CourseAudience | str | None = None
    skillLevel: CourseSkillLevel | str | None = None
    whatToBring: str | None = None


# ---- tiers / cart ---------------------------------------------------------------------------

class TierCard(Projection):
    """A row of `ticket_tiers` (TicketTierResponseDTO) — the app's tier parser."""

    id: str | None = None
    name: str | None = None
    description: str | None = None
    price: Number | None = None
    isFree: bool | None = None
    availableTickets: int | None = None  # -1 = unlimited
    soldOut: bool | None = None
    salesClosed: bool | None = None
    minPerOrder: int | None = None
    maxPerOrder: int | None = None
    status: TierStatus | str | None = None
    isVisible: bool | None = None


class CartTierCard(Projection):
    ticketTierId: str | None = None
    ticketTierName: str | None = None
    quantity: int | None = None
    unitPrice: Number | None = None
    ticketTierSubtotal: Number | None = None


class CartCard(Projection):
    """`cart.cart` (CartResponseDTO minus customerId, appliedCouponId and audit fields)."""

    id: str | None = None
    eventId: str | None = None
    eventScheduleSlotId: str | None = None
    baseTicketAmount: Number | None = None
    ticketGstAmount: Number | None = None
    platformFeeAmount: Number | None = None
    platformFeeGstAmount: Number | None = None
    totalTaxAmount: Number | None = None
    grandTotalAmount: Number | None = None
    appliedCouponCode: str | None = None
    discountBaseAmount: Number | None = None
    netTicketBaseAmount: Number | None = None
    paymentRequired: bool | None = None
    cartTicketTiers: list[OnErrorOmit[CartTierCard]] = []


# ---- clubs ----------------------------------------------------------------------------------

class ClubCard(Projection):
    """A row of `club_list` (MobileHomeClubCardDTO) — parseClubCard. `categories` are plain names."""

    id: str | None = None
    name: str | None = None
    slug: str | None = None
    tagline: str | None = None
    imgUrl: str | None = None
    imgBlurhash: str | None = None
    memberCount: int | None = None
    joined: bool | None = None
    communitieOriginal: bool | None = None
    categories: list[OnErrorOmit[str]] | None = None
    nextEventId: str | None = None
    nextEventTitle: str | None = None
    nextEventStartsAt: str | None = None
    sticker: dict[str, Any] | None = None

    @field_validator("categories", mode="before")
    @classmethod
    def _category_names(cls, value: Any) -> Any:
        # The club detail DTO carries categories as objects; the card parser wants plain names.
        if not isinstance(value, list):
            return value
        names = (c.get("name") if isinstance(c, dict) else c for c in value)
        return [name for name in names if name]


# ---- bookings -------------------------------------------------------------------------------

class BookingRowCard(Projection):
    """A row of `booking_list` (CustomerRegisteredEventCardDTO) — parseRegisteredEventCard."""

    registrationId: str | None = None
    bookingReference: str | None = None
    eventTitle: str | None = None
    eventSlug: str | None = None
    posterUrl: str | None = None
    posterBlurhash: str | None = None
    slotDate: str | None = None
    slotStartTime: str | None = None
    slotEndDate: str | None = None
    slotEndTime: str | None = None
    slotTimingType: TimingType | str | None = None
    venueName: str | None = None
    status: BookingStatus | str | None = None
    eventStatus: EventStatus | str | None = None
    # A course booking (parseRegisteredEventCard reads the first three): the slot fields span the whole run,
    # and next* is the next session that hasn't ended (venue absent = the course's venue).
    eventKind: EventKind | str | None = None
    courseSessionCount: int | None = None
    sessionsAttended: int | None = None
    nextSessionDate: str | None = None
    nextSessionStartTime: str | None = None
    nextSessionEndTime: str | None = None
    nextSessionVenue: CourseSessionVenueCard | None = None


class BookingDetailCard(Projection):
    """`booking.booking` (BookingDetailsResponseDTO minus customerName/Email/Phone — PII stays out)."""

    bookingId: str | None = None
    bookingReference: str | None = None
    eventId: str | None = None
    eventScheduleSlotId: str | None = None
    eventTitle: str | None = None
    eventSlug: str | None = None
    portraitImageUrl: str | None = None
    eventDate: str | None = None
    eventTime: str | None = None
    eventEndDate: str | None = None
    eventEndTime: str | None = None
    timingType: TimingType | str | None = None
    eventLocationAddress: str | None = None
    eventLocationLink: str | None = None
    venueName: str | None = None
    meetingLink: str | None = None
    amount: Number | None = None
    bookedOn: str | None = None
    eventContactName: str | None = None
    eventContactPhone: str | None = None
    tickets: list[OnErrorOmit[dict[str, Any]]] | None = None
    qrImageUrl: str | None = None
    qrImageStatus: QrImageStatus | str | None = None
    googleCalendarUrl: str | None = None
    chat: dict[str, Any] | None = None
    status: BookingStatus | str | None = None
    eventStatus: EventStatus | str | None = None
    admissionAllowed: bool | None = None
    refundedAmount: Number | None = None
    # A course pass: every session with the caller's own `attended`, present only while the pass admits entry.
    eventKind: EventKind | str | None = None
    sessionsAttended: int | None = None
    courseSessions: list[OnErrorOmit[CourseSessionCard]] | None = None


# ---- hand-off / highlight (authored here) ---------------------------------------------------

class ActionTarget(AgentPayload):
    screen: ActionScreen
    params: dict[str, Any] = {}


class ActionCard(AgentPayload):
    """`action` — the app maps `target.screen` to a route; the agent never sends raw paths."""

    action: Literal["open"] = "open"
    label: str
    target: ActionTarget


class HighlightCard(AgentPayload):
    """`highlight` — not drawn: names the event_list card the reply recommends (shown first)."""

    eventId: str


CARD_MODELS: tuple[type[BaseModel], ...] = (
    EventRowCard, EventDetailCard, TierCard, CartCard, ClubCard, BookingRowCard, BookingDetailCard,
    ActionCard, HighlightCard,
)


def json_schema() -> dict:
    """The contract as JSON Schema (what the app's parsers can be tested against)."""
    _, schema = models_json_schema([(m, "serialization") for m in CARD_MODELS],
                                   title="Communitie assistant cards")
    return schema
