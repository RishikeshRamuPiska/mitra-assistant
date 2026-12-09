"""
A made-up Hyderabad catalogue for evals (`--dummy`), so every scenario and task finds the experience it needs
(contest-only, sales closed, free and paid tiers side by side, a trip over days, ...) whatever prod has live.

A recorded snapshot answers only the requests it saw: a search worded a new way goes to the live backend, which
knows none of these experiences. So this answers every public read in-process instead, in the response shapes
of the 2026-11-20 prod snapshot, and a --dummy run never leaves the machine. User data (cart, bookings, RSVP)
is still made up by evals/environment/backend.py, as for any run.

The search follows the backend's rules where they're plain: date windows as EventDateWindowEnum resolves them
(IST; Saturday–Sunday; next Monday–Sunday; today to the month's end), the text matched as one piece against
title, club and tags, price bands on minimumBasePrice. What isn't plain (RECOMMENDED's scoring, popularity)
is the order of EVENTS below.

Every id is a uuid5 of a name, so a run, its log and a test all see the same ids.
"""
from __future__ import annotations

import calendar
import json
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from evals.environment.clock import IST

# A Friday afternoon, like the 2026-11-20 prod snapshot: "this weekend" is Sat 21 – Sun 22 Nov.
TAKEN_AT = datetime(2026, 11, 20, 16, 47, tzinfo=IST)
CITY = "hyderabad"


def _id(kind: str, name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"communitie-eval-dummy/{kind}/{name}"))


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


@dataclass
class Tier:
    name: str
    price: float
    left: int = 40  # availableTickets: 0 is sold out, -1 an unlimited pool
    max_per_order: int = 10
    sales_closed: bool = False


@dataclass
class Slot:
    start: str  # "2026-11-21 07:00", IST
    end: str
    sales_closed: bool = False


@dataclass
class Session:
    start: str  # "2026-11-28 10:00", IST
    end: str
    cancelled: bool = False
    venue: tuple[str, str] | None = None  # its own venue; None: the course's


@dataclass
class Course:
    """What makes an Event a course (Backend-Service docs/COURSES_FRONTEND.md): its one slot is the run, from
    the first session's start to the last one's end, and the sessions hang off it on the detail only."""
    sessions: tuple[Session, ...]
    instructor: str
    outcomes: tuple[str, ...]
    audience: str = "ALL_AGES"
    skill: str | None = None
    bring: str | None = None


@dataclass
class Club:
    name: str
    tagline: str
    categories: tuple[str, ...]
    members: int
    captain: str


@dataclass
class Event:
    title: str
    club: str  # a CLUBS key
    tags: tuple[str, ...]
    vibe: str
    short: str
    slots: tuple[Slot, ...]
    tiers: tuple[Tier, ...]
    venue: tuple[str, str] | None = ("Courtside Arena", "Gachibowli, Hyderabad, Telangana 500032")  # None: online
    online_slots: tuple[Slot, ...] = ()  # a second, online venue's slots (38 prod events have two venues)
    rsvp: str | None = None  # "open": anyone joins; "invite": the host approves
    contest: bool = False
    hide_location: bool = False
    status: str = "LIVE"  # COMPLETED: a club's past experience, never searched
    course: Course | None = None


CITIES = (("Hyderabad", "Telangana", CITY), ("Vijayawada", "Andhra Pradesh", "vijayawada"),
          ("Vizag", "Andhra Pradesh", "vizag"))
CITY_ID = _id("city", CITY)

