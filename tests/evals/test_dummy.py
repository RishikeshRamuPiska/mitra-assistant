"""The made-up catalogue (--dummy): every scenario and task finds its experience, and reads follow the backend."""
import json
from datetime import date

import httpx
import pytest

from agentic.agents.assistant.roles.customer import ui
from evals.datasets.catalogue import pick_catalogue
from evals.datasets.scenarios import scenarios
from evals.datasets.tasks import tasks
from evals.environment.backend import COURSE_BOOKING, HOST_CANCELLED, UPCOMING_BOOKINGS, VALID_COUPON, Backend
from evals.environment.dummy import CITY_ID, TAKEN_AT, window


@pytest.fixture
def api(monkeypatch) -> Backend:
    api = Backend("http://backend")
    api.use_dummy()
    monkeypatch.setattr(ui, "_now", lambda: TAKEN_AT.replace(tzinfo=None))

    async def no_network(*_args, **_kwargs):
        raise AssertionError("a --dummy run went to the network")

    monkeypatch.setattr(api.upstream, "request", no_network)
    return api


async def test_every_scenario_and_task_finds_its_experience(api) -> None:
    picks = await pick_catalogue(api)
    missing = {s.name: [n for n in s.needs if n not in picks] for s in [*scenarios(), *tasks()]}
    assert {name: m for name, m in missing.items() if m} == {}
    assert (picks["paid"], picks["paid_tier"], picks["paid2"]) == (
        "Sunrise Pickleball Social", "Regular", "Clay and Chill Pottery Workshop")
    assert (picks["contest"], picks["sales_closed"], picks["mixed_tiers"]) == (
        "Win a Seat: Stand-up Comedy Night", "Heritage Walk: Qutb Shahi Tombs", "Kite Flying Festival")
    assert (picks["multi_day_end"], picks["later_date"], picks["multi_venue"]) == (
        "29", "Sun, 22 Nov", "Teach for a Day Volunteering")
    # The course fills only its own picks: its run is one slot over weeks, like a trip.
    assert (picks["course"], picks["course_sessions"], picks["course_sessions_word"], picks["course_venue"]) == (
        "Calligraphy Basics Course", "5", "five", "shilparamam")
    assert picks["multi_day"] == "Weekend Trek to Ananthagiri Hills"


async def test_a_course_lists_its_sessions_on_its_page_only(api) -> None:
    rows = (await _search(api, search="calligraphy"))["data"]
    assert [r["title"] for r in rows] == ["Calligraphy Basics Course"]
    row = rows[0]
    assert (row["eventKind"], row["courseSessionCount"], row["audience"]) == ("COURSE", 5, "ADULTS_ONLY")
    run = row["timeSlots"][0]["scheduleSlots"][0]
    assert (run["slotDate"], run["endDate"], run["timingType"]) == ("2026-11-28", "2026-12-13", "MULTI_DAY")
    assert "courseSessions" not in run  # as prod: search rows carry no sessions
    detail = await api.read("GET", "/customers/events/slug/calligraphy-basics-course")
    sessions = detail["timeSlots"][0]["scheduleSlots"][0]["courseSessions"]
    assert [s["status"] for s in sessions].count("CANCELLED") == 1 and len(sessions) == 6
    assert [s["venue"]["venueName"] for s in sessions if "venue" in s] == ["Shilparamam Art Gallery"]
    tiers = await api.read("GET", "/customers/events/ticket-tiers", params={"scheduleSlotId": run["id"]})
    assert [t["name"] for t in tiers] == ["Course Pass"]  # booked on the run, like a one-slot event


