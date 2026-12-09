"""
Demo mode's backend: answered in-process, so the service runs with no backend, database or account.

With backend.api-url=demo, the agent's backend client (tools/backend.py) and the feature-flag read (core/features.py)
send their requests through an httpx.MockTransport instead of the network. Behind it is the evals' own made-up
backend (evals/environment/backend.py over the catalogue in evals/environment/dummy.py), so the demo and the
benchmark answer alike:
  - public reads (cities, search, home, event pages, tiers, clubs) come from the made-up Hyderabad catalogue;
  - the user's own data (cart, bookings, interests) is made up per demo user and kept in memory, keyed by the
    browser's X-Installation-Id; past _MAX_USERS the least recent user's data is dropped;
  - GET /users/me answers `assistant_chat: true`, so the flag gate (api/access.py) lets demo users in.
The catalogue is as of a Friday afternoon (dummy.TAKEN_AT). `freeze_clock()` makes that moment "now" for the agent
too, as an eval does, so "this weekend" finds that weekend's experiences whatever today's date is.
"""
from __future__ import annotations

from collections import OrderedDict
from typing import TYPE_CHECKING

import httpx

from agentic.core.config import DEMO_BACKEND, settings

if TYPE_CHECKING:
    from evals.environment.backend import Backend

BASE_URL = "http://demo-backend/api/v1"
_MAX_USERS = 500
_ME_PATH = "/users/me"
_ANONYMOUS = "demo"


class DemoBackend:
    """One made-up catalogue shared by everyone; one made-up cart and booking list per demo user."""

    def __init__(self) -> None:
        from evals.environment.dummy import Dummy

        self.catalogue = Dummy()
        self._users: OrderedDict[str, Backend] = OrderedDict()

    def backend_for(self, user: str) -> Backend:
        from evals.environment.backend import Backend

        api = self._users.get(user)
        if api is not None:
            self._users.move_to_end(user)
            return api
        api = Backend(BASE_URL)
        api.dummy, api.taken_at = self.catalogue, self.catalogue.taken_at  # use_dummy(), sharing one catalogue
        api.carts = {}  # keep the carts the agent builds, as a goal-based eval task does
        self._users[user] = api
        while len(self._users) > _MAX_USERS:
            self._users.popitem(last=False)
        return api

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(_ME_PATH):
            return httpx.Response(200, json={"features": {"assistant_chat": True}})
        user = request.headers.get("X-Installation-Id") or _ANONYMOUS
        return await self.backend_for(user).handle(request)


_demo: DemoBackend | None = None


def enabled() -> bool:
    return settings.backend_api_url == DEMO_BACKEND


def client_target() -> tuple[str, httpx.AsyncBaseTransport | None]:
    """(base_url, transport) for a backend client: the demo backend in demo mode, else the real URL over HTTP."""
    global _demo
    if not enabled():
        return settings.backend_api_url, None
    if _demo is None:
        _demo = DemoBackend()
    return BASE_URL, httpx.MockTransport(_demo.handle)


def freeze_clock() -> None:
    """Make the catalogue's own moment "now" for the agent, so its dates line up with the catalogue's."""
    from evals.environment import clock
    from evals.environment.dummy import TAKEN_AT

    clock.freeze(TAKEN_AT)