CLUBS = {
    "rally-club": Club("Rally Club Hyderabad", "Racket sports for everyone who likes to stay active",
                       ("Sports & Games", "Social & Community"), 412, "Arjun"),
    "clay-studio": Club("Clay Studio Collective", "Slow afternoons at the wheel", ("Arts & Creativity",), 238, "Meera"),
    "lakeside-readers": Club("Lakeside Readers", "Books, chai and good company by the lake", ("Learning",), 175,
                             "Farah"),
    "open-mic-hyd": Club("Open Mic Hyderabad", "A stage for poets, singers and storytellers",
                         ("Music & Performance",), 520, "Kiran"),
    "founders-circle": Club("Hyderabad Founders Circle", "Small dinners for people building things",
                            ("Social & Community",), 96, "Rohit"),
    "punchline": Club("Punchline Collective", "Stand-up comedy nights and open mics", ("Film & Entertainment",), 640,
                      "Sameer"),
    "jazz-collective": Club("Jazz Collective Hyderabad", "Live jazz on rooftops and in small rooms",
                            ("Music & Performance",), 310, "Leon"),
    "heritage-walks": Club("Deccan Heritage Walks", "Outdoor walks through the old city's stories",
                           ("Learning", "Social & Community"), 455, "Zoya"),
    "trail-blazers": Club("Trail Blazers Hyderabad", "Treks and outdoor adventures around the Deccan",
                          ("Fitness & Movement",), 880, "Vikram"),
    "supper-club": Club("Supper Club Society", "Secret dinners with strangers", ("Food & Beverage",), 150, "Anaya"),
    "mindful-pages": Club("Mindful Pages", "Journaling circles for a calmer week", ("Wellness",), 205, "Divya"),
    "folk-roots": Club("Folk Roots Collective", "Folk music from every corner of India", ("Music & Performance",),
                       390, "Bhavani"),
    "animation-guild": Club("Animation Guild Hyderabad", "Animators, studios and the people who hire them",
                            ("Learning",), 260, "Nikhil"),
    "sky-kites": Club("Sky Kites Club", "Kite flying for families and the young at heart", ("Social & Community",),
                      330, "Imran"),
    "board-game-guild": Club("Board Game Guild", "Strategy, party games and new friends", ("Sports & Games",), 470,
                             "Pooja"),
    "groove-studio": Club("Groove Dance Studio", "Bollywood and hip-hop for beginners", ("Fitness & Movement",), 365,
                          "Tanvi"),
    "cyclists": Club("Hyderabad Cyclists Collective", "Group rides for active people, outdoors every weekend",
                     ("Fitness & Movement",), 720, "Harsha"),
    "weekend-runners": Club("Weekend Runners Hyderabad", "Runners who meet every Saturday and Sunday morning",
                            ("Fitness & Movement",), 610, "Sneha"),
    "cinephiles": Club("Cinephiles Hyderabad", "Indie films and the conversations after", ("Film & Entertainment",),
                       290, "Aditya"),
    "brush-sip": Club("Brush & Sip Studio", "Painting evenings for people who can't paint", ("Arts & Creativity",),
                      220, "Ritika"),
    "makers-market": Club("Deccan Makers Market", "Pop-up markets for local makers", ("Food & Beverage",), 540,
                          "Sana"),
}


def _one(start: str, end: str, **kw: object) -> tuple[Slot, ...]:
    return (Slot(start, end, **kw),)


# Weekend mornings, one session cancelled and one at another venue, like prod's courses (2026-12-01: one of
# 8 live courses holds 7 of its 8 sessions away from its own venue).
_CALLIGRAPHY = (Session("2026-11-28 10:00", "2026-11-28 12:00"), Session("2026-11-29 10:00", "2026-11-29 12:00"),
                Session("2026-12-05 10:00", "2026-12-05 12:00"),
                Session("2026-12-06 10:00", "2026-12-06 12:00", cancelled=True),
                Session("2026-12-12 10:00", "2026-12-12 12:00",
                        venue=("Shilparamam Art Gallery", "Madhapur, Hyderabad")),
                Session("2026-12-13 10:00", "2026-12-13 12:00"))


