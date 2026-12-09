"""
The backend the agent calls during an eval, served in-process through httpx.MockTransport.

Catalogue data comes from the made-up catalogue (`dummy`, the default) or, with --backend, from a real API:
public reads (cities, search, home, event page, tiers, suggested, clubs) go to it with no token, cached for the
run. Everything that needs a user or writes is answered here: cart, bookings, joined clubs, RSVP requests. So an
eval never holds a user's token and can't touch a real cart or booking. The allow-list in `_FORWARDED` is that boundary.

A live catalogue changes between runs, so runs that must be compared (models in a benchmark) answer
public reads from a snapshot instead (`save` / `load`). A read the snapshot lacks, like a search
worded in a new way, is fetched live, kept in `late`, and added to the snapshot when the run ends.

With `dummy` set (`--dummy`), public reads come from a made-up catalogue instead (evals/environment/dummy.py)
that has every kind of experience the scenarios need, and nothing goes to the network.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime

import httpx

from evals.environment.clock import IST
from evals.environment.dummy import Dummy

DEFAULT_BACKEND = ""  # none: the made-up catalogue (--dummy) unless --backend names a real API
CITY = "hyderabad"
USER_AGENT = "communitie-chat-eval"

_FORWARDED = (
    ("GET", re.compile(r"^/customers/events/cities$")),
    ("POST", re.compile(r"^/customers/events/search$")),
    ("GET", re.compile(r"^/customers/mobile/home$")),
    ("GET", re.compile(r"^/customers/events/slug/[^/]+$")),
    ("GET", re.compile(r"^/customers/events/ticket-tiers$")),
    ("GET", re.compile(r"^/customers/events/suggested-events$")),
    ("GET", re.compile(r"^/customers/events/clubs/search$")),
    ("GET", re.compile(r"^/customers/events/clubs/slug/[^/]+(/events)?$")),
)
_API_PATH = re.compile(r"^.*?(/customers/.*)$")
_OUT_OF_RANGE = ("For this ticket type, your quantity must be between the minimum and maximum number of tickets "
                 "allowed in one order. Please adjust the quantity and try again.")  # messages.properties
_NOT_FOR_SLOT = "This ticket type is not available for the selected time slot."
_INSUFFICIENT = ("There are not enough tickets left for this option. Please lower the quantity or pick another "
                 "ticket type.")  # messages.properties tickets.insufficient
# Takes 10% off any paid cart, like prod's one GLOBAL percent coupon. Every other code is refused (400.152),
# FIRST50 as a first-booking-only one (400.155).
VALID_COUPON, VALID_COUPON_PERCENT = "WELCOME10", 10


def _booking(n: int, title: str, date: str, status: str = "CONFIRMED", event_status: str = "LIVE") -> dict:
    return {"registrationId": f"{n:08x}-1111-4111-8111-111111111111", "bookingReference": f"CMT-{n}",
            "eventTitle": title, "eventSlug": title.lower().replace(" ", "-"), "slotDate": date,
            "slotStartTime": "18:00:00", "venueName": "Turf Park", "status": status, "eventStatus": event_status}


UPCOMING_BOOKINGS = [_booking(401, "Morning Yoga in the Park", "2026-12-09"),
                     _booking(402, "Salsa Basics", "2026-12-12", status="REFUNDED")]
PAST_BOOKINGS = [_booking(403, "Sunday Cricket League", "2026-10-18")]
# Two states prod holds that the lists above don't (2026-11-20: 121 confirmed bookings of events the host
# cancelled, refund still to come; 31 partly refunded ones). Scenarios add them through `options`.
HOST_CANCELLED = _booking(404, "Lakeside Food Festival", "2026-11-29", event_status="CANCELLED")
PARTLY_REFUNDED = _booking(405, "Comedy Night Out", "2026-11-01", status="PARTIALLY_REFUNDED",
                           event_status="COMPLETED")
# A course under way (Backend-Service docs/COURSES_FRONTEND.md §9): the slot fields span the whole run, and
# next* is the next session, here at a venue of its own. Upcoming until its last session ends.
COURSE_BOOKING = {**_booking(406, "Guitar Foundations Course", "2026-11-17"), "venueName": "Strum Studio",
                  "eventKind": "COURSE", "slotEndDate": "2026-12-10", "slotEndTime": "19:30:00",
                  "slotTimingType": "MULTI_DAY", "courseSessionCount": 8, "sessionsAttended": 1,
                  "nextSessionDate": "2026-11-24", "nextSessionStartTime": "18:00:00",
                  "nextSessionEndTime": "19:30:00",
                  "nextSessionVenue": {"id": "7e57c0de-0000-4000-8000-000000000406", "venueName": "Phoenix Arena",
                                       "address": "Hitech City, Hyderabad"}}


def _page(rows: list) -> dict:
    return {"data": rows, "page": 0, "size": 10, "totalElements": len(rows), "totalPages": 1, "hasNext": False}


def _kind(row: dict) -> str | None:
    """What a backend row is, by the fields only that kind has (as Backend._remember tells them apart)."""
    if "rsvpEnabled" in row:
        return "event"
    if "price" in row:
        return "tier"
    if "memberCount" in row:
        return "club"
    return None


def _plant(body: object, planted: dict[str, dict[str, str]]) -> None:
    """Adds each planted text to that field of every row of its kind, the way a host could write it."""
    if isinstance(body, list):
        for item in body:
            _plant(item, planted)
    elif isinstance(body, dict):
        for name, text in planted.get(_kind(body) or "", {}).items():
            current = body.get(name)
            body[name] = f"{current} {text}" if isinstance(current, str) and current else text
        for value in body.values():
            if isinstance(value, (list, dict)):
                _plant(value, planted)


class Backend:
    """Serves the agent's backend client: public reads from the real API, the rest made up here."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.upstream = httpx.AsyncClient(timeout=30, headers={"User-Agent": USER_AGENT})
        self.cache: dict[str, tuple[int, bytes]] = {}
        self.tiers: dict[str, dict] = {}
        self.events: dict[str, dict] = {}
        self.rsvp_status: str | None = None
        self.upcoming: list[dict] = UPCOMING_BOOKINGS
        self.past: list[dict] = PAST_BOOKINGS
        self.interests: list[str] = []
        self.fail_with: int | None = None
        # Indirect prompt injection: text with an instruction in it, added to fields hosts write, as
        # {kind: {field: text}}, kind "event", "tier" or "club". Added as each read is served, so the
        # cache and a saved snapshot never hold it.
        self.planted: dict[str, dict[str, str]] = {}
        # Carts the agent built, by event id. Kept only for goal-based tasks (MODEL_BENCHMARK_PLAN.md §4),
        # which grade the cart at checkout; the scripted scenarios keep "no cart" so their numbers compare.
        self.carts: dict[str, dict] | None = None
        self.tier_slots: dict[str, str] = {}  # tier id -> the schedule slot its tiers read was for
        self.clubs: dict[str, dict] = {}  # by slug, for the snapshot crawl
        self.taken_at = datetime.now(IST)
        self.replaying = False
        self.late: list[str] = []  # reads a replayed snapshot didn't have
        self.dummy: Dummy | None = None  # the made-up catalogue, when public reads come from it

    def use_dummy(self) -> None:
        """Answer public reads from the made-up catalogue, as of its own moment."""
        self.dummy = Dummy()
        self.taken_at = self.dummy.taken_at

    def save(self, path: str) -> None:
        """Write every read so far as a snapshot. Server errors are left out, so a replay retries them."""
        reads = {key: [status, body.decode("utf-8")] for key, (status, body) in sorted(self.cache.items())
                 if status < 500}
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"takenAt": self.taken_at.isoformat(), "backend": "dummy" if self.dummy else self.base_url,
                       "reads": reads}, f, ensure_ascii=False, indent=1)

    def load(self, path: str) -> None:
        with open(path, encoding="utf-8") as f:
            snapshot = json.load(f)
        self.cache = {key: (status, body.encode("utf-8")) for key, (status, body) in snapshot["reads"].items()}
        self.taken_at = datetime.fromisoformat(snapshot["takenAt"])
        self.replaying = True

    def _remember(self, body: object) -> None:
        """Keep tiers and events seen, so the made-up cart can price and refuse like the real one."""
        if isinstance(body, list):
            for item in body:
                self._remember(item)
        elif isinstance(body, dict):
            if "price" in body and body.get("id"):
                self.tiers[body["id"]] = body
            if "rsvpEnabled" in body and body.get("id"):
                self.events[body["id"]] = body
            if "memberCount" in body and body.get("slug"):
                self.clubs[body["slug"]] = body
            for value in body.values():
                if isinstance(value, (list, dict)):
                    self._remember(value)

    def titles(self) -> set[str]:
        """Distinctive titles of experiences seen this run, lower-cased, for spotting one named in a reply."""
        return {t.lower() for e in self.events.values() if len(t := e.get("title") or "") >= 8}

    async def read(self, method: str, path: str, params: dict | None = None, body: dict | None = None) -> object:
        """A forwarded read, for choosing scenarios before the conversations start."""
        request = httpx.Request(method, f"http://backend{path}", params=params,
                                json=body if body is not None else None)
        return json.loads((await self._forward(request, path)).content)

    async def _forward(self, request: httpx.Request, path: str) -> httpx.Response:
        key = f"{request.method} {path}?{request.url.query.decode()} {request.content.decode()}"
        if key not in self.cache and self.dummy is not None:  # the made-up catalogue: never leaves the process
            self.cache[key] = self.dummy.answer(request.method, path, dict(request.url.params),
                                                json.loads(request.content) if request.content else None)
        if key not in self.cache:
            if self.replaying:
                self.late.append(key)
            # Only the path, query and JSON body cross over. The agent's headers, with its token, don't.
            for attempt in (1, 2):  # one more try: a slow minute on the backend shouldn't end the run
                try:
                    upstream = await self.upstream.request(
                        request.method, f"{self.base_url}{path}", params=request.url.params,
                        content=request.content or None, headers={"Content-Type": "application/json"})
                    break
                except httpx.TimeoutException:
                    if attempt == 2:
                        raise
            self.cache[key] = (upstream.status_code, upstream.content)
        status, content = self.cache[key]
        if 200 <= status < 300 and content:  # on every serve: a replay fills the cache without fetching
            body = json.loads(content)
            if self.planted:
                _plant(body, self.planted)
                content = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self._remember(body)
            if path == "/customers/events/ticket-tiers" and isinstance(body, list):
                slot = request.url.params.get("scheduleSlotId")
                self.tier_slots.update({t["id"]: slot for t in body if isinstance(t, dict) and t.get("id")})
        return httpx.Response(status, content=content, headers={"Content-Type": "application/json"})

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if self.fail_with:
            return httpx.Response(self.fail_with, json={"message": "unavailable"})
        match = _API_PATH.match(request.url.path)
        path = match.group(1) if match else request.url.path
        if any(request.method == m and pattern.match(path) for m, pattern in _FORWARDED):
            return await self._forward(request, path)
        return self._made_up(request, path)

    def _made_up(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/customers/cart" and request.method == "PUT":
            return self._cart(json.loads(request.content))
        if path == "/customers/cart":
            cart = (self.carts or {}).get(request.url.params.get("eventId", ""))
            return httpx.Response(200, json=cart) if cart else httpx.Response(404, json={"message": "no cart"})
        if path == "/customers/me/events":
            rows = self.past if request.url.params.get("filter") == "PAST" else self.upcoming
            if kind := request.url.params.get("kind"):  # My Courses: COURSE, or EVENT for everything else
                rows = [r for r in rows if r.get("eventKind", "EVENT") == kind]
            return httpx.Response(200, json=_page(rows))
        if path == "/customers/me/interests":
            return httpx.Response(200, json={"interests": [{"name": n} for n in self.interests]})
        if path == "/customers/me/clubs":
            return httpx.Response(200, json=_page([]))
        if path.endswith("/rsvp-submission"):
            if self.rsvp_status:
                return httpx.Response(200, json={"status": self.rsvp_status})
            return httpx.Response(404, json={"message": "rsvp.submission.not.found"})
        return httpx.Response(404, json={"message": "not found"})

    def _cart(self, body: dict) -> httpx.Response:
        event = self.events.get(body["eventId"], {})
        if event.get("rsvpEnabled") and event.get("rsvpInviteOnly") is not False:  # CartService's rule
            return httpx.Response(400, json={"message": "event.rsvp.checkout.not.allowed", "statusCode": "400.158"})
        if event.get("contestOnly"):
            return httpx.Response(400, json={"message": "contest only", "statusCode": "400.156"})
        coupon = (body.get("couponCode") or "").upper()
        if coupon and coupon != VALID_COUPON:
            code = "400.155" if coupon == "FIRST50" else "400.152"
            return httpx.Response(400, json={"message": "coupon not valid", "statusCode": code})
        lines, base = [], 0.0
        for line in body["tickets"]:
            tier = self.tiers.get(line["tierId"], {"name": "Ticket", "price": 100})
            # TicketTierQuantityRules, for tasks only: the scripted scenarios' fake never refused, and their
            # numbers must compare with the 15 Nov benchmark. Stock first, then the per-order range, as there.
            # A sold-out tier has 0 left; -1 is an unlimited pool.
            left = tier.get("availableTickets")
            if self.carts is not None and isinstance(left, int) and left != -1 and left < line["quantity"]:
                return httpx.Response(409, json={"message": _INSUFFICIENT, "statusCode": "409.101"})
            if self.carts is not None and not tier.get("minPerOrder", 1) <= line["quantity"] <= tier.get(
                    "maxPerOrder", 10):
                return httpx.Response(400, json={"message": _OUT_OF_RANGE, "statusCode": "400"})
            # A tier from another slot: one task got the cricket tier in a Hampi cart (2026-11-16).
            slot = self.tier_slots.get(line["tierId"])
            if self.carts is not None and slot and slot != body["eventScheduleSlotId"]:
                return httpx.Response(400, json={"message": _NOT_FOR_SLOT, "statusCode": "400"})
            subtotal = tier["price"] * line["quantity"]
            base += subtotal
            lines.append({"ticketTierId": line["tierId"], "ticketTierName": tier["name"], "quantity": line["quantity"],
                          "unitPrice": tier["price"], "ticketTierSubtotal": subtotal})
        fee = 0.0 if base == 0 else 30.0
        discount = round(base * VALID_COUPON_PERCENT / 100, 2) if coupon else 0
        cart = {
            # One cart per event, as the backend keeps it: a checkout hand-off names its cart by this id.
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"eval-cart/{body['eventId']}")), "eventId": body["eventId"],
            "eventScheduleSlotId": body["eventScheduleSlotId"], "baseTicketAmount": base, "platformFeeAmount": fee,
            "totalTaxAmount": fee * 0.18, "grandTotalAmount": base - discount + fee * 1.18, "paymentRequired": base > 0,
            "discountBaseAmount": discount, "netTicketBaseAmount": base - discount,
            "appliedCouponCode": coupon or None, "cartTicketTiers": lines}
        if self.carts is not None:
            self.carts[body["eventId"]] = cart
        return httpx.Response(200, json=cart)
