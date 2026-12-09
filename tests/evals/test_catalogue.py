"""Catalogue picks for the 2026-11-20 shapes: each pool takes only an experience that means one thing."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from agentic.agents.assistant.roles.customer import ui
from evals.datasets import catalogue


@pytest.fixture(autouse=True)
def _today(monkeypatch) -> None:
    monkeypatch.setattr(ui, "_now", lambda: datetime(2026, 11, 20, 16, 47))


def _slot(sid: str, date: str, *, end: str | None = None, timing: str = "SAME_DAY", avail: str = "AVAILABLE") -> dict:
    return {"id": sid, "slotDate": date, "startTime": "18:00:00", "endDate": end or date, "endTime": "21:00:00",
            "timingType": timing, "ticketAvailability": avail, "active": True}


def _row(title: str, *slots: dict, mode: str = "PHYSICAL", price: float = 500, **flags: object) -> dict:
    return {"title": title, "minimumBasePrice": price, "timeSlots": [{"venueMode": mode, "scheduleSlots": list(slots)}],
            **flags}


def test_date_and_venue_shapes() -> None:
    trip_today = _row("Hampi", _slot("h1", "2026-11-20", end="2026-11-23", timing="MULTI_DAY"))
    trip = _row("Goa retreat", _slot("g1", "2026-12-10", end="2026-12-14", timing="MULTI_DAY"))
    two_today = _row("Pottery", _slot("p1", "2026-11-20"), _slot("p2", "2026-11-22"))
    tennis = _row("Weekend Tennis", _slot("t1", "2026-11-21"), _slot("t2", "2026-11-22"))
    hidden_rsvp = _row("Afternoon Table", _slot("a1", "2026-11-21"), hideLocation=True, rsvpEnabled=True)
    hidden = _row("Rap Battle", _slot("r1", "2026-11-23"), hideLocation=True)
    online = _row("Volunteering", _slot("v1", "2026-11-21"), mode="ONLINE", hideLocation=True)
    open_now = [trip_today, trip, two_today, tennis, hidden_rsvp, hidden, online]
    plain = [r for r in open_now if not r.get("rsvpEnabled")]
    picks = catalogue._shapes(open_now, plain, "2026-11-21")
    # A trip starting today, or dates that include today, would make "the earliest" mean two things.
    assert picks["multi_day"] == "Goa retreat" and picks["multi_day_end"] == "14"
    assert (picks["multi_date"], picks["later_date"], picks["later_day"], picks["later_slot"]) == (
        "Weekend Tennis", "Sun, 22 Nov", "22", "t2")
    assert picks["hidden_location"] == "Rap Battle"  # ticketed first; an online venue has nothing to hide
    assert picks["online"] == "Volunteering"


async def test_tier_shapes_read_the_earliest_slots_tiers() -> None:
    tiers = {
        "s1": [{"name": "Regular", "price": 300, "soldOut": False}],
        "s2": [{"name": "Early Bird", "price": 200, "soldOut": True}, {"name": "Regular", "price": 300},
               {"name": "Hidden", "price": 0, "isVisible": False}],
        "s3": [{"name": "Delegate Pass", "price": 900, "maxPerOrder": 1}, {"name": "Visitor", "isFree": True,
                                                                            "price": 0}],
    }
    read_slots = []

    async def read(_method, _path, params=None, body=None):
        read_slots.append(params["scheduleSlotId"])
        return tiers[params["scheduleSlotId"]]

    plain = [_row("Today Too", _slot("s0", "2026-11-20"), _slot("s9", "2026-11-22")),  # skipped: never read
             _row("Plain", _slot("s1", "2026-11-21")), _row("RaSa", _slot("s2", "2026-11-21")),
             _row("Indiajoy", _slot("s3", "2026-12-07"), _slot("s4", "2026-12-08"))]
    picks = await catalogue._tier_shapes(SimpleNamespace(read=read), plain, "2026-11-21")
    assert read_slots == ["s1", "s2", "s3"]
    assert (picks["tier_sold_out"], picks["sold_out_tier"], picks["open_tier"]) == ("RaSa", "Early Bird", "Regular")
    assert (picks["max_one"], picks["max_one_tier"]) == ("Indiajoy", "Delegate Pass")
    assert picks["mixed_tiers"] == "Indiajoy"  # RaSa's free tier is hidden, so it doesn't count