# The order is the search's RECOMMENDED order, and so what evals/datasets/catalogue.py picks: the first plain
# paid one is {paid}, the next {paid2}; the first multi-day, multi-date, hidden, online, part-sold-out, capped
# and free-and-paid ones fill those picks. Keep the kinds where they are when adding more.
EVENTS = (
    Event("Sunrise Pickleball Social", "rally-club", ("Sports", "Social Mixer", "Beginner Friendly"), "MEET_NEW_PEOPLE",
          "Easy-going doubles games for all levels, paddles provided.", _one("2026-11-21 07:00", "2026-11-21 09:00"),
          (Tier("Regular", 499, left=30), Tier("Pair Pass", 899, left=12, max_per_order=5))),
    Event("Clay and Chill Pottery Workshop", "clay-studio", ("Creative Workshops", "Crafts", "Indoor"), "UNWIND",
          "Learn to centre clay on the wheel and take home two pieces.", _one("2026-11-22 11:00", "2026-11-22 13:30"),
          (Tier("Workshop Seat", 1200, left=8),), venue=("Clay Studio", "Road No. 36, Jubilee Hills, Hyderabad")),
    Event("Saturday Shuttle Badminton Meetup", "rally-club", ("Sports", "Fitness", "Social Mixer"), "BREAK_A_SWEAT",
          "Rotating doubles on four courts, shuttles included.", _one("2026-11-21 18:00", "2026-11-21 20:00"),
          (Tier("Court Pass", 350),)),
    Event("Lakeside Sunday Book Swap", "lakeside-readers", ("Books", "Community Meetup", "Free"), "MEET_NEW_PEOPLE",
          "Bring a book, take a book, stay for chai.", _one("2026-11-22 16:00", "2026-11-22 18:00"),
          (Tier("Free Entry", 0, left=-1),), venue=("Durgam Cheruvu Lakefront", "Madhapur, Hyderabad")),
    Event("Open Mic Poetry Night", "open-mic-hyd", ("Open Mic", "Live Performances", "Writing"), "TRY_SOMETHING_NEW",
          "Read a poem or just listen; sign-ups at the door.", _one("2026-11-21 19:00", "2026-11-21 21:30"),
          (Tier("RSVP", 0, left=60),), venue=("Lamakaan", "Road No. 1, Banjara Hills, Hyderabad"), rsvp="open"),
    Event("Founders Dinner Circle", "founders-circle", ("Networking", "Food", "Limited Seats"), "MEET_NEW_PEOPLE",
          "Twelve founders, one long table, no pitching.", _one("2026-11-28 19:30", "2026-11-28 22:00"),
          (Tier("Seat at the Table", 2499, left=12, max_per_order=1),),
          venue=("The Table", "Road No. 45, Jubilee Hills, Hyderabad"), rsvp="invite"),
    Event("Win a Seat: Stand-up Comedy Night", "punchline", ("Comedy", "Live Performances"), "UNWIND",
          "Five comics, one night. Seats go to the winners of the club's quiz.",
          _one("2026-11-27 20:00", "2026-11-27 22:00"), (Tier("Contest Winner Pass", 599, left=20),),
          venue=("The Moonshine Project", "Jubilee Hills, Hyderabad"), contest=True),
    Event("Rooftop Jazz Evening", "jazz-collective", ("Music", "Live Performances"), "UNWIND",
          "A quartet under the stars, with small plates.", _one("2026-11-21 19:00", "2026-11-21 22:00"),
          (Tier("Standing", 999, left=0), Tier("Table for Two", 2400, left=0)),
          venue=("Skyline Terrace", "Hitech City, Hyderabad")),
    Event("Heritage Walk: Qutb Shahi Tombs", "heritage-walks", ("Heritage Visit", "Outdoor", "Learning"),
          "TRY_SOMETHING_NEW", "Two hours among the tombs with a historian.",
          _one("2026-11-22 06:30", "2026-11-22 09:00", sales_closed=True),
          (Tier("Walker", 400, sales_closed=True),), venue=("Qutb Shahi Tombs", "Ibrahim Bagh, Hyderabad")),
    Event("Weekend Trek to Ananthagiri Hills", "trail-blazers", ("Trekking", "Travel", "Outdoor", "Adventure"),
          "BREAK_A_SWEAT", "Two days of forest trails, a campfire night and a sunrise climb.",
          _one("2026-11-28 05:00", "2026-11-29 18:00"), (Tier("Trekker", 3499, left=18),),
          venue=("Ananthagiri Hills", "Vikarabad, Telangana")),
    Event("Weekend Tennis Clinic", "rally-club", ("Sports", "Fitness", "Beginner Friendly"), "BREAK_A_SWEAT",
          "An hour of drills with a coach, rackets available.",
          (Slot("2026-11-21 18:00", "2026-11-21 19:00"), Slot("2026-11-22 18:00", "2026-11-22 19:00"),
           Slot("2026-11-28 18:00", "2026-11-28 19:00")), (Tier("Clinic Pass", 299, left=10),),
          venue=("CrossCourt Sports Club", "Kokapet, Hyderabad")),
    Event("Secret Supper Club", "supper-club", ("Food", "Social Mixer", "Limited Seats"), "MEET_NEW_PEOPLE",
          "Seven courses with strangers; the address arrives once you book.",
          _one("2026-11-28 20:00", "2026-11-28 23:00"), (Tier("Supper Seat", 1800, left=14),),
          venue=("Supper Club House", "Somewhere in Banjara Hills"), hide_location=True),
    Event("Online Journaling Circle", "mindful-pages", ("Mental Wellness", "Writing", "Self Growth"), "UNWIND",
          "Guided prompts and quiet writing together on a video call.",
          _one("2026-11-25 19:00", "2026-11-25 20:30"), (Tier("Circle Pass", 199, left=-1),), venue=None),
    Event("Winter Folk Music Festival", "folk-roots", ("Music", "Festivals", "Cultural Events"), "TRY_SOMETHING_NEW",
          "Five folk acts from across India on one open-air stage.", _one("2026-12-05 17:00", "2026-12-05 22:00"),
          (Tier("Early Bird", 349, left=0), Tier("Regular", 499, left=200)),
          venue=("Shilparamam Amphitheatre", "Madhapur, Hyderabad")),
    Event("Animation Industry Pitch Day", "animation-guild", ("Learning", "Networking"), "TRY_SOMETHING_NEW",
          "Pitch your short to studios, or come to watch and meet them.", _one("2026-12-12 10:00", "2026-12-12 18:00"),
          (Tier("Delegate Pass", 1500, left=-1, max_per_order=1), Tier("Visitor Pass", 500, left=100)),
          venue=("T-Hub", "Raidurgam, Hyderabad")),
    Event("Kite Flying Festival", "sky-kites", ("Festivals", "Family Friendly", "Outdoor"), "TRY_SOMETHING_NEW",
          "Kites, music and food stalls on the lakefront.", _one("2026-12-06 08:00", "2026-12-06 12:00"),
          (Tier("Kids Entry", 0, left=-1), Tier("Adult Entry", 299, left=300)),
          venue=("Tank Bund Lawns", "Lower Tank Bund, Hyderabad")),
    Event("Teach for a Day Volunteering", "lakeside-readers", ("Community Meetup", "Learning", "Free"),
          "MEET_NEW_PEOPLE", "Read with children at a government school, or run a story hour for them online.",
          _one("2026-11-28 09:00", "2026-11-28 13:00"), (Tier("Volunteer", 0, left=-1),),
          venue=("ZPHS Gachibowli", "Gachibowli Village, Hyderabad"),
          online_slots=_one("2026-11-29 10:00", "2026-11-29 11:30")),
    # Filler for a weekend of more than one page (search size 10), each a single date with ordinary tiers.
    Event("Board Game Cafe Night", "board-game-guild", ("Board Games", "Social Mixer", "Indoor"), "MEET_NEW_PEOPLE",
          "A library of 200 games and hosts who teach them.", _one("2026-11-21 18:30", "2026-11-21 22:00"),
          (Tier("Game Night Entry", 299),), venue=("Dice Den Cafe", "Kondapur, Hyderabad")),
    Event("Street Photography Walk: Old City", "heritage-walks", ("Learning", "Heritage Visit", "Outdoor"),
          "TRY_SOMETHING_NEW", "Charminar lanes at dawn with a photographer.",
          _one("2026-11-22 06:30", "2026-11-22 09:00"),
          (Tier("Walker", 450),), venue=("Charminar", "Old City, Hyderabad")),
    Event("Bollywood Dance Workshop", "groove-studio", ("Dance", "Beginner Friendly", "Fitness"), "BREAK_A_SWEAT",
          "Learn one full routine in ninety minutes.", _one("2026-11-21 17:00", "2026-11-21 18:30"),
          (Tier("Dancer", 600),), venue=("Groove Studio", "Kavuri Hills, Hyderabad")),
    Event("Sunset Cycling Ride", "cyclists", ("Biking", "Fitness", "Outdoor"), "BREAK_A_SWEAT",
          "A 20 km loop around Gandipet at an easy pace.", _one("2026-11-21 16:30", "2026-11-21 18:30"),
          (Tier("Rider", 250),), venue=("Gandipet Gate", "Gandipet, Hyderabad")),
    Event("Indie Film Screening and Chat", "cinephiles", ("Movies", "Community Meetup"), "UNWIND",
          "A Telugu indie feature, then a talk with its director.", _one("2026-11-22 18:00", "2026-11-22 21:00"),
          (Tier("Screening Pass", 200),), venue=("Prasads Preview Theatre", "Khairatabad, Hyderabad")),
    Event("Stand-up Comedy Open Mic", "punchline", ("Comedy", "Open Mic"), "UNWIND",
          "New comics trying new jokes, ten minutes each.", _one("2026-11-22 20:00", "2026-11-22 22:00"),
          (Tier("Audience", 349),), venue=("Heart Cup Coffee", "Kondapur, Hyderabad")),
    Event("Painting and Sip Evening", "brush-sip", ("Painting", "Creative Workshops"), "UNWIND",
          "Paint a sunset canvas step by step, drinks on the house.", _one("2026-11-21 18:00", "2026-11-21 20:30"),
          (Tier("Easel", 1100),), venue=("Brush & Sip Studio", "Banjara Hills, Hyderabad")),
    Event("Christmas Makers Market", "makers-market", ("Festivals", "Food", "Shopping"), "TRY_SOMETHING_NEW",
          "Sixty local makers, carols and plum cake.", _one("2026-12-20 12:00", "2026-12-20 20:00"),
          (Tier("Entry", 100, left=-1),), venue=("Sanjeevaiah Park", "Necklace Road, Hyderabad")),
    # A course: one registration for five sessions, booked on its run. Its own tags, so no "similar" list or
    # other pick changes; catalogue.py keeps courses out of the event pools.
    Event("Calligraphy Basics Course", "brush-sip", ("Courses", "Calligraphy"), "TRY_SOMETHING_NEW",
          "Weekend mornings from your first stroke to a piece worth framing.",
          _one(_CALLIGRAPHY[0].start, _CALLIGRAPHY[-1].end), (Tier("Course Pass", 2400, left=15, max_per_order=2),),
          venue=("Brush & Sip Studio", "Banjara Hills, Hyderabad"),
          course=Course(_CALLIGRAPHY, "Farhan Ali", ("Hold the pen at the right angle",
                                                     "Write the full alphabet in two hands",
                                                     "Finish one framed quote"),
                        audience="ADULTS_ONLY", skill="BEGINNER_FRIENDLY",
                        bring="A notebook; pens and ink are provided.")),
    # On today only: listed like the backend lists it, never a pick (catalogue.py wants a date still ahead).
    Event("Friday Night Karaoke", "open-mic-hyd", ("Music", "Social Mixer"), "MEET_NEW_PEOPLE",
          "Sing badly with friends you haven't met yet.", _one("2026-11-20 20:00", "2026-11-20 23:00"),
          (Tier("Singer", 300),), venue=("Hard Rock Cafe", "Banjara Hills, Hyderabad")),
    # Clubs' past experiences: only on a club's PAST list.
    Event("Monsoon Trek to Bhongir Fort", "trail-blazers", ("Trekking", "Outdoor"), "BREAK_A_SWEAT",
          "A morning climb up the fort's rock.", _one("2026-10-11 05:30", "2026-10-11 11:00"), (Tier("Trekker", 799),),
          venue=("Bhongir Fort", "Bhuvanagiri, Telangana"), status="COMPLETED"),
    Event("Pickleball Mixer: October Edition", "rally-club", ("Sports", "Social Mixer"), "MEET_NEW_PEOPLE",
          "Doubles with a new partner every game.", _one("2026-10-25 07:00", "2026-10-25 09:00"),
          (Tier("Regular", 449),), status="COMPLETED"),
)


