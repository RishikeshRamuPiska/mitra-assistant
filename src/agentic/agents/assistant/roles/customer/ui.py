"""
UI presenters — one backend result, two views (docs/MOBILE_AGENT_DESIGN.md D4, D5, §4.3).

Every tool result is turned into:
  (a) a slim JSON string for the MODEL — ids/slugs it needs for the next call, title, price, dates
      (incl. endDate/timingType), availability and rsvp/contest flags. No image URLs, blurhash,
      longDesc or T&C: they cost tokens and the model has nothing to say about them.
  (b) `ui` events for the APP — backend DTO projections that keep the BACKEND's field names, so the
      app's existing parsers (features/events/api/events-api.ts parseEvent, parseClubCard, …) read
      them unchanged and what the user sees matches the rest of the app, images included.

Both views are built here, by the server, from the SAME rows — the model never authors a card, so
it cannot put a wrong price, image or availability on screen (D4), and it sees exactly the rows the
user sees (D5). Filters the app applies (inactive schedule slots, invisible/INACTIVE tiers, hidden
venues) are mirrored in the model view for the same reason.

The shapes are DTOs: the app's cards in contracts.py (the contract, design doc §4.3), the model's
views in model_views.py. This file decides which rows go where and builds them with project().
`facts` on a ToolResult carries server-side state for the executor (selected event flags, cart id);
it is never sent to the model or the app.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, NamedTuple

from agentic.agents.assistant.roles.customer.contracts import (
    ActionCard,
    ActionTarget,
    BookingDetailCard,
    BookingRowCard,
    CartCard,
    ClubCard,
    EventDetailCard,
    EventRowCard,
    HighlightCard,
    TierCard,
    project,
)
from agentic.agents.assistant.roles.customer.enums import (
    ActionScreen,
    BookingStatus,
    CardComponent,
    CourseAudience,
    CourseSessionStatus,
    EventKind,
    EventStatus,
    RsvpStatus,
    TicketAvailability,
    TierStatus,
    VenueMode,
)
from agentic.agents.assistant.roles.customer.model_views import (
    ModelBookingDetail,
    ModelBookingRow,
    ModelCart,
    ModelCity,
    ModelClub,
    ModelClubDetail,
    ModelCourse,
    ModelCourseSession,
    ModelEvent,
    ModelEventDetail,
    ModelPastExperience,
    ModelRsvpRequest,
    ModelSlot,
    ModelTier,
)
from agentic.core.error_codes import ToolErrorCode
from agentic.core.utils import compact_json, dicts, is_int, is_number, tool_error, unwrap


class ToolResult(NamedTuple):
    """What every tool handler (and executor.execute_tool) returns."""

    text: str  # model view — the tool message content
    ui: tuple[dict, ...] = ()  # ordered {"component", "data"} events for the app
    facts: Mapping[str, Any] | None = None  # server-only state for the executor; never streamed


# ---- Model view caps (the view shapes are in model_views.py) ---------------------------------

# A card shows one schedule label; give the model a few slots so it can pick one, not a series dump.
MODEL_ROW_MAX_SLOTS = 3
MODEL_DETAIL_MAX_SLOTS = 20
MODEL_PAST_EXPERIENCES_MAX = 5
MODEL_COURSE_MAX_SESSIONS = 20  # a course's sessions still ahead (the backend allows 120)

# Event flags the executor remembers per event id (start_checkout routing).
EVENT_FLAG_FIELDS = ("rsvpEnabled", "rsvpInviteOnly", "contestOnly", "slug")
_PRIVATE_VENUE = "Private location (shared after booking)"


# ---- helpers --------------------------------------------------------------------------------

def ui_event(component: CardComponent | str, data: Mapping) -> dict:
    """A `ui` event. An unknown component raises: the app only draws the listed ones."""
    return {"component": CardComponent(component).value, "data": data}


def is_invite_only(event: Mapping) -> bool:
    """Same rule as the backend's CartService: rsvpInviteOnly means nothing without rsvpEnabled.

    The column defaults to true, so every ordinary non-RSVP event carries rsvpInviteOnly=true.
    """
    return event.get("rsvpEnabled") is True and event.get("rsvpInviteOnly") is not False


def _parse_when(date: Any, time: Any) -> tuple[datetime, bool] | None:
    """(moment, has a time). Backend dates are yyyy-MM-dd, times HH:mm or HH:mm:ss."""
    if not isinstance(date, str):
        return None
    for text, fmt in ((f"{date} {time}"[:16], "%Y-%m-%d %H:%M"), (date, "%Y-%m-%d")):
        try:
            return datetime.strptime(text, fmt), fmt.endswith("%M")
        except ValueError:
            continue
    return None


def _time_label(moment: datetime) -> str:
    return f"{moment.hour % 12 or 12}:{moment:%M} {moment:%p}"


def _when_label(moment: datetime, has_time: bool) -> str:
    day = f"{moment:%a}, {moment.day} {moment:%b}"
    if not has_time:
        return day
    return f"{day}, {_time_label(moment)}"


def format_when(date: Any, time: Any = None, end_date: Any = None, end_time: Any = None) -> str | None:
    """Backend date + time -> the words the model may repeat: "Sun, 8 Nov, 11:00 AM".

    Given a bare date the model worked out the weekday itself and got it wrong, and it read 15:30 as
    "five thirty" (2026-11-04 live eval). A slot running past midnight or over days names its end.
    """
    start = _parse_when(date, time)
    if start is None:
        return None
    label = _when_label(*start)
    end = _parse_when(end_date, end_time)
    return f"{label} to {_when_label(*end)}" if end and end[0].date() != start[0].date() else label


def format_instant(value: Any) -> str | None:
    """An ISO instant ("2026-11-07T09:30:00Z", UTC) -> IST words: "Sat, 7 Nov, 3:00 PM".

    Given the raw UTC string, the model read 09:30Z as "Saturday morning" for a 3 PM event (2026-11-05).
    """
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return _when_label(moment.astimezone(_IST), True)


def _location_hidden(event: Mapping, time_slot: Mapping) -> bool:
    # Same rule as the app's parseVenue: an online venue has nothing physical to hide.
    return event.get("hideLocation") is True and time_slot.get("venueMode") != VenueMode.ONLINE


def _tier_visible(tier: Mapping) -> bool:
    # Same predicate as the app's parseTicketTier.
    return tier.get("isVisible") is not False and tier.get("status") != TierStatus.INACTIVE


# ---- events ---------------------------------------------------------------------------------

_IST = timezone(timedelta(hours=5, minutes=30), "IST")  # no DST, so a fixed offset is exact


def _now() -> datetime:
    """Now in IST, naive like the backend's slot dates and times (a seam for tests)."""
    return datetime.now(_IST).replace(tzinfo=None)


