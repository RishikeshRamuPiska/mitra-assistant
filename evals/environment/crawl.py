"""Fill a snapshot with the whole public catalogue, not only what one model happened to read.

Every read goes through the agent's own backend tool functions, so it is keyed exactly as the agent
will send it during a replay. Searches with free text can't be foreseen; a replay adds those.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable

from agentic.agents.assistant.roles.customer import ui
from agentic.agents.assistant.roles.customer.enums import ClubEventsTiming, DateWindow, SearchSort
from agentic.agents.assistant.roles.customer.tools import backend
from agentic.agents.assistant.roles.customer.tools.backend import ClientContext
from agentic.core.auth import Caller
from evals.environment.backend import CITY, Backend

_MAX_PAGES = 30
_PARALLEL = 4  # gentle on prod: a crawl is a few hundred reads


async def _each(items: Iterable, fetch: Callable[..., Awaitable]) -> None:
    gate = asyncio.Semaphore(_PARALLEL)

    async def one(item: object) -> None:
        async with gate:
            await fetch(item)

    await asyncio.gather(*(one(item) for item in items))


def _upcoming_slots(event: dict) -> list[dict]:
    today = ui._now().strftime("%Y-%m-%d")
    return [s for ts in event.get("timeSlots") or [] for s in ts.get("scheduleSlots") or []
            if s.get("active") is not False and (s.get("slotDate") or "") >= today and s.get("id")]


async def crawl(api: Backend) -> None:
    caller = Caller(user_id="eval-user", access_token="not-a-real-token")
    ctx = ClientContext(city_slug=CITY, timezone="Asia/Kolkata")

    await backend.list_active_cities(caller)
    cities = await api.read("GET", "/customers/events/cities")
    city_id = next(c["id"] for c in cities.get("cities") or [] if c.get("slug") == CITY)
    await backend.get_recommended_events(caller, CITY, ctx=ctx)

    # Every event: page through the plain search until a page brings nothing new.
    for page in range(_MAX_PAGES):
        known = len(api.events)
        await backend.search_events(caller, CITY, ctx=ctx, page=page)
        if len(api.events) == known and page:
            break
    # The searches a model makes without free text: each date window, each sort, and both together.
    windows = [None, *(w for w in DateWindow if w != DateWindow.CUSTOM)]
    sorts = [None, *(s for s in SearchSort if s != SearchSort.NEAREST)]
    await _each([(w, s) for w in windows for s in sorts],
                lambda ws: backend.search_events(caller, CITY, ctx=ctx, dateWindow=ws[0], sort=ws[1]))
    # A model looks an experience up by its title ("I want to book Paint and Pulse").
    titles = {e["title"] for e in api.events.values() if e.get("title") and e.get("cityId")}
    await _each(sorted(titles), lambda title: backend.search_events(caller, CITY, ctx=ctx, search=title))

    # Each event's page, then the tiers of every upcoming slot and its "more like this".
    await _each([e["slug"] for e in list(api.events.values()) if e.get("slug")],
                lambda slug: backend.get_event(caller, slug))
    events = [e for e in api.events.values() if e.get("id")]
    await _each([(e["id"], s["id"]) for e in events for s in _upcoming_slots(e)],
                lambda ids: backend.get_ticket_tiers(caller, ids[0], ids[1]))
    await _each([e["id"] for e in events], lambda event_id: backend.get_suggested_events(caller, event_id))

    # Every club: its profile and its upcoming and past events.
    for page in range(_MAX_PAGES):
        known = len(api.clubs)
        await backend.search_clubs(caller, city_id, page=page)
        if len(api.clubs) == known and page:
            break
    await _each(list(api.clubs), lambda slug: backend.get_club(caller, slug))
    await _each([(slug, timing) for slug in list(api.clubs) for timing in ClubEventsTiming],
                lambda st: backend.get_club_events(caller, st[0], st[1]))
