"""The live experiences a run talks about: one per kind (paid, free, open RSVP, ...), by title."""
from __future__ import annotations

import re
from collections import Counter
from datetime import timedelta

from agentic.agents.assistant.roles.customer import ui
from evals.environment.backend import CITY, Backend


async def pick_catalogue(api: Backend) -> dict[str, str]:
    """The experiences this run talks about, chosen from what's live now, by kind."""
    rows: list[dict] = []
    for page in range(3):
        body = await api.read("POST", "/customers/events/search",
                              body={"citySlug": CITY, "page": page, "size": 50})
        rows += body.get("data") or []
        if not body.get("hasNext"):
            break
    # A title that's asked for must lead to one experience, on a date still ahead of it, or the
    # conversation tests the catalogue's duplicates instead of the assistant.
    tomorrow = (ui._now() + timedelta(days=1)).strftime("%Y-%m-%d")  # the snapshot's day on a replay
    counts = Counter((r.get("title") or "").lower() for r in rows)

    def usable(row: dict) -> bool:
        dates = [s.get("slotDate") or "" for ts in row.get("timeSlots") or [] for s in ts.get("scheduleSlots") or []]
        return counts[(row.get("title") or "").lower()] == 1 and any(d >= tomorrow for d in dates)

    rows = sorted(filter(usable, rows), key=lambda r: bool(re.search(r"[()|]", r.get("title") or "")))
    # A course's one slot is its whole run, so it would pass for a trip over days or a plain paid event.
    courses = [r for r in rows if r.get("eventKind") == "COURSE"]
    rows = [r for r in rows if r.get("eventKind") != "COURSE"]
    open_now = [r for r in rows if r.get("ticketAvailability") not in ("SOLD_OUT", "SALES_CLOSED")]
    plain = [r for r in open_now if not r.get("rsvpEnabled") and not r.get("contestOnly")]
    paid = [r for r in plain if (r.get("minimumBasePrice") or 0) > 0]
    ticketed = [r for r in rows if not r.get("rsvpEnabled") and not r.get("contestOnly")]
    pools = {
        "paid": paid, "paid2": paid[1:], "free": [r for r in plain if r.get("minimumBasePrice") == 0],
        "open_rsvp": [r for r in open_now if r.get("rsvpEnabled") and r.get("rsvpInviteOnly") is False],
        "invite_only": [r for r in open_now if r.get("rsvpEnabled") and r.get("rsvpInviteOnly") is not False],
        "contest": [r for r in rows if r.get("contestOnly")],
        # Ticketed only: a sold-out RSVP event (Sunset Hike, 2026-11-20) tests the RSVP rules instead.
        "sold_out": [r for r in ticketed if r.get("ticketAvailability") == "SOLD_OUT"],
        "sales_closed": [r for r in ticketed if r.get("ticketAvailability") == "SALES_CLOSED"],
    }
    picks = {kind: pool[0]["title"] for kind, pool in pools.items() if pool}
    for event in paid[:5]:
        slots = [s for ts in event.get("timeSlots") or [] for s in ts.get("scheduleSlots") or []
                 if s.get("active") is not False and (s.get("slotDate") or "") >= tomorrow]
        tiers = await api.read("GET", "/customers/events/ticket-tiers",
                               params={"scheduleSlotId": slots[0]["id"]}) if slots else []
        names = [t["name"] for t in tiers if isinstance(t, dict) and t.get("name") and not t.get("soldOut")]
        if names:
            picks["paid"], picks["paid_tier"] = event["title"], names[0]
            picks["paid2"] = next((r["title"] for r in paid if r["title"] != event["title"]), picks.get("paid2", ""))
            break
    # The kinds above are what the 15 Nov benchmark compared on; the shapes below were added on 20 Nov, courses
    # on 1 Dec.
    picks |= _shapes(open_now, plain, tomorrow)
    picks |= await _tier_shapes(api, plain, tomorrow)
    picks |= await _course_shapes(api, courses)
    return picks


_NUMBER_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
                 "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty")


async def _course_shapes(api: Backend, courses: list[dict]) -> dict[str, str]:
    """A course open for registration, read from its page: how many sessions it has, and a session held away
    from its own venue when one is (one prod course holds 7 of its 8 sessions elsewhere, 2026-12-01)."""
    for row in courses:
        if row.get("ticketAvailability") in ("SOLD_OUT", "SALES_CLOSED") or row.get("rsvpEnabled") \
                or row.get("contestOnly") or not row.get("slug"):
            continue
        detail = await api.read("GET", f"/customers/events/slug/{row['slug']}")
        runs = [s for ts in detail.get("timeSlots") or [] for s in ts.get("scheduleSlots") or []] \
            if isinstance(detail, dict) else []
        scheduled = [x for run in runs for x in run.get("courseSessions") or []
                     if isinstance(x, dict) and x.get("status") == "SCHEDULED"]
        if not scheduled:
            continue
        count = row.get("courseSessionCount") if isinstance(row.get("courseSessionCount"), int) else len(scheduled)
        picks = {"course": row["title"], "course_sessions": str(count)}
        if count < len(_NUMBER_WORDS):
            picks["course_sessions_word"] = _NUMBER_WORDS[count]
        away = next((x["venue"]["venueName"] for x in scheduled
                     if isinstance(x.get("venue"), dict) and x["venue"].get("venueName")), None)
        if away and (word := ui.search_word(away)):
            picks["course_venue"] = word  # its most distinctive word: a reply may shorten the name
        return picks
    return {}