def _slot_over(slot: Mapping, now: datetime) -> bool:
    """Whether a schedule slot has ended: its end, else start + duration, else its start is past.

    A slot whose date doesn't parse is never treated as over.
    """
    start = _parse_when(slot.get("slotDate"), slot.get("startTime"))
    if start is None:
        return False
    end = _parse_when(slot.get("endDate") or slot.get("slotDate"), slot.get("endTime"))
    if end is not None and slot.get("endTime"):
        return end[0] <= now
    minutes = slot.get("durationMinutes")
    if is_int(minutes) and minutes > 0:
        return start[0] + timedelta(minutes=minutes) <= now
    return start[0] <= now if start[1] else start[0].date() < now.date()


def upcoming_only(event: Mapping) -> Mapping:
    """The event without schedule slots that have already ended.

    The backend still lists today's finished slots, and the app's card shows the earliest one, so a
    weekend search showed "Wed, 4 Nov, 9:00 AM" on Wednesday evening and the model talked about it
    (2026-11-04). If every slot is over, the event is left as it is rather than shown with none.
    """
    now = _now()
    slots = [s for ts in dicts(event.get("timeSlots")) for s in dicts(ts.get("scheduleSlots"))]
    if not slots or all(_slot_over(s, now) for s in slots) or not any(_slot_over(s, now) for s in slots):
        return event
    time_slots = []
    for ts in dicts(event.get("timeSlots")):
        upcoming = [s for s in dicts(ts.get("scheduleSlots")) if not _slot_over(s, now)]
        if upcoming:
            time_slots.append({**ts, "scheduleSlots": upcoming})
    return {**event, "timeSlots": time_slots}


# ---- courses (Backend-Service docs/COURSES_FRONTEND.md §8, §9) --------------------------------
# A course is an event with eventKind COURSE and ONE schedule slot, its run: from the first session's start
# to the last one's end. The run holds the price, the seats, the registration close and every booking; the
# sessions hang off it (`courseSessions`, on the detail and the booking only).


def is_course(row: Mapping) -> bool:
    """An event row, an event detail or a booking of a course."""
    return row.get("eventKind") == EventKind.COURSE


def course_when(date: Any, time: Any, end_date: Any, sessions: Any) -> str | None:
    """A course's run in words the model may repeat: "8 sessions from Sat, 5 Dec, 6:00 PM to Sun, 27 Dec".

    format_when printed the run like any slot, "Sat, 5 Dec, 6:00 PM to Sun, 24 Jan, 8:00 PM": one event
    running for seven weeks. The count says it meets on some of those days; the first session's time is
    the run's start.
    """
    start = _parse_when(date, time)
    if start is None:
        return None
    first = _when_label(*start)
    count = sessions if is_int(sessions) and sessions > 0 else None
    if count == 1:
        return f"1 session: {first}"
    end = _parse_when(end_date, None)
    span = f" to {_when_label(end[0], False)}" if end and end[0].date() != start[0].date() else ""
    return f"{f'{count} sessions' if count else 'Sessions'} from {first}{span}"


def session_when(session: Mapping) -> str | None:
    """One session: "Sat, 5 Dec, 6:00 PM to 7:00 PM" (a session starts and ends on its own date)."""
    start = _parse_when(session.get("sessionDate"), session.get("startTime"))
    if start is None:
        return None
    end = _parse_when(session.get("sessionDate"), session.get("endTime"))
    label = _when_label(*start)
    if start[1] and end and end[1] and end[0] > start[0]:
        return f"{label} to {_time_label(end[0])}"
    return label


def _session_over(session: Mapping, now: datetime) -> bool:
    end = _parse_when(session.get("sessionDate"), session.get("endTime") or session.get("startTime"))
    if end is None:
        return False
    return end[0] <= now if end[1] else end[0].date() < now.date()