def _when(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


def _tier_rows(event: Event, slot: Slot) -> list[dict]:
    return [{"id": _id("tier", f"{event.title}/{t.name}"), "name": t.name, "price": float(t.price),
             "isFree": t.price == 0, "totalTickets": t.left if t.left < 0 else max(t.left, 10) + 10,
             "availableTickets": t.left, "soldOut": t.left == 0, "salesClosed": t.sales_closed or slot.sales_closed,
             "isVisible": True, "status": "ACTIVE", "minPerOrder": 1, "maxPerOrder": t.max_per_order}
            for t in event.tiers]


def _slot_row(event: Event, slot: Slot) -> dict:
    start, end = _when(slot.start), _when(slot.end)
    days = (end.date() - start.date()).days
    tiers = _tier_rows(event, slot)
    sold_out = all(t["soldOut"] for t in tiers)
    return {"id": _id("slot", f"{event.title}/{slot.start}"), "slotDate": f"{start:%Y-%m-%d}",
            "startTime": f"{start:%H:%M:00}", "endDate": f"{end:%Y-%m-%d}", "endTime": f"{end:%H:%M:00}",
            "durationMinutes": int((end - start).total_seconds() // 60),
            "timingType": "SAME_DAY" if days == 0 else "NEXT_DAY" if days == 1 and end - start < timedelta(days=1)
            else "MULTI_DAY", "active": event.status == "LIVE",
            "salesClosed": all(t["salesClosed"] for t in tiers),
            "ticketAvailability": "SOLD_OUT" if sold_out else "AVAILABLE"}


def _event_row(event: Event) -> dict:
    venue: dict = {"id": _id("venue", event.title), "venueMode": "PHYSICAL" if event.venue else "ONLINE",
                   "latitude": 17.4065, "longitude": 78.4772,
                   "scheduleSlots": [_slot_row(event, s) for s in event.slots]}
    if event.venue is None:
        venue["venueName"] = "Online"
    elif not event.hide_location:  # as prod: a hidden location leaves out the name and address
        venue |= {"venueName": event.venue[0], "address": event.venue[1],
                  "locationLink": f"https://www.google.com/maps/search/?api=1&query={_slug(event.venue[0])}"}
    venues = [venue]
    if event.online_slots:
        venues.append({"id": _id("venue", f"{event.title}/online"), "venueMode": "ONLINE", "venueName": "Online",
                       "scheduleSlots": [_slot_row(event, s) for s in event.online_slots]})
    slots = [s for v in venues for s in v["scheduleSlots"]]
    if all(s["ticketAvailability"] == "SOLD_OUT" for s in slots):
        availability = "SOLD_OUT"
    elif all(s["salesClosed"] for s in slots):
        availability = "SALES_CLOSED"
    else:
        availability = "AVAILABLE"
    club = CLUBS[event.club]
    row = {
        "id": _id("event", event.title), "title": event.title, "slug": _slug(event.title), "shortDesc": event.short,
        "longDesc": f"<p>{event.short}</p><p>Hosted by {club.name}. {club.tagline}.</p>",
        "termsAndConditions": "• If the event is cancelled from our end, the full amount is refunded.",
        "note": "Respect the Space & People\nTreat the venue, hosts and fellow participants with respect.",
        "communitieOriginal": False, "featured": False, "unlisted": False, "hideLocation": event.hide_location,
        # As prod: rsvpInviteOnly is true on ordinary events too; it only means something with rsvpEnabled.
        "rsvpEnabled": event.rsvp is not None, "rsvpInviteOnly": event.rsvp != "open", "contestOnly": event.contest,
        "appOnlyRegistration": False, "eventKind": "COURSE" if event.course else "EVENT", "gst": 0,
        "minimumBasePrice": float(min(t.price for t in event.tiers)), "status": event.status,
        "approvalStatus": "APPROVED", "ticketAvailability": availability, "clubId": _id("club", event.club),
        "clubName": club.name, "ownerType": "CLUB", "cityId": CITY_ID, "tags": list(event.tags), "vibe": event.vibe,
        "timeSlots": venues,
    }
    if event.course:  # on search rows and the detail alike; only the detail lists the sessions (_detail_row)
        course = event.course
        row |= {"courseSessionCount": sum(not s.cancelled for s in course.sessions),
                "instructorName": course.instructor, "learningOutcomes": list(course.outcomes),
                "audience": course.audience, "skillLevel": course.skill, "whatToBring": course.bring}
    return row


def _session_rows(event: Event, course: Course) -> list[dict]:
    """CourseSessionResponseDTO rows: cancelled ones included, and `venue` only on one held elsewhere."""
    rows = []
    for s in course.sessions:
        start, end = _when(s.start), _when(s.end)
        row = {"id": _id("session", f"{event.title}/{s.start}"), "sessionDate": f"{start:%Y-%m-%d}",
               "startTime": f"{start:%H:%M:00}", "endTime": f"{end:%H:%M:00}",
               "status": "CANCELLED" if s.cancelled else "SCHEDULED"}
        if s.venue:
            venue_id = _id("session-venue", f"{event.title}/{s.venue[0]}")
            row |= {"courseSessionVenueId": venue_id,
                    "venue": {"id": venue_id, "venueName": s.venue[0], "address": s.venue[1]}}
        rows.append(row)
    return rows


def _detail_row(event: Event) -> dict:
    """GET /customers/events/slug/{slug}: the search row, plus a course's sessions on its run."""
    row = _event_row(event)
    if event.course:
        row["timeSlots"][0]["scheduleSlots"][0]["courseSessions"] = _session_rows(event, event.course)
    return row


def _page(rows: list, page: int, size: int) -> dict:
    total = len(rows)
    pages = (total + size - 1) // size if size else 0
    return {"data": rows[page * size:(page + 1) * size], "page": page, "size": size, "totalElements": total,
            "totalPages": pages, "hasNext": page + 1 < pages, "hasPrevious": page > 0}


def window(name: str | None, today: date, from_date: str | None = None,
           to_date: str | None = None) -> tuple[date, date]:
    """EventDateWindowEnum.resolve, inclusive; no window is every date from today."""
    if name == "TODAY":
        return today, today
    if name == "TOMORROW":
        return today + timedelta(days=1), today + timedelta(days=1)
    if name == "THIS_WEEKEND":
        weekday = today.weekday()  # Monday 0 ... Sunday 6
        if weekday == 5:
            return today, today + timedelta(days=1)
        if weekday == 6:
            return today, today
        saturday = today + timedelta(days=5 - weekday)
        return saturday, saturday + timedelta(days=1)
    if name == "NEXT_WEEK":
        monday = today + timedelta(days=7 - today.weekday())
        return monday, monday + timedelta(days=6)
    if name == "THIS_MONTH":
        return today, today.replace(day=calendar.monthrange(today.year, today.month)[1])
    if name == "CUSTOM" and from_date:
        start = date.fromisoformat(from_date)
        return start, date.fromisoformat(to_date) if to_date else start
    return today, date.max


_PRICE_BANDS = {"FREE": lambda p: p == 0, "UNDER_500": lambda p: 0 < p < 500,
                "FROM_500_TO_1000": lambda p: 500 <= p <= 1000, "ABOVE_1000": lambda p: p > 1000}


class Dummy:
    """Answers the public reads the eval Backend forwards: (status, JSON bytes), never over the network."""

    def __init__(self) -> None:
        self.taken_at = TAKEN_AT
        self.today = TAKEN_AT.date()
        self.rows = [_event_row(e) for e in EVENTS]
        self.by_slug = {_slug(e.title): _detail_row(e) for e in EVENTS}
        self.tiers = {_id("slot", f"{e.title}/{s.start}"): _tier_rows(e, s)
                      for e in EVENTS for s in (*e.slots, *e.online_slots)}
        # A course's date chips match its scheduled session days, not its run (Backend-Service #867).
        self.session_dates = {_id("event", e.title): sorted(s.start[:10] for s in e.course.sessions if not s.cancelled)
                              for e in EVENTS if e.course}

    def answer(self, method: str, path: str, params: dict, body: dict | None) -> tuple[int, bytes]:
        status, out = self._route(method, path, params, body or {})
        return status, json.dumps(out, ensure_ascii=False).encode("utf-8")

    def _route(self, method: str, path: str, params: dict, body: dict) -> tuple[int, object]:
        page, size = int(params.get("page", 0)), int(params.get("size", 10))
        if path == "/customers/events/cities":
            return 200, {"cities": [{"id": _id("city", slug), "name": name, "state": state, "slug": slug,
                                     "active": True} for name, state, slug in CITIES]}
        if path == "/customers/events/search" and method == "POST":
            return 200, self._search(body)
        if path == "/customers/mobile/home":
            return 200, self._home(params.get("citySlug"))
        if path.startswith("/customers/events/slug/"):
            row = self.by_slug.get(path.rsplit("/", 1)[1])
            return (200, row) if row else (404, {"message": "Event not found"})
        if path == "/customers/events/ticket-tiers":
            tiers = self.tiers.get(params.get("scheduleSlotId", ""))
            return (200, tiers) if tiers is not None else (404, {"message": "Schedule slot not found"})
        if path == "/customers/events/suggested-events":
            return 200, {"events": self._similar(params.get("eventId", ""))}
        if path == "/customers/events/clubs/search":
            return 200, _page(self._clubs(params.get("cityId"), params.get("q")), page, size)
        match = re.match(r"^/customers/events/clubs/slug/([^/]+)(/events)?$", path)
        if match and match[1] in CLUBS:
            if match[2]:
                timing = params.get("timing", "UPCOMING")
                rows = [r for r in self.rows if r["clubId"] == _id("club", match[1])
                        and (r["status"] == "LIVE" and self._dates(r) if timing == "UPCOMING"
                             else r["status"] == "COMPLETED")]
                return 200, _page(rows, page, size)
            return 200, self._club_detail(match[1])
        return 404, {"message": "not found"}

    def _dates(self, row: dict, lo: date | None = None, hi: date = date.max) -> list[str]:
        """The row's active slot dates in [lo, hi] (from today by default)."""
        lo = lo or self.today
        return sorted(s["slotDate"] for ts in row["timeSlots"] for s in ts["scheduleSlots"]
                      if s["active"] and lo <= date.fromisoformat(s["slotDate"]) <= hi)

    def _live(self) -> list[dict]:
        return [r for r in self.rows if r["status"] == "LIVE" and self._dates(r)]

    def _search(self, body: dict) -> dict:
        page, size = int(body.get("page", 0)), int(body.get("size", 10))
        if body.get("citySlug") != CITY:
            return _page([], page, size)
        lo, hi = window(body.get("dateWindow"), self.today, body.get("fromDate"), body.get("toDate"))
        text = (body.get("search") or "").strip().lower()
        tag_slugs = set(body.get("tagSlugs") or []) | set(body.get("categorySlugs") or [])
        kinds = set(body.get("eventKinds") or [])  # EVENT / COURSE; none or both = both
        hits = []
        for row in self._live():
            if row["id"] in self.session_dates:
                dates = [d for d in self.session_dates[row["id"]] if max(lo, self.today) <= date.fromisoformat(d) <= hi]
            else:
                dates = self._dates(row, max(lo, self.today), hi)
            if not dates:
                continue
            if kinds and row["eventKind"] not in kinds:
                continue
            if text and text not in " | ".join([row["title"], row["clubName"], *row["tags"]]).lower():
                continue
            if tag_slugs and not tag_slugs & {_slug(t) for t in row["tags"]}:
                continue
            if body.get("clubSlug") and row["clubId"] != _id("club", body["clubSlug"]):
                continue
            if body.get("vibes") and row["vibe"] not in body["vibes"]:
                continue
            if body.get("communitieOriginal") and not row["communitieOriginal"]:
                continue
            bands = [_PRICE_BANDS[b] for b in body.get("priceBands") or [] if b in _PRICE_BANDS]
            if bands and not any(band(row["minimumBasePrice"]) for band in bands):
                continue
            hits.append((dates[0], row))
        sort = body.get("sort")
        if sort == "DATE_SOONEST":
            hits.sort(key=lambda h: h[0])
        elif sort in ("PRICE_LOW_TO_HIGH", "PRICE_HIGH_TO_LOW"):
            hits.sort(key=lambda h: h[1]["minimumBasePrice"], reverse=sort == "PRICE_HIGH_TO_LOW")
        return _page([row for _, row in hits], page, size)

    def _home(self, city: str | None) -> dict:
        if city != CITY:
            return {"sections": [], "resolvedCitySlug": city}
        picked = [r for r in self._live() if r["ticketAvailability"] == "AVAILABLE"
                  and self._dates(r, self.today + timedelta(days=1))][:10]
        return {"sections": [{"section": "RECOMMENDED", "events": picked},
                             {"section": "FIND_YOUR_PEOPLE", "clubs": self._clubs(CITY_ID, None)[:5]}],
                "resolvedCitySlug": city}

    def _similar(self, event_id: str) -> list[dict]:
        event = next((r for r in self.rows if r["id"] == event_id), None)
        if event is None:
            return []
        return [r for r in self._live() if r["id"] != event_id and set(r["tags"]) & set(event["tags"])][:10]

    def _next_event(self, slug: str) -> dict:
        upcoming = sorted(((self._dates(r)[0], r) for r in self._live() if r["clubId"] == _id("club", slug)),
                          key=lambda h: h[0])
        if not upcoming:
            return {"nextEventId": None, "nextEventTitle": None, "nextEventStartsAt": None}
        row = upcoming[0][1]
        slot = min((s for ts in row["timeSlots"] for s in ts["scheduleSlots"] if s["slotDate"] == upcoming[0][0]),
                   key=lambda s: s["startTime"])
        starts = datetime.fromisoformat(f"{slot['slotDate']}T{slot['startTime']}").replace(tzinfo=IST)
        return {"nextEventId": row["id"], "nextEventTitle": row["title"],
                "nextEventStartsAt": starts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}

    def _club_row(self, slug: str) -> dict:
        club = CLUBS[slug]
        return {"id": _id("club", slug), "name": club.name, "slug": slug, "tagline": club.tagline,
                "memberCount": club.members, "joined": False, "communitieOriginal": False,
                **self._next_event(slug), "categories": list(club.categories)}

    def _clubs(self, city_id: str | None, q: str | None) -> list[dict]:
        if city_id != CITY_ID:
            return []
        text = (q or "").strip().lower()
        return [self._club_row(slug) for slug, c in CLUBS.items()
                if not text or text in " | ".join([c.name, c.tagline, *c.categories]).lower()]

    def _club_detail(self, slug: str) -> dict:
        club = CLUBS[slug]
        return {**self._club_row(slug), "active": True, "captainName": club.captain,
                "description": f"{club.tagline}. Started in Hyderabad, open to everyone.",
                "categories": [{"id": _id("category", c), "name": c, "slug": _slug(c), "active": True}
                               for c in club.categories],
                "cities": [{"id": CITY_ID, "name": "Hyderabad", "slug": CITY}]}