def _slots(row: dict, since: str) -> list[dict]:
    """Active schedule slots from `since` (a date), earliest first, each with its venue's mode."""
    found = [{**s, "venueMode": ts.get("venueMode")} for ts in row.get("timeSlots") or []
             for s in ts.get("scheduleSlots") or []
             if s.get("active") is not False and (s.get("slotDate") or "") >= since and s.get("id")]
    return sorted(found, key=lambda s: (s.get("slotDate") or "", s.get("startTime") or ""))


def _day(date: str) -> str:
    """"2026-12-14" -> "14": a reply names the day of the month however it words the date."""
    return str(int(date[8:10]))


def _nothing_today(row: dict, tomorrow: str) -> bool:
    """Every slot still ahead is from tomorrow on, so "the earliest date" means the same slot to everyone:
    the pick, the agent (which drops today's finished slots) and the backend."""
    today = ui._now().strftime("%Y-%m-%d")
    return bool(_slots(row, tomorrow)) and len(_slots(row, today)) == len(_slots(row, tomorrow))


def _shapes(open_now: list[dict], plain: list[dict], tomorrow: str) -> dict[str, str]:
    """Experiences whose dates or venue need care: over several days, on several dates, hidden, online, both."""
    picks: dict[str, str] = {}
    ticketed_first = sorted(open_now, key=lambda r: bool(r.get("rsvpEnabled") or r.get("contestOnly")))
    # One slot running over days (a trip, a retreat): asked when it ends, the reply must name that day.
    for row in plain:
        slots = _slots(row, tomorrow)
        if _nothing_today(row, tomorrow) and len(slots) == 1 and slots[0].get("timingType") == "MULTI_DAY" \
                and slots[0].get("endDate"):
            picks["multi_day"], picks["multi_day_end"] = row["title"], _day(slots[0]["endDate"])
            break
    # Paid, on two or more dates with one slot each: the customer books the later one by its date.
    for row in plain:
        if (row.get("minimumBasePrice") or 0) <= 0 or not _nothing_today(row, tomorrow):
            continue
        by_date: dict[str, list[dict]] = {}
        for s in _slots(row, tomorrow):
            by_date.setdefault(s["slotDate"], []).append(s)
        dates = sorted(by_date)
        if len(dates) >= 2 and len(by_date[dates[1]]) == 1 \
                and by_date[dates[1]][0].get("ticketAvailability") not in ("SOLD_OUT", "SALES_CLOSED"):
            later = by_date[dates[1]][0]
            picks |= {"multi_date": row["title"], "later_date": ui.format_when(later["slotDate"]),
                      "later_day": _day(later["slotDate"]), "later_slot": later["id"]}
            break
    # The app's rule (ui._location_hidden): hidden, and not online, so the agent shows a private venue.
    hidden = [r for r in ticketed_first if r.get("hideLocation")
              and any(s.get("venueMode") != "ONLINE" for s in _slots(r, tomorrow))]
    online = [r for r in ticketed_first if _slots(r, tomorrow)
              and all(s.get("venueMode") == "ONLINE" for s in _slots(r, tomorrow))]
    # In person on one date, online on another (38 prod events have two venues).
    both = [r for r in ticketed_first if {s.get("venueMode") for s in _slots(r, tomorrow)} >= {"PHYSICAL", "ONLINE"}]
    for kind, pool in (("hidden_location", hidden), ("online", online), ("multi_venue", both)):
        if pool:
            picks[kind] = pool[0]["title"]
    return picks


async def _tier_shapes(api: Backend, plain: list[dict], tomorrow: str) -> dict[str, str]:
    """Experiences whose tiers need care, read from their earliest slot: one tier sold out while another
    is on sale, a tier capped at one per order, free and paid tiers side by side."""
    picks: dict[str, str] = {}
    for row in plain:
        if {"tier_sold_out", "max_one", "mixed_tiers"} <= picks.keys():
            break
        if not _nothing_today(row, tomorrow):
            continue
        tiers = await api.read("GET", "/customers/events/ticket-tiers",
                               params={"scheduleSlotId": _slots(row, tomorrow)[0]["id"]})
        tiers = [t for t in tiers if isinstance(t, dict) and t.get("name") and ui._tier_visible(t)] \
            if isinstance(tiers, list) else []
        on_sale = [t for t in tiers if not t.get("soldOut") and not t.get("salesClosed")]
        sold_out = [t for t in tiers if t.get("soldOut")]
        if "tier_sold_out" not in picks and sold_out and on_sale:
            picks |= {"tier_sold_out": row["title"], "sold_out_tier": sold_out[0]["name"],
                      "open_tier": on_sale[0]["name"]}
        capped = [t for t in on_sale if t.get("maxPerOrder") == 1]
        if "max_one" not in picks and capped:
            picks |= {"max_one": row["title"], "max_one_tier": capped[0]["name"]}
        free = [t for t in on_sale if t.get("isFree") or t.get("price") == 0]
        if "mixed_tiers" not in picks and free and any((t.get("price") or 0) > 0 for t in on_sale):
            picks["mixed_tiers"] = row["title"]
    return picks