def _sessions_ahead(sessions: list[dict]) -> list[dict]:
    """Sessions not yet over, earliest first; cancelled ones included (the course page shows them too)."""
    now = _now()
    ahead = [s for s in sessions if not _session_over(s, now)]
    return sorted(ahead, key=lambda s: (str(s.get("sessionDate", "")), str(s.get("startTime", ""))))


def _course_run(event: Mapping) -> tuple[Mapping, Mapping] | None:
    """(venue, run) of a course detail: the schedule slot that carries `courseSessions`, as the app finds it."""
    for ts in dicts(event.get("timeSlots")):
        for s in dicts(ts.get("scheduleSlots")):
            if isinstance(s.get("courseSessions"), list):
                return ts, s
    return None


def _model_schedule(sessions: list[dict], *, hidden: bool = False) -> tuple[list[dict], int]:
    """The sessions ahead for the model, capped. A session's venue is named only when it isn't the course's
    own (the backend sends `venue` only then): one prod course holds 7 of its 8 sessions elsewhere."""
    ahead = _sessions_ahead(sessions)
    schedule = []
    for s in ahead[:MODEL_COURSE_MAX_SESSIONS]:
        own = s.get("venue")
        venue = own if isinstance(own, dict) and not hidden else {}
        schedule.append(project(ModelCourseSession, {
            "when": session_when(s),
            "cancelled": True if s.get("status") == CourseSessionStatus.CANCELLED else None,
            "venueName": venue.get("venueName"),
            "attended": True if s.get("attended") is True else None,
        }))
    return schedule, max(0, len(ahead) - MODEL_COURSE_MAX_SESSIONS)


def _audience(value: Any) -> Any:
    # The app shows no badge for ALL_AGES (COURSES_FRONTEND.md §14.1), so the model isn't told either.
    return None if value == CourseAudience.ALL_AGES else value


def model_course(event: Mapping, *, detail: bool = False) -> dict | None:
    """`course` on an event row or detail: None for an event."""
    if not is_course(event):
        return None
    course: dict[str, Any] = {"sessions": event.get("courseSessionCount"),
                              "audience": _audience(event.get("audience")), "skillLevel": event.get("skillLevel")}
    if detail:
        run = _course_run(event)
        schedule, more = (_model_schedule(dicts(run[1].get("courseSessions")),
                                          hidden=_location_hidden(event, run[0])) if run else ([], 0))
        course |= {"instructor": event.get("instructorName"), "learningOutcomes": event.get("learningOutcomes"),
                   "whatToBring": event.get("whatToBring"), "schedule": schedule, "moreSessions": more or None}
    return project(ModelCourse, course)


def _next_session(row: Mapping) -> dict:
    """A booking row's next session (`nextSession*`), as `nextSession` and `nextSessionVenue` words."""
    when = session_when({"sessionDate": row.get("nextSessionDate"), "startTime": row.get("nextSessionStartTime"),
                         "endTime": row.get("nextSessionEndTime")})
    own = row.get("nextSessionVenue")
    venue = own if isinstance(own, dict) else {}
    return {"nextSession": when, "nextSessionVenue": venue.get("venueName") if when else None}


def booking_course(booking: Mapping) -> dict | None:
    """`course` on a booking row (next session, sessions attended) or a booking's detail (its sessions ahead,
    with their venues: the pass shows every venue, hidden or not). None for an event's booking."""
    if not is_course(booking):
        return None
    course: dict[str, Any] = {"sessions": booking.get("courseSessionCount"),
                              "attended": booking.get("sessionsAttended")}
    if "courseSessions" in booking:  # the detail; present only while the pass admits entry
        sessions = dicts(booking.get("courseSessions"))
        scheduled = [s for s in sessions if s.get("status") != CourseSessionStatus.CANCELLED]
        upcoming = _sessions_ahead(scheduled)
        nxt = upcoming[0] if upcoming else {}
        schedule, more = _model_schedule(sessions)
        course |= {"sessions": len(scheduled) or None, "schedule": schedule, "moreSessions": more or None,
                   **_next_session({"nextSessionDate": nxt.get("sessionDate"),
                                    "nextSessionStartTime": nxt.get("startTime"),
                                    "nextSessionEndTime": nxt.get("endTime"), "nextSessionVenue": nxt.get("venue")})}
    else:
        course |= _next_session(booking)
    return project(ModelCourse, course)


def ui_event_row(event: Mapping) -> dict:
    return project(EventRowCard, upcoming_only(event))


def ui_event_detail(event: Mapping) -> dict:
    return project(EventDetailCard, upcoming_only(event))


def _model_slots(event: Mapping, limit: int, with_address: bool = False) -> tuple[list[dict], int]:
    """Active schedule slots flattened with their venue, earliest first, capped at `limit`."""
    venue_keys = ("venueName", "venueMode") + (("address",) if with_address else ())
    event = upcoming_only(event)
    flat = []
    for ts in dicts(event.get("timeSlots")):
        if _location_hidden(event, ts):
            venue = {"venueName": _PRIVATE_VENUE}
        else:
            venue = {k: ts.get(k) for k in venue_keys}
        for s in dicts(ts.get("scheduleSlots")):
            if s.get("active") is False:  # the app drops these too
                continue
            if is_course(event):
                when = course_when(s.get("slotDate"), s.get("startTime"), s.get("endDate"),
                                   event.get("courseSessionCount"))
            else:
                when = format_when(s.get("slotDate"), s.get("startTime"), s.get("endDate"), s.get("endTime"))
            flat.append((str(s.get("slotDate", "")), str(s.get("startTime", "")), project(ModelSlot, {
                **s, **venue, "when": when,
            })))
    flat.sort(key=lambda s: s[:2])
    return [s[2] for s in flat[:limit]], max(0, len(flat) - limit)


