"""
Enum values the cards and model views carry (docs/MOBILE_AGENT_DESIGN.md §4.3).

Two kinds, handled oppositely:

OURS — values this service defines and the app switches on (card components, action screens).
  Strict: a value that isn't listed is a bug here, so building the card fails (in tests, not prod).

THE BACKEND'S — copies of the Java enums (Backend-Service .../services/enums/**). Documentation and
  safe comparisons only: card fields are typed `Enum | str`, so a value the backend adds later
  (Jackson's READ_UNKNOWN_ENUM_VALUES problem) passes through as a plain string instead of
  dropping the card. The app's own parsers already handle unknown values the same way.
  When a Java enum changes, update the copy here; nothing breaks in between.

REQUEST VALUES — copies of the Java enums this service SENDS (search filters, list filters). Strict
  the other way round: they are the `enum` in the tool schema, and a value the model makes up is
  dropped before the call, because the backend would reject it. A value the backend adds is simply
  not offered to the model until it is copied here.

StrEnum members compare equal to their strings, so `status == BookingStatus.CONFIRMED` works on raw
backend JSON and the members serialise as plain strings.
"""
from __future__ import annotations

from enum import StrEnum

# ---- ours (strict) --------------------------------------------------------------------------


class CardComponent(StrEnum):
    """`ui` event `component` — the app renders a card per value; unknown ones are skipped."""

    EVENT_LIST = "event_list"
    EVENT_DETAIL = "event_detail"
    TICKET_TIERS = "ticket_tiers"
    CART = "cart"
    CLUB_LIST = "club_list"
    BOOKING_LIST = "booking_list"
    BOOKING = "booking"
    ACTION = "action"
    HIGHLIGHT = "highlight"  # not drawn: names the event_list card shown first


class ActionScreen(StrEnum):
    """`action` card `target.screen` — the app maps each to a route (action-target.ts)."""

    EVENT = "event"
    CHECKOUT = "checkout"
    RSVP = "rsvp"
    BOOKING = "booking"
    CLUB = "club"
    TICKETS = "tickets"
    EXPLORE_MAP = "explore_map"
    CHOOSE_TICKETS = "choose_tickets"  # the app's own date, tier and quantity screens (design D10)
    SUPPORT = "support"  # Communitie's WhatsApp support chat; the link is the app's own, never sent from here


# ---- the backend's (tolerant) ---------------------------------------------------------------


class TicketAvailability(StrEnum):  # EventTicketAvailabilityEnum
    AVAILABLE = "AVAILABLE"
    SOLD_OUT = "SOLD_OUT"


class VenueMode(StrEnum):  # VenueModeEnum
    PHYSICAL = "PHYSICAL"
    ONLINE = "ONLINE"


class TimingType(StrEnum):  # SlotTimingTypeEnum
    SAME_DAY = "SAME_DAY"
    NEXT_DAY = "NEXT_DAY"
    MULTI_DAY = "MULTI_DAY"


class EventStatus(StrEnum):  # EventStatusEnum
    LIVE = "LIVE"
    DRAFT = "DRAFT"
    REVIEW = "REVIEW"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"


class TierStatus(StrEnum):  # TicketTierStatusEnum
    ACTIVE = "ACTIVE"
    INACTIVE = "INACTIVE"
    SOLD_OUT = "SOLD_OUT"


class BookingStatus(StrEnum):  # EventRegistrationStatusEnum
    CONFIRMED = "CONFIRMED"
    CANCELLED = "CANCELLED"
    REFUND_PENDING = "REFUND_PENDING"
    PARTIALLY_REFUNDED = "PARTIALLY_REFUNDED"
    REFUNDED = "REFUNDED"


class RsvpStatus(StrEnum):  # RsvpSubmissionStatusEnum
    SUBMITTED = "SUBMITTED"
    INVITED = "INVITED"
    PAID = "PAID"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"