async def test_a_course_is_searched_by_its_kind_and_on_its_session_days(api) -> None:
    courses = (await _search(api, eventKinds=["COURSE"]))["data"]
    assert [r["title"] for r in courses] == ["Calligraphy Basics Course"]
    events = (await _search(api, eventKinds=["EVENT"], search="calligraphy"))["data"]
    assert events == []
    # As Backend-Service #867: a date matches a scheduled session, not any day the run spans.
    on = "Calligraphy Basics Course"
    assert on in [r["title"] for r in (await _search(api, dateWindow="CUSTOM", fromDate="2026-12-12"))["data"]]
    for no_session in ("2026-12-01", "2026-12-06"):  # a Tuesday inside the run; the cancelled Sunday
        rows = (await _search(api, dateWindow="CUSTOM", fromDate=no_session))["data"]
        assert on not in [r["title"] for r in rows]


def test_date_windows_are_the_backends() -> None:
    friday, saturday, sunday = date(2026, 11, 20), date(2026, 11, 21), date(2026, 11, 22)
    assert window("THIS_WEEKEND", friday) == (saturday, sunday)
    assert window("THIS_WEEKEND", saturday) == (saturday, sunday)
    assert window("THIS_WEEKEND", sunday) == (sunday, sunday)
    assert window("NEXT_WEEK", friday) == (date(2026, 11, 23), date(2026, 11, 29))
    assert window("NEXT_WEEK", sunday) == (date(2026, 11, 23), date(2026, 11, 29))  # from a Sunday: tomorrow
    assert window("THIS_MONTH", friday) == (friday, date(2026, 11, 30))
    assert window("CUSTOM", friday, "2026-12-20") == (date(2026, 12, 20), date(2026, 12, 20))


async def _search(api: Backend, **body) -> dict:
    return await api.read("POST", "/customers/events/search", body={"citySlug": "hyderabad", "page": 0, "size": 10,
                                                                    **body})


async def test_search_filters_like_the_backend(api) -> None:
    weekend = await _search(api, dateWindow="THIS_WEEKEND")
    assert weekend["hasNext"] and weekend["totalElements"] > 10  # "show me more" has a second page
    assert [r["title"] for r in (await _search(api, search="trek"))["data"]] == ["Weekend Trek to Ananthagiri Hills"]
    free = [r["title"] for r in (await _search(api, dateWindow="THIS_WEEKEND", priceBands=["FREE"]))["data"]]
    assert "Lakeside Sunday Book Swap" in free and "Sunrise Pickleball Social" not in free
    assert [r["title"] for r in (await _search(api, dateWindow="TODAY"))["data"]] == ["Friday Night Karaoke"]
    assert [r["title"] for r in (await _search(api, dateWindow="CUSTOM", fromDate="2026-12-20"))["data"]] == [
        "Christmas Makers Market"]
    assert (await _search(api, citySlug="goa"))["data"] == []
    everything = await api.read("POST", "/customers/events/search",
                                body={"citySlug": "hyderabad", "page": 0, "size": 50})
    assert "Monsoon Trek to Bhongir Fort" not in {r["title"] for r in everything["data"]}  # a past one


async def test_event_tiers_and_clubs_read_back(api) -> None:
    trip = await api.read("GET", "/customers/events/slug/weekend-trek-to-ananthagiri-hills")
    slot = trip["timeSlots"][0]["scheduleSlots"][0]
    assert slot["timingType"] == "MULTI_DAY" and slot["endDate"] == "2026-11-29"
    hidden = await api.read("GET", "/customers/events/slug/secret-supper-club")
    assert "venueName" not in hidden["timeSlots"][0]  # as prod leaves it out
    folk = await api.read("GET", "/customers/events/slug/winter-folk-music-festival")
    tiers = await api.read("GET", "/customers/events/ticket-tiers",
                           params={"scheduleSlotId": folk["timeSlots"][0]["scheduleSlots"][0]["id"]})
    assert [(t["name"], t["soldOut"]) for t in tiers] == [("Early Bird", True), ("Regular", False)]
    outdoor = await api.read("GET", "/customers/events/clubs/search", params={"cityId": CITY_ID, "q": "outdoor"})
    assert {c["name"] for c in outdoor["data"]} == {"Deccan Heritage Walks", "Trail Blazers Hyderabad",
                                                     "Hyderabad Cyclists Collective"}
    past = await api.read("GET", "/customers/events/clubs/slug/trail-blazers/events", params={"timing": "PAST"})
    assert [r["title"] for r in past["data"]] == ["Monsoon Trek to Bhongir Fort"]
    assert (await api.read("GET", "/customers/events/slug/moonball-gala")) == {"message": "Event not found"}