def _is_free(event: Mapping) -> bool | None:
    price = event.get("minimumBasePrice")
    return price == 0 if is_number(price) else None


def booking_note(event: Mapping) -> str | None:
    """How this experience is booked, when it isn't the normal way, in words the model can't miss.

    The flags alone weren't enough: offered an invite-only experience, the model asked how many
    tickets to book (2026-11-04 eval).
    """
    if event.get("contestOnly"):
        return "Contest only: tickets are won through its contest, never bought. Say so and offer to open it."
    if is_invite_only(event):
        return "Invite only: the user requests a spot on its page and the host approves. Say so; never offer tickets."
    return None


def model_event_row(event: Mapping, for_you: str | None = None) -> dict:
    slots, more = _model_slots(event, MODEL_ROW_MAX_SLOTS)
    return project(ModelEvent, {**event, "freeOption": _is_free(event), "rsvpInviteOnly": is_invite_only(event),
                                "bookingNote": booking_note(event), "forYou": for_you,
                                "slots": slots,
                                "moreSlots": more or None,
                                "course": model_course(event)})


def model_event_detail(event: Mapping) -> dict:
    slots, more = _model_slots(event, MODEL_DETAIL_MAX_SLOTS, with_address=True)
    return project(ModelEventDetail, {**event, "freeOption": _is_free(event), "rsvpInviteOnly": is_invite_only(event),
                                      "bookingNote": booking_note(event),
                                      "slots": slots,
                                      "moreSlots": more or None,
                                      "course": model_course(event, detail=True)})


def event_flags(event: Mapping) -> dict:
    return {k: event.get(k) for k in EVENT_FLAG_FIELDS}


def present_event_page(body: Any, *, title: str | None = None, model_extra: Mapping | None = None) -> ToolResult:
    """search_events — a PageResponse {data[], page, hasNext, totalElements…}."""
    body = body if isinstance(body, dict) else {}
    rows = dicts(body.get("data"))
    page = body.get("page", 0)
    has_next = bool(body.get("hasNext"))
    total = body.get("totalElements", len(rows))
    return _present_event_rows(rows, title=title, page=page, has_next=has_next, total=total,
                               model_extra=model_extra)


def present_event_rows(rows: Any, *, title: str | None = None, model_extra: Mapping | None = None,
                       for_you: Mapping[str, str] | None = None) -> ToolResult:
    """Un-paged event lists (recommended, suggested). `model_extra` adds model-only context keys;
    `for_you` (event id -> reason) adds a model-only `forYou` to the matching rows."""
    rows = dicts(rows)
    return _present_event_rows(rows, title=title, page=0, has_next=False, total=len(rows),
                               model_extra=model_extra, for_you=for_you)


def _present_event_rows(rows: list[dict], *, title: str | None, page: Any, has_next: bool,
                        total: Any, model_extra: Mapping | None = None,
                        for_you: Mapping[str, str] | None = None) -> ToolResult:
    reasons = for_you or {}
    model = {"shownToUser": len(rows), "page": page, "hasNext": has_next, "totalElements": total,
             "events": [model_event_row(e, reasons.get(e.get("id"))) for e in rows], **(model_extra or {})}
    if not rows:
        # No cards on an empty result. Told only that nothing was shown, the model offered "a free walk
        # next week at LB Nagar" that no tool had returned (2026-11-15 eval), so the result says what to do.
        model.setdefault("note", "Nothing matched, so no cards are shown. Say so and offer to widen the search; "
                                 "never name an experience no tool has returned.")
        return ToolResult(compact_json(model))
    if len(rows) > 1:
        # Every card is on screen, yet replies named two or three of them (4 scenarios, 2026-11-15 eval).
        model["pickOne"] = "Unless they asked to compare, name only the one you pick; the rest are on screen."
    data: dict = {"events": [ui_event_row(e) for e in rows], "page": page, "hasNext": has_next,
                  "totalElements": total}
    if title:
        data = {"title": title, **data}
    flags = {e["id"]: event_flags(e) for e in rows if e.get("id")}
    return ToolResult(compact_json(model), (ui_event(CardComponent.EVENT_LIST, data),), {"event_flags": flags})


# Words that don't tell one experience from another, so they never count as naming one.
_GENERIC_TITLE_WORDS = frozenset({
    "the", "and", "with", "for", "from", "into", "your", "our", "this", "that", "edition", "session",
    "sessions", "workshop", "event", "experience", "night", "day", "live", "class", "meetup",
})
_WORD_RE = re.compile(r"[a-z0-9]+")


def search_word(text: str) -> str | None:
    """The longest distinctive word, for a search retry when the full text matched nothing."""
    words = sorted(_title_words(text), key=len, reverse=True)
    return words[0] if words else None