class QrImageStatus(StrEnum):  # QrImageStatusEnum
    NONE = "NONE"
    PROCESSING = "PROCESSING"
    READY = "READY"


class HomeSection(StrEnum):  # MobileHomeSectionEnum (GET /customers/mobile/home `sections[].section`)
    PROMOTIONS = "PROMOTIONS"
    RECOMMENDED = "RECOMMENDED"
    NEARBY = "NEARBY"
    PICKED_FOR_YOU = "PICKED_FOR_YOU"
    FIND_YOUR_PEOPLE = "FIND_YOUR_PEOPLE"


class EventKind(StrEnum):  # EventKindEnum: a COURSE is one booking for a run of sessions
    EVENT = "EVENT"
    COURSE = "COURSE"


class CourseSessionStatus(StrEnum):  # CourseSessionStatusEnum
    SCHEDULED = "SCHEDULED"
    CANCELLED = "CANCELLED"


class CourseAudience(StrEnum):  # CourseAudienceEnum: a label the host picks; nobody's age is checked
    ALL_AGES = "ALL_AGES"
    ADULTS_ONLY = "ADULTS_ONLY"
    KIDS_ONLY = "KIDS_ONLY"


class CourseSkillLevel(StrEnum):  # CourseSkillLevelEnum
    BEGINNER_FRIENDLY = "BEGINNER_FRIENDLY"
    ALL_LEVELS = "ALL_LEVELS"
    INTERMEDIATE = "INTERMEDIATE"
    ADVANCED = "ADVANCED"


# ---- request values (strict: the tool schema's enums) ---------------------------------------


class DateWindow(StrEnum):  # EventDateWindowEnum (search dateWindow)
    TODAY = "TODAY"
    TOMORROW = "TOMORROW"
    THIS_WEEKEND = "THIS_WEEKEND"
    NEXT_WEEK = "NEXT_WEEK"
    THIS_MONTH = "THIS_MONTH"
    CUSTOM = "CUSTOM"  # with fromDate / toDate


class Vibe(StrEnum):  # EventVibeEnum (search vibes)
    MEET_NEW_PEOPLE = "MEET_NEW_PEOPLE"
    BREAK_A_SWEAT = "BREAK_A_SWEAT"
    UNWIND = "UNWIND"
    TRY_SOMETHING_NEW = "TRY_SOMETHING_NEW"
    GREAT_FOR_SOLO = "GREAT_FOR_SOLO"
    BEGINNER_FRIENDLY = "BEGINNER_FRIENDLY"


class PriceBand(StrEnum):  # EventPriceBandEnum (search priceBands)
    FREE = "FREE"
    UNDER_500 = "UNDER_500"
    FROM_500_TO_1000 = "FROM_500_TO_1000"
    ABOVE_1000 = "ABOVE_1000"


class SearchSort(StrEnum):  # EventSearchSortEnum (search sort)
    RECOMMENDED = "RECOMMENDED"
    MOST_POPULAR = "MOST_POPULAR"
    DATE_SOONEST = "DATE_SOONEST"
    PRICE_LOW_TO_HIGH = "PRICE_LOW_TO_HIGH"
    PRICE_HIGH_TO_LOW = "PRICE_HIGH_TO_LOW"
    NEAREST = "NEAREST"  # needs the app's location (lat/lng from the client context)


class BookingFilter(StrEnum):  # GET /customers/me/events `filter` (a string the backend parses; no Java enum)
    UPCOMING = "UPCOMING"
    PAST = "PAST"
    ALL = "ALL"


class KindFilter(StrEnum):  # EventKindEnum's values, as search `eventKinds` and GET /customers/me/events `kind`
    EVENT = "EVENT"
    COURSE = "COURSE"


class ClubEventsTiming(StrEnum):  # ClubEventsTimingFilterEnum (ALL is not offered to the model)
    UPCOMING = "UPCOMING"
    PAST = "PAST"