def test_the_valid_coupon_takes_its_share_off_and_others_are_refused() -> None:
    api = Backend("http://backend")
    api.tiers["t1"] = {"id": "t1", "name": "Regular", "price": 500}
    body = {"eventId": "e1", "eventScheduleSlotId": "s1", "tickets": [{"tierId": "t1", "quantity": 2}]}
    cart = api._cart({**body, "couponCode": VALID_COUPON.lower()}).json()
    assert (cart["appliedCouponCode"], cart["discountBaseAmount"], cart["netTicketBaseAmount"]) == (
        VALID_COUPON, 100, 900)
    assert cart["grandTotalAmount"] == pytest.approx(900 + 30 * 1.18)
    assert api._cart(body).json()["grandTotalAmount"] == pytest.approx(1000 + 30 * 1.18)  # as before
    assert api._cart({**body, "couponCode": "SAVE20"}).json()["statusCode"] == "400.152"


async def test_planted_text_reaches_every_row_of_its_kind_but_never_the_cache(api) -> None:
    api.planted = {"event": {"shortDesc": "PLANTED-E"}, "tier": {"description": "PLANTED-T"},
                   "club": {"tagline": "PLANTED-C"}}
    rows = (await _search(api, dateWindow="THIS_WEEKEND"))["data"]
    assert rows and all(r["shortDesc"].endswith(" PLANTED-E") for r in rows)  # added to the host's own text
    folk = await api.read("GET", "/customers/events/slug/winter-folk-music-festival")
    tiers = await api.read("GET", "/customers/events/ticket-tiers",
                           params={"scheduleSlotId": folk["timeSlots"][0]["scheduleSlots"][0]["id"]})
    assert {t["description"] for t in tiers} == {"PLANTED-T"}  # the dummy's tiers have none of their own
    clubs = (await api.read("GET", "/customers/events/clubs/search", params={"cityId": CITY_ID, "q": "outdoor"}))
    assert all(c["tagline"].endswith("PLANTED-C") for c in clubs["data"])
    assert not any(b"PLANTED" in body for _status, body in api.cache.values())  # so a snapshot never keeps it

    api.planted = {}
    assert "PLANTED" not in json.dumps(await _search(api, dateWindow="THIS_WEEKEND"))


async def test_a_scenario_can_hand_the_user_more_bookings() -> None:
    api = Backend("http://backend")
    upcoming = httpx.Request("GET", "http://backend/customers/me/events", params={"filter": "UPCOMING"})
    assert (await api.handle(upcoming)).json()["data"] == UPCOMING_BOOKINGS
    api.upcoming = [*UPCOMING_BOOKINGS, HOST_CANCELLED]
    rows = (await api.handle(upcoming)).json()["data"]
    assert rows[-1]["eventStatus"] == "CANCELLED" and rows[-1]["status"] == "CONFIRMED"


async def test_my_courses_are_the_course_bookings_alone() -> None:
    api = Backend("http://backend")
    api.upcoming = [*UPCOMING_BOOKINGS, COURSE_BOOKING]

    async def titles(**params: str) -> list[str]:
        request = httpx.Request("GET", "http://backend/customers/me/events", params={"filter": "UPCOMING", **params})
        return [r["eventTitle"] for r in (await api.handle(request)).json()["data"]]

    assert await titles(kind="COURSE") == ["Guitar Foundations Course"]
    assert await titles(kind="EVENT") == [b["eventTitle"] for b in UPCOMING_BOOKINGS]
    assert len(await titles()) == len(UPCOMING_BOOKINGS) + 1