def _title_words(title: Any) -> set[str]:
    if not isinstance(title, str):
        return set()
    return {w for w in _WORD_RE.findall(title.lower()) if len(w) >= 3 and w not in _GENERIC_TITLE_WORDS}


# Title words that say nothing about the activity, so they never link a card to a past experience
# ("Salsa Basics" is not like "Pottery Basics"; a cricket league is not like a football league).
_NOT_AN_ACTIVITY = frozenset({
    "basics", "beginner", "beginners", "intro", "introduction", "advanced", "league", "club", "community",
    "social", "party", "fest", "festival", "edition", "special", "weekend", "weekday", "morning", "evening",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "hyderabad", "communitie",
})


def _activity_words(text: Any) -> set[str]:
    return _title_words(text) - _NOT_AN_ACTIVITY


def for_you(rows: list[dict], past: list[dict], interests: list[str]) -> dict[str, str]:
    """Why each card suits this user, by event id: an interest they picked that is one of its tags,
    or an experience they went to that shares a distinctive word with it. Cards with no real match
    get nothing.

    Worked out here, not by the model: offered their whole history, it linked anything to anything
    (cricket made climbing "a natural next step", 2026-11-04 live eval).
    """
    picked = {i.strip().lower(): i.strip() for i in interests if isinstance(i, str) and i.strip()}
    reasons: dict[str, str] = {}
    for row in rows:
        tags = [t for t in row.get("tags") or [] if isinstance(t, str)]
        parts = []
        if interest := next((picked[t.lower()] for t in tags if t.lower() in picked), None):
            parts.append(f"matches an interest they picked: {interest}")
        words = _activity_words(row.get("title")).union(*(_activity_words(t) for t in tags))
        if went := next((p["title"] for p in past if _activity_words(p.get("title")) & words), None):
            parts.append(f"like {went}, which they went to")
        if parts and row.get("id"):
            reasons[row["id"]] = "; ".join(parts)
    return reasons


def merge_event_lists(cards: list[dict]) -> list[dict]:
    """One round's cards with every `event_list` joined into the first one, rows in call order, each
    event once. The app draws a carousel per card, so two searches the model ran side by side ("picnic"
    and "music", 2026-11-23 dev) showed a lone card on a row of its own above the one with the pick.

    A single list comes back as it was, paging and all. A joined one is no page of any search: page 0,
    no next page, and a title only when every list had the same one.
    """
    lists = [card for card in cards
             if card.get("component") == CardComponent.EVENT_LIST and isinstance(card.get("data"), dict)]
    if len(lists) < 2:
        return cards
    rows: dict[str, dict] = {}
    unkeyed: list[dict] = []
    for card in lists:
        for row in dicts(card["data"].get("events")):
            if row.get("id"):
                rows.setdefault(row["id"], row)
            else:
                unkeyed.append(row)
    events = [*rows.values(), *unkeyed]
    data: dict = {"events": events, "page": 0, "hasNext": False, "totalElements": len(events)}
    titles = {card["data"].get("title") for card in lists}
    if len(titles) == 1 and (title := titles.pop()):
        data = {"title": title, **data}
    joined = ui_event(CardComponent.EVENT_LIST, data)
    first = cards.index(lists[0])
    return [joined if i == first else card for i, card in enumerate(cards) if i == first or card not in lists]


def highlight_event(cards: list[dict], reply: str) -> dict | None:
    """`highlight` ui event for the experience the reply recommends, so the app shows it first.

    The model names its pick in plain words ("Trinket Tray Painting is my pick"); this finds which
    event_list card that is, by the share of the title's distinctive words the reply uses. No match,
    or a tie, means no highlight: a wrong card up front is worse than none. Costs no model round.
    """
    rows = [row for card in cards
            if card.get("component") == CardComponent.EVENT_LIST and isinstance(card.get("data"), dict)
            for row in dicts(card["data"].get("events"))]
    pick = named_event(rows, reply)
    if not pick:
        return None
    return ui_event(CardComponent.HIGHLIGHT, HighlightCard(eventId=pick["id"]).model_dump(mode="json"))


def named_event(rows: list[dict], reply: str) -> dict | None:
    """The one row (with `id` and `title`) the reply names, or None when none or several fit."""
    by_id = {row["id"]: row for row in rows if row.get("id")}
    reply_seq = _WORD_RE.findall((reply or "").lower())
    # A title written out in full is the pick, the longest one when several are (a reply naming
    # "Candle Painting at The Diwali Banger" also contains "Diwali Banger"). Word overlap alone tied
    # "Diwali Banger" with "Diwali party" on "...rooftop party", and nothing moved (2026-11-05).
    spelled: dict[str, int] = {}
    for row in rows:
        title_seq = _WORD_RE.findall(str(row.get("title") or "").lower())
        if row.get("id") and title_seq and _contains_run(reply_seq, title_seq):
            spelled[row["id"]] = max(spelled.get(row["id"], 0), len(title_seq))
    if spelled:
        longest = max(spelled.values())
        winners = [event_id for event_id, size in spelled.items() if size == longest]
        if len(winners) == 1:
            return by_id[winners[0]]

    reply_words = set(reply_seq)
    scores: dict[str, float] = {}
    for row in rows:
        words = _title_words(row.get("title"))
        if not words or not row.get("id"):
            continue
        matched = len(words & reply_words)
        # Every distinctive word, or at least two covering half the title. One shared word
        # ("painting") is not naming a card: two titles can easily share it.
        named = matched == len(words) or (matched >= 2 and matched / len(words) >= 0.5)
        score = matched / len(words) if named else 0.0
        scores[row["id"]] = max(scores.get(row["id"], 0.0), score)
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    if ranked and ranked[0][1] > 0.0 and (len(ranked) == 1 or ranked[1][1] < ranked[0][1]):
        return by_id[ranked[0][0]]

    # A long title the reply shortens: "Indian Photo Festival" names "12th Edition of Indian Photo
    # Festival, India's Longest Running Photography Festival" with 3 of its 8 words, under half, and the
    # pick stayed second (2026-11-23 dev). Title words written in the same order, two of them distinctive
    # at least, still name it; the longest such run wins, and a tie names none.
    runs: dict[str, int] = {}
    for row in rows:
        run = _shared_run(reply_seq, _WORD_RE.findall(str(row.get("title") or "").lower()))
        distinctive = len(_title_words(" ".join(run)))
        if row.get("id") and distinctive >= 2:
            runs[row["id"]] = max(runs.get(row["id"], 0), distinctive)
    ranked_runs = sorted(runs.items(), key=lambda item: item[1], reverse=True)
    if not ranked_runs or (len(ranked_runs) > 1 and ranked_runs[1][1] == ranked_runs[0][1]):
        return None
    return by_id[ranked_runs[0][0]]


def _shared_run(reply_seq: list[str], title_seq: list[str]) -> list[str]:
    """The longest run of words that both sequences have in the same order, side by side."""
    best: list[str] = []
    previous = [0] * (len(title_seq) + 1)
    for word in reply_seq:
        current = [0] * (len(title_seq) + 1)
        for j, title_word in enumerate(title_seq, 1):
            if word == title_word:
                current[j] = previous[j - 1] + 1
                if current[j] > len(best):
                    best = title_seq[j - current[j]:j]
        previous = current
    return best


def spelled_out(rows: list[dict], reply: str) -> list[dict]:
    """Rows (with `slug` and `title`) whose whole title the reply writes out, in the reply's order."""
    reply_seq = _WORD_RE.findall((reply or "").lower())
    found: dict[str, tuple[int, dict]] = {}
    for row in rows:
        title_seq = _WORD_RE.findall(str(row.get("title") or "").lower())
        slug = row.get("slug")
        if not isinstance(slug, str) or not title_seq or slug in found:
            continue
        at = next((i for i in range(len(reply_seq) - len(title_seq) + 1)
                   if reply_seq[i:i + len(title_seq)] == title_seq), None)
        if at is not None:
            found[slug] = (at, row)
    return [row for _, row in sorted(found.values(), key=lambda item: item[0])]


def _contains_run(words: list[str], run: list[str]) -> bool:
    """Whether `run` appears in `words` as consecutive words."""
    size = len(run)
    return any(words[i:i + size] == run for i in range(len(words) - size + 1))


def present_event_detail(body: Any) -> ToolResult:
    event = unwrap(body)
    if not isinstance(event, dict) or not event.get("id"):
        return ToolResult(tool_error(ToolErrorCode.NOT_FOUND, "That experience could not be loaded."))
    facts = {"selected_event": event_flags(event) | {"id": event["id"]}}
    model = model_event_detail(event)
    cards = [ui_event(CardComponent.EVENT_DETAIL, {"event": ui_event_detail(event)})]
    if button := choose_tickets(event):
        model["bookingNote"] = _CHOOSE_TICKETS_NOTE
        cards.append(button)
    return ToolResult(compact_json(model), tuple(cards), facts)


# The app's own screens ask the date, the tier and how many (with a stepper), so the assistant doesn't
# have to: 27 of the 45 replies ending in a question in the 2026-11-07 eval asked one of those (D10).
_CHOOSE_TICKETS = "Choose tickets"
_CHOOSE_TICKETS_NOTE = ("A 'Choose tickets' button is shown: the app's ticket screen asks the date, the tier and "
                        "how many. Don't ask those yourself.")


def _open_slot_ids(event: Mapping) -> list[str]:
    """Slots that can still be booked: upcoming, active, on sale and not sold out."""
    now = _now()
    return [s["id"] for ts in dicts(event.get("timeSlots")) for s in dicts(ts.get("scheduleSlots"))
            if isinstance(s.get("id"), str) and s.get("active") is not False and s.get("salesClosed") is not True
            and s.get("ticketAvailability") != TicketAvailability.SOLD_OUT and not _slot_over(s, now)]


def choose_tickets(event: Mapping) -> dict | None:
    """The button into the app's own booking screens, or None when tickets can't be bought there.

    Contest-only tickets are won, not bought, and an invite-only spot starts with the user's request
    (get_my_rsvp_request), so neither gets one. A single open slot is preselected; with several,
    the app's screen asks which.
    """
    if event.get("contestOnly") or is_invite_only(event):
        return None
    if event.get("ticketAvailability") == TicketAvailability.SOLD_OUT:
        return None
    slots = _open_slot_ids(event)
    if not slots:
        return None
    return action(_CHOOSE_TICKETS, ActionScreen.CHOOSE_TICKETS,
                  {"eventId": event["id"], **({"slotId": slots[0]} if len(slots) == 1 else {})})


# ---- tiers / cart ---------------------------------------------------------------------------

def _model_tiers(tiers: list[dict]) -> list[dict]:
    prices = [t["price"] for t in tiers if is_number(t.get("price"))]
    lowest = min(prices) if len(set(prices)) > 1 else None
    return [project(ModelTier, {
        **t,
        "cheapest": True if lowest is not None and t.get("price") == lowest else None,
    }) for t in tiers]


def present_tiers(body: Any, *, schedule_slot_id: str, event_id: str | None) -> ToolResult:
    tiers = [t for t in dicts(body if isinstance(body, list) else unwrap(body)) if _tier_visible(t)]
    model = {"scheduleSlotId": schedule_slot_id, "tiers": _model_tiers(tiers)}
    facts = {"selected_slot_id": schedule_slot_id, "selected_event_id": event_id}
    if not tiers:
        # A slot always has tiers, so this is nearly always an id the model mistyped.
        model["note"] = "No tiers for this slot id. Copy the id exactly from the experience's slots and try again."
        return ToolResult(compact_json(model), (), facts)
    data = {"eventId": event_id, "scheduleSlotId": schedule_slot_id,
            "tiers": [project(TierCard, t) for t in tiers]}
    cards = [ui_event(CardComponent.TICKET_TIERS, data)]
    # No event flags here: a contest-only event's tiers get the button too, and the backend still
    # refuses its cart (400.156). The model is told those tickets are never bought (booking_note).
    if event_id and any(not t.get("soldOut") and not t.get("salesClosed") for t in tiers):
        # Told only "don't ask how many", the model also stopped building carts when the user HAD said how
        # many ("For me and my wife…" got "tap Choose tickets"), and it ignored a date no slot had: asked
        # for 31 December, it built the cart for 17 November (2026-11-15 eval).
        model["note"] = ("A 'Choose tickets' button for this date is shown. First check this slot is the date and "
                         "time they asked for; if it isn't, say so and give its `when` instead of building a cart. "
                         "If they already said how many, call upsert_cart now (don't ask whether to), then ask "
                         "about checkout. If they didn't, don't ask how many: the button covers it.")
        cards.append(action(_CHOOSE_TICKETS, ActionScreen.CHOOSE_TICKETS,
                            {"eventId": event_id, "slotId": schedule_slot_id}))
    return ToolResult(compact_json(model), tuple(cards), facts)


def format_inr(amount: Any) -> str | None:
    """Backend rupee amount -> the exact string the model may quote: 1109.2 -> "₹1,109.20".

    Indian digit grouping (lakh/crore), paise only when non-zero, matching the app's en-IN format.
    """
    if not is_number(amount):
        return None
    paise = round(amount * 100)
    rupees, rem = divmod(abs(paise), 100)
    digits = str(rupees)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = [head[max(i - 2, 0):i] for i in range(len(head), 0, -2)][::-1]
        digits = ",".join(groups + [tail])
    return f"{'-' if paise < 0 else ''}₹{digits}{f'.{rem:02d}' if rem else ''}"


def present_cart(body: Any, *, with_total: bool = False) -> ToolResult:
    """`with_total` for voice, the only surface with no card to read the money from."""
    cart = unwrap(body)
    if not isinstance(cart, dict) or not cart.get("id"):
        return ToolResult(compact_json({"cart": None, "message": "No cart for this experience yet."}))
    discount = format_inr(cart.get("discountBaseAmount")) if cart.get("discountBaseAmount") else None
    model = project(ModelCart, {**cart, "tickets": cart.get("cartTicketTiers"),
                                "grandTotal": format_inr(cart.get("grandTotalAmount")) if with_total else None,
                                "couponDiscount": discount if with_total else None})
    facts = {"cart": {"id": cart["id"], "eventId": cart.get("eventId"),
                      "eventScheduleSlotId": cart.get("eventScheduleSlotId")}}
    return ToolResult(compact_json(model), (ui_event(CardComponent.CART, {"cart": project(CartCard, cart)}),), facts)


# ---- cities / clubs -------------------------------------------------------------------------

def present_cities(body: Any) -> ToolResult:
    body = unwrap(body)
    rows = dicts(body.get("cities") if isinstance(body, dict) else body)
    cities = [project(ModelCity, c) for c in rows if c.get("active") is not False]
    return ToolResult(compact_json({"cities": cities}))


def ui_club_row(club: Mapping) -> dict:
    return project(ClubCard, club)


_NO_NEXT_EVENT = "none listed"


def model_club(view: type[ModelClub], club: Mapping) -> dict:
    return project(view, {**club, "nextEvent": club_next_event(club)})


def club_next_event(club: Mapping) -> str:
    """A club's next experience and its time, in IST words, as one value; "none listed" without one.

    As two fields (and a raw UTC time) the model moved one club's next event onto its neighbour in
    the list, and read 09:30Z as "Saturday morning" for a 3 PM event (2026-11-05). A club with no
    field at all got a neighbour's event too, so the absence is spelled out.
    """
    title = club.get("nextEventTitle")
    if not isinstance(title, str) or not title.strip():
        return _NO_NEXT_EVENT
    when = format_instant(club.get("nextEventStartsAt"))
    return f"{title.strip()}, {when}" if when else title.strip()


def present_club_page(body: Any, *, note: str | None = None) -> ToolResult:
    body = body if isinstance(body, dict) else {}
    cards = [ui_club_row(c) for c in dicts(body.get("data"))]
    model = {"shownToUser": len(cards), "hasNext": bool(body.get("hasNext")),
             "clubs": [model_club(ModelClub, row) for row in cards], **({"note": note} if note else {})}
    if not cards:
        return ToolResult(compact_json(model))
    return ToolResult(compact_json(model), (ui_event(CardComponent.CLUB_LIST, {"clubs": cards}),))


def present_club(body: Any) -> ToolResult:
    club = unwrap(body)
    if not isinstance(club, dict) or not club.get("id"):
        return ToolResult(tool_error(ToolErrorCode.NOT_FOUND, "That club could not be loaded."))
    row = ui_club_row(club)
    # The card's category names, not the detail DTO's category objects.
    model = model_club(ModelClubDetail, {**club, "categories": row.get("categories")})
    return ToolResult(compact_json(model), (ui_event(CardComponent.CLUB_LIST, {"clubs": [row]}),))


# ---- bookings -------------------------------------------------------------------------------

def _booking_when(booking: Mapping, date: str, time: str, end_date: str, end_time: str,
                  sessions: Any = None) -> str | None:
    """A booking's date: the run of sessions for a course (course_when), the slot's dates otherwise."""
    if is_course(booking):
        return course_when(booking.get(date), booking.get(time), booking.get(end_date), sessions)
    return format_when(booking.get(date), booking.get(time), booking.get(end_date), booking.get(end_time))


def present_booking_page(body: Any) -> ToolResult:
    body = body if isinstance(body, dict) else {}
    rows = dicts(body.get("data"))
    has_next = bool(body.get("hasNext"))
    model = {"shownToUser": len(rows), "hasNext": has_next,
             "bookings": [project(ModelBookingRow, {
                 **b, "when": _booking_when(b, "slotDate", "slotStartTime", "slotEndDate", "slotEndTime",
                                            b.get("courseSessionCount")),
                 "course": booking_course(b),
             }) for b in rows]}
    if not rows:
        return ToolResult(compact_json(model))
    data = {"bookings": [project(BookingRowCard, b) for b in rows], "hasNext": has_next}
    return ToolResult(compact_json(model), (ui_event(CardComponent.BOOKING_LIST, data),))


def model_past_experiences(body: Any) -> list[dict]:
    """Experiences the user went to, newest first: CONFIRMED bookings on events that weren't cancelled.

    /customers/me/events?filter=PAST also lists refunds and cancellations (kept as history) — those
    say nothing about taste, so they're dropped. The card has no check-in flag: "went to" = booked
    and the slot is over, the same signal the backend's RECOMMENDED taste profile uses.
    """
    rows = dicts(body.get("data")) if isinstance(body, dict) else []
    went = [b for b in rows if b.get("status") == BookingStatus.CONFIRMED
            and b.get("eventStatus") != EventStatus.CANCELLED and b.get("eventTitle")]
    went.sort(key=lambda b: str(b.get("slotDate") or ""), reverse=True)
    return [project(ModelPastExperience, {"title": b["eventTitle"], "date": b.get("slotDate")})
            for b in went[:MODEL_PAST_EXPERIENCES_MAX]]


def present_booking(body: Any) -> ToolResult:
    booking = unwrap(body)
    if not isinstance(booking, dict) or not booking.get("bookingId"):
        return ToolResult(tool_error(ToolErrorCode.NOT_FOUND, "That booking could not be loaded."))
    chat = booking.get("chat")
    course = booking_course(booking)
    model = project(ModelBookingDetail, {**booking,
                                         "when": _booking_when(booking, "eventDate", "eventTime", "eventEndDate",
                                                               "eventEndTime", (course or {}).get("sessions")),
                                         "chatJoined": bool(chat.get("joined")) if isinstance(chat, dict) else None,
                                         "course": course})
    return ToolResult(compact_json(model),
                      (ui_event(CardComponent.BOOKING, {"booking": project(BookingDetailCard, booking)}),))


def present_rsvp_request(body: Any, *, event_id: str) -> ToolResult:
    """The caller's own invite-only request for one event. None = they haven't requested (backend 404)."""
    submission = unwrap(body) if body is not None else None
    if not isinstance(submission, dict) or not submission.get("status"):
        return ToolResult(compact_json(project(ModelRsvpRequest, {"eventId": event_id, "requested": False})))
    invited = submission.get("status") == RsvpStatus.INVITED
    model = project(ModelRsvpRequest, {**submission, "requested": True,
                                       "paymentLinkSent": bool(submission.get("paymentLinkUrl")) if invited else None})
    return ToolResult(compact_json(model))


# ---- app hand-off ---------------------------------------------------------------------------

def action(label: str, screen: ActionScreen | str, params: Mapping[str, Any] | None = None) -> dict:
    """`action` ui event — the app maps `screen` to a route; the agent never sends raw paths (§4.3).

    An unlisted screen raises (ActionScreen): the app would have nowhere to go.
    """
    card = ActionCard(label=label, target=ActionTarget(screen=screen, params=dict(params or {})))
    return ui_event(CardComponent.ACTION, card.model_dump(mode="json"))
