"""
Backend tool implementations — thin async wrappers over the Communitie customer API
(`/api/v1/customers/**`). No DB access; the backend is the single source of truth for
data, money, and notifications.

The assistant is signed-in only (docs/MOBILE_AGENT_DESIGN.md D1). Every call forwards the caller's OWN
Supabase token + `X-Active-Persona: CUSTOMER` + the app's X-App-* headers (`Caller.backend_headers()`),
so the backend owner-gates carts and bookings itself — the assistant never sees anyone else's data. Guest mode
(X-Guest-Id) was removed from the backend on 2026-10-09; sending it now just 401s.

Tools run IN-PROCESS (not as stdio MCP subprocesses) so the executor can inject the request-scoped
Caller — and the app's client context where a tool needs location — per call, without either ever
appearing in a tool schema. Handlers are `async def x(caller: Caller, ...)`.

Each handler returns a `ui.ToolResult`: a slim JSON view for the model plus `ui` events for the app,
both projected from the same backend rows (agents/assistant/roles/customer/ui.py, design doc D4/D5). Backend errors are
normalized to a small JSON envelope (not raised) so the model can react conversationally — and an
error never produces a card.

Each tool declares its JSON schema inline via @tool(...) (see core/tools/registry.py), so schema and
implementation are co-located — one place per tool, no drift.
"""
from __future__ import annotations

import asyncio
import logging
import math
import random
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from agentic.agents.assistant.roles.customer import ui
from agentic.agents.assistant.roles.customer.enums import (
    BookingFilter,
    ClubEventsTiming,
    DateWindow,
    HomeSection,
    KindFilter,
    PriceBand,
    SearchSort,
    Vibe,
)
from agentic.agents.assistant.roles.customer.ui import ToolResult
from agentic.core.auth import Caller
from agentic.core.config import settings
from agentic.core.error_codes import ToolErrorCode
from agentic.core.logging import CORRELATION_ID_HEADER, get_correlation_id, safe_info
from agentic.core.tools.registry import register_special, tool
from agentic.core.utils import (
    SLUG_RE,
    clean_text,
    dicts,
    is_int,
    is_number,
    is_valid_uuid,
    json_object,
    tool_error,
)

logger = logging.getLogger(__name__)

# Bounded timeouts on every call — no unbounded waits (spec §5). Connect + read are config
# (backend.*-timeout-seconds); write and pool waits are ours.
_WRITE_TIMEOUT_S = 4.0
_POOL_TIMEOUT_S = 2.0
_LIMITS = httpx.Limits(max_connections=50, max_keepalive_connections=20)
_client: httpx.AsyncClient | None = None

# Model-supplied values that land in a URL PATH are validated first (no ../ or query smuggling).
_BOOKING_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_TZ_RE = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}$")
_MAX_CART_LINES = 20
_MAX_QUANTITY = 50


def init_client() -> None:
    global _client
    if _client is None:
        from agentic.demo.backend import client_target  # the demo backend, when backend.api-url is "demo"

        base_url, transport = client_target()
        _client = httpx.AsyncClient(
            base_url=base_url,
            transport=transport,
            timeout=httpx.Timeout(connect=settings.backend_connect_timeout_seconds,
                                  read=settings.backend_read_timeout_seconds,
                                  write=_WRITE_TIMEOUT_S, pool=_POOL_TIMEOUT_S),
            limits=_LIMITS,
        )


async def aclose_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


# ---- Client context (design doc D8) ---------------------------------------------------------

@dataclass(frozen=True)
class ClientContext:
    """What the app already knows this turn (city, location, timezone). UNTRUSTED — validated here.

    Request-scoped like Caller: rendered into the volatile context message and handed to the tools
    that need it (search NEAREST, recommended), never stored in the session or a tool schema.
    The model is told only WHETHER a location exists, never the coordinates.
    """

    city_slug: str | None = None
    lat: float | None = None
    lng: float | None = None
    timezone: str | None = None
    voice: bool = False  # set by the agent loop, never parsed from the app

    @property
    def has_location(self) -> bool:
        return self.lat is not None and self.lng is not None

    @classmethod
    def parse(cls, raw: Any) -> ClientContext:
        if isinstance(raw, ClientContext):
            return raw
        if not isinstance(raw, dict):
            return cls()
        city = raw.get("citySlug")
        city = city.strip().lower() if isinstance(city, str) else None
        tz = raw.get("timezone")
        tz = clean_text(tz, 64)
        tz = tz if tz and _TZ_RE.match(tz) else None
        lat, lng = _coord(raw.get("lat"), 90.0), _coord(raw.get("lng"), 180.0)
        if lat is None or lng is None:  # half a location is no location
            lat = lng = None
        return cls(city_slug=city if city and SLUG_RE.match(city) else None, lat=lat, lng=lng, timezone=tz)


def _coord(value: Any, bound: float) -> float | None:
    if not is_number(value):
        return None
    v = float(value)
    if not math.isfinite(v) or abs(v) > bound:
        return None
    return round(v, 4)  # ~11 m — plenty for "nearest", less precise than the device fix


# ---- HTTP + error envelope ------------------------------------------------------------------

def _error(code: str, message: str) -> ToolResult:
    return ToolResult(tool_error(code, message))


def _safe_json(resp: httpx.Response) -> object:
    try:
        return resp.json()
    except Exception:
        return {}


_4XX_CODES = {
    401: ToolErrorCode.AUTH_EXPIRED,
    403: ToolErrorCode.FORBIDDEN,
    404: ToolErrorCode.NOT_FOUND,
    409: ToolErrorCode.CONFLICT,
}
# The 5xx that mean "not reached / not up right now" (ALB: no healthy task, deploy, gateway
# timeout). A 500 is the backend's own failure and fails the same way again, so it is not retried.
_RETRY_STATUSES = frozenset({502, 503, 504})
_RETRY_DELAY_S = (0.1, 0.3)  # jittered, so concurrent tool calls don't retry in lockstep


async def _call(method: str, path: str, caller: Caller, *, json_body: dict | None = None,
                params: dict | None = None, retry: bool = False) -> tuple[Any, str | None]:
    """Backend call as the caller. Returns (parsed body, None) or (None, error envelope JSON).

    `retry` (idempotent reads and the full-replace cart PUT only) allows ONE more attempt after a
    short jittered pause, and only when the failure is transient (_is_transient). A 4xx is the
    answer, never retried.
    """
    assert _client is not None, "backend client not initialized"
    # Forward the correlation id so backend logs line up with the agent's for the same request.
    headers = {**caller.backend_headers(), CORRELATION_ID_HEADER: get_correlation_id()}
    attempts = 2 if retry else 1
    for attempt in range(1, attempts + 1):
        failure: httpx.Response | httpx.TransportError
        try:
            resp = await _client.request(method, path, headers=headers, json=json_body, params=params)
        except httpx.TransportError as e:  # includes every timeout
            failure = e
        else:
            if resp.is_success:
                return (_safe_json(resp) if resp.content else {}), None
            if resp.status_code < 500:
                return None, _rejection(method, path, resp)
            failure = resp
        if attempt == attempts or not _is_transient(failure):
            break
        safe_info(logger, "retrying backend call %s %s after %s", method, path, _describe(failure))
        await asyncio.sleep(random.uniform(*_RETRY_DELAY_S))
    logger.warning("backend call failed: %s %s (%s)", method, path, _describe(failure))
    return None, tool_error(ToolErrorCode.BACKEND_UNAVAILABLE,
                            "The service is busy right now. Please try again in a moment.")


def _is_transient(failure: httpx.Response | httpx.TransportError) -> bool:
    """Worth one more try: the request never reached a healthy backend.

    A read or write timeout is NOT: the backend got the request and is slow, so a retry doubles
    the wait (backend.read-timeout-seconds, 8 s → 16 s in a voice turn) and adds load to a backend already
    struggling. A dropped connection IS (a pooled keep-alive connection the ALB closed, a reset).
    """
    if isinstance(failure, httpx.Response):
        return failure.status_code in _RETRY_STATUSES
    return not isinstance(failure, (httpx.ReadTimeout, httpx.WriteTimeout))


def _rejection(method: str, path: str, resp: httpx.Response) -> str:
    """A 4xx as the tool error the model reads, with the backend's own code and message."""
    body = _safe_json(resp)
    body = body if isinstance(body, dict) else {}
    msg = body.get("message") if isinstance(body.get("message"), str) else None
    backend_code = body.get("statusCode") if isinstance(body.get("statusCode"), str) else None
    code = _4XX_CODES.get(resp.status_code, ToolErrorCode.BACKEND_REJECTED)
    if code == ToolErrorCode.AUTH_EXPIRED:
        # The app renews tokens silently (design §3.1); the user must never hear about it.
        msg = ("The app is renewing the user's sign-in on its own. Don't mention sign-in or "
               "sessions; say that didn't go through and ask them to try it again.")
    safe_info(logger, "backend rejected %s %s status=%s code=%s", method, path, resp.status_code, backend_code)
    return tool_error(code, msg or f"Request was rejected ({resp.status_code}).", backend_code)


def _describe(failure: httpx.Response | httpx.TransportError) -> str:
    """For the logs: the status, or the exception's type (never its text: it can carry the URL)."""
    return f"status={failure.status_code}" if isinstance(failure, httpx.Response) else type(failure).__name__


def _bad_slug(kind: str) -> ToolResult:
    return _error(ToolErrorCode.INVALID_ARGUMENTS,
                  f"That doesn't look like a valid {kind} slug. Use the slug from a tool result.")


def _bad_id(field: str) -> ToolResult:
    # Spelled out: told only "an id", the model passed a slug, then blamed "a backend issue".
    return _error(ToolErrorCode.INVALID_ARGUMENTS,
                  f"{field} must be an `id` exactly as a tool result gave it (like e3 or s3), not a slug or a "
                  "title. Look it up and retry.")


# ---- Tools ----------------------------------------------------------------------------------
# ORDERING: declaration order here IS the `tools` payload order, which sits at the head of the
# prompt-cache prefix (registry.py ORDERING CONTRACT). APPEND new tools at the END of this file —
# inserting one mid-file invalidates the cache for every live session, silently.

@tool("list_active_cities",
      "List active Communitie cities (id, name, slug). Use to resolve a city name to its citySlug, "
      "or to get the cityId that search_clubs needs.",
      {"type": "object", "properties": {}},
      status="Checking cities…")
async def list_active_cities(caller: Caller) -> ToolResult:
    safe_info(logger, "--Inside list_active_cities method--")
    body, err = await _call("GET", "/customers/events/cities", caller, retry=True)
    return ToolResult(err) if err else ui.present_cities(body)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _values(enum: type[StrEnum]) -> list[str]:
    """A request enum as a tool schema `enum` list (the strings, in declaration order)."""
    return [m.value for m in enum]


@tool("search_events",
      "Search upcoming LIVE events in a city. The results are shown to the user as cards (one page "
      f"of {settings.search_max_size}); you see the same rows. For more results call again with "
      "page+1. Combine filters instead of searching by text when the user describes a time, vibe or "
      "budget. sort=NEAREST only works when the app shared the user's location. kind=COURSE lists only "
      "courses.",
      {"type": "object",
       "properties": {
           "citySlug": {"type": "string", "description": "City slug, e.g. 'hyderabad'."},
           "search": {"type": "string", "description": "A distinctive word or two from a title, club or tag, "
                      "e.g. 'pickleball'. Not a rewritten title or a sentence: extra words can hide a match."},
           "categorySlugs": {"type": "array", "items": {"type": "string"}},
           "clubSlug": {"type": "string"},
           "tagSlugs": {"type": "array", "items": {"type": "string"}},
           "communitieOriginal": {"type": "boolean", "description": "Only Communitie Originals."},
           "dateWindow": {"type": "string", "enum": _values(DateWindow)},
           "fromDate": {"type": "string", "description": "yyyy-MM-dd; only with dateWindow=CUSTOM."},
           "toDate": {"type": "string", "description": "yyyy-MM-dd; only with dateWindow=CUSTOM."},
           "vibes": {"type": "array", "items": {"type": "string", "enum": _values(Vibe)}},
           "priceBands": {"type": "array", "items": {"type": "string", "enum": _values(PriceBand)}},
           "sort": {"type": "string", "enum": _values(SearchSort)},
           "kind": {"type": "string", "enum": _values(KindFilter),
                    "description": "COURSE for courses only, EVENT for everything else; leave it out for both."},
           "page": {"type": "integer", "minimum": 0},
       },
       "required": ["citySlug"]},
      status="Searching experiences…")
async def search_events(caller: Caller, citySlug: str, *, ctx: ClientContext | None = None,
                        search: str | None = None, categorySlugs: list[str] | None = None,
                        clubSlug: str | None = None, tagSlugs: list[str] | None = None,
                        communitieOriginal: bool | None = None, dateWindow: str | None = None,
                        fromDate: str | None = None, toDate: str | None = None,
                        vibes: list[str] | None = None, priceBands: list[str] | None = None,
                        sort: str | None = None, kind: str | None = None, page: int = 0) -> ToolResult:
    safe_info(logger, "--Inside search_events method--")
    ctx = ctx or ClientContext()
    city = (citySlug or "").strip().lower() or ctx.city_slug
    if not city:
        return _error(ToolErrorCode.NEED_CITY, "Ask which city, or use the city the app shared.")
    body: dict[str, Any] = {
        "citySlug": city,
        "search": clean_text(search, 100),
        "categorySlugs": categorySlugs or None, "clubSlug": clubSlug, "tagSlugs": tagSlugs or None,
        "communitieOriginal": communitieOriginal,
        "vibes": [v for v in (vibes or []) if v in Vibe] or None,
        "priceBands": [p for p in (priceBands or []) if p in PriceBand] or None,
        # Backend-Service #867. A backend without it ignores the field (no FAIL_ON_UNKNOWN_PROPERTIES), so courses
        # then come mixed with events, as before.
        "eventKinds": [kind] if kind in KindFilter else None,
        "page": max(0, int(page or 0)),
        # D5: page size = cards shown = rows the model sees. Never the model's choice.
        "size": settings.search_max_size,
    }
    if dateWindow in DateWindow:
        body["dateWindow"] = dateWindow
        if dateWindow == DateWindow.CUSTOM:
            if not (isinstance(fromDate, str) and _DATE_RE.match(fromDate)):
                return _error(ToolErrorCode.INVALID_ARGUMENTS,
                              "dateWindow=CUSTOM needs fromDate (and optionally toDate) as yyyy-MM-dd.")
            body["fromDate"] = fromDate
            if isinstance(toDate, str) and _DATE_RE.match(toDate):
                body["toDate"] = toDate
    if sort in SearchSort:
        if sort == SearchSort.NEAREST:
            # Coordinates come ONLY from the app's client context — never from the model.
            if not ctx.has_location:
                return _error(ToolErrorCode.LOCATION_UNAVAILABLE,
                              "The app hasn't shared the user's location. Use another sort, or suggest the map.")
            body["lat"], body["lng"] = ctx.lat, ctx.lng
        body["sort"] = sort
    body_out, err = await _call("POST", "/customers/events/search", caller,
                                json_body={k: v for k, v in body.items() if v is not None}, retry=True)
    if err:
        return ToolResult(err)
    if body["search"] and _empty_page(body_out):
        # A named experience the model searched for badly came back empty while it was live, and the
        # model then told the user it wasn't on (2026-11-04 eval). Two causes, tried in turn: a guessed
        # date window ("how much is Trivia Night?" -> THIS_WEEKEND), and words the backend can't match
        # apart ("IFL Delhi vs Chennai" finds nothing; it matches the text as one piece, so "IFL" does).
        undated = {k: v for k, v in body.items() if v is not None and k not in ("dateWindow", "fromDate", "toDate")}
        word = ui.search_word(body["search"])
        retries = []
        if body.get("dateWindow"):
            retries.append((undated, "Nothing matched in that date window; these match the name on other dates."))
        if word and word != body["search"].lower():
            retries.append(({**undated, "search": word},
                            f"Nothing matched that exact text; these match '{word}'. Check which one they meant."))
        for retry_body, note in retries:
            retry_out, retry_err = await _call("POST", "/customers/events/search", caller, json_body=retry_body,
                                               retry=True)
            if not retry_err and not _empty_page(retry_out):
                return ui.present_event_page(retry_out, model_extra={"note": note})
    return ui.present_event_page(body_out)


def _empty_page(body: Any) -> bool:
    return not (body.get("data") if isinstance(body, dict) else None)


@tool("get_recommended_events",
      "Upcoming events picked for this user in a city — the app's RECOMMENDED shelf. The backend "
      "scores the city's live events against the tags of events the user has booked (recent bookings "
      "count double) and the interests they picked, and skips ones they already hold a ticket for. "
      "With no bookings or interests it returns the city's trending events instead. Use it when they "
      "ask for suggestions for themselves ('suggest something', 'what should I do?', 'anything for "
      "me?'). Shown as cards. A row with forYou suits them for that reason (an interest they picked, "
      "or something they went to); rows without it have no known link to them.",
      {"type": "object",
       "properties": {"citySlug": {"type": "string", "description": "Defaults to the app's city."}}},
      status="Finding experiences for you…")
async def get_recommended_events(caller: Caller, citySlug: str | None = None, *,
                                 ctx: ClientContext | None = None) -> ToolResult:
    safe_info(logger, "--Inside get_recommended_events method--")
    # The backend shortlists (tag profile, or trending with no history); the reasons it can give for a
    # card come from what the user picked and went to. All three reads run in parallel.
    (section, err), past, interests = await asyncio.gather(
        _home_section(caller, citySlug, ctx, HomeSection.RECOMMENDED), _past_experiences(caller),
        _interests(caller))
    if err:
        return err
    rows = dicts(section.get("events"))[: settings.search_max_size]
    reasons = ui.for_you(rows, past, interests)
    # With nothing to link, the model made a link up: "since you went to the Sunday Cricket League"
    # for a music show, and "you picked fitness" for a user with no interests (2026-11-04 eval). Told
    # "none of these is linked", it then read that out ("since you don't have any past bookings",
    # 2026-11-05), so the note says what to do, not what's missing.
    extra = None if reasons else {"note": "Recommend on the card alone. Don't mention their bookings, "
                                          "interests or history at all, not even to say there are none."}
    return ui.present_event_rows(rows, title="Picked for you", model_extra=extra, for_you=reasons)


async def _interests(caller: Caller) -> list[str]:
    """Names of the interests (event tags) the user picked. Best-effort, like _past_experiences."""
    body, err = await _call("GET", "/customers/me/interests", caller, retry=True)
    rows = dicts(body.get("interests")) if not err and isinstance(body, dict) else []
    return [r["name"] for r in rows if isinstance(r.get("name"), str)]


async def _past_experiences(caller: Caller) -> list[dict]:
    """Titles + dates of what the user went to. Best-effort: on any failure, recommend without it."""
    # Over-fetch: refunds and cancellations share the PAST list and are filtered out.
    params = {"filter": BookingFilter.PAST, "page": 0, "size": 3 * ui.MODEL_PAST_EXPERIENCES_MAX}
    body, err = await _call("GET", "/customers/me/events", caller, params=params, retry=False)
    return [] if err else ui.model_past_experiences(body)


async def _home_section(caller: Caller, citySlug: str | None, ctx: ClientContext | None,
                        name: HomeSection) -> tuple[dict, ToolResult | None]:
    """One block of GET /customers/mobile/home ({} when the backend left it out — an empty block is absent)."""
    ctx = ctx or ClientContext()
    city = (citySlug or "").strip().lower() or ctx.city_slug
    if not city:
        return {}, _error(ToolErrorCode.NEED_CITY, "Ask which city, or use the city the app shared.")
    params: dict[str, Any] = {"citySlug": city}
    if ctx.has_location:
        params["lat"], params["lng"] = ctx.lat, ctx.lng
    body, err = await _call("GET", "/customers/mobile/home", caller, params=params, retry=True)
    if err:
        return {}, ToolResult(err)
    sections = body.get("sections") if isinstance(body, dict) else None
    section = next((s for s in (sections or []) if isinstance(s, dict) and s.get("section") == name), None)
    return section or {}, None


@tool("get_event",
      "Full detail for one event by its slug: schedule slots (with ids for get_ticket_tiers), venue, "
      "host, and whether it is RSVP / invite-only / contest-only; for a course, its sessions ahead. Shown "
      "as a detail card. Never guess a slug: take it from a tool result, and call search_events first if "
      "you don't have one.",
      {"type": "object", "properties": {"slug": {"type": "string"}}, "required": ["slug"]},
      status="Loading the experience…")
async def get_event(caller: Caller, slug: str) -> ToolResult:
    safe_info(logger, "--Inside get_event method--")
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug):
        return _bad_slug("event")
    body, err = await _call("GET", f"/customers/events/slug/{slug}", caller, retry=True)
    if err and json_object(err).get("error_code") == ToolErrorCode.NOT_FOUND:
        return _error(ToolErrorCode.NOT_FOUND, "No experience has that slug. Search by its name with search_events "
                                               "before telling the user it doesn't exist.")
    return ToolResult(err) if err else ui.present_event_detail(body)


@tool("get_ticket_tiers",
      "Ticket tiers for one schedule slot of an event: price, free, availability, min/max per order, "
      "sold out, sales closed. Shown as tier rows.",
      {"type": "object",
       "properties": {"eventId": {"type": "string"}, "scheduleSlotId": {"type": "string"}},
       "required": ["eventId", "scheduleSlotId"]},
      status="Checking ticket availability…")
async def get_ticket_tiers(caller: Caller, eventId: str, scheduleSlotId: str) -> ToolResult:
    safe_info(logger, "--Inside get_ticket_tiers method--")
    if not is_valid_uuid(eventId):
        return _bad_id("eventId")
    if not is_valid_uuid(scheduleSlotId):
        return _bad_id("scheduleSlotId")
    body, err = await _call("GET", "/customers/events/ticket-tiers", caller,
                            params={"scheduleSlotId": scheduleSlotId}, retry=True)
    if err:
        return ToolResult(err)
    return ui.present_tiers(body, schedule_slot_id=scheduleSlotId, event_id=eventId)


@tool("get_suggested_events",
      "Events similar to a given event. Shown as cards.",
      {"type": "object", "properties": {"eventId": {"type": "string"}}, "required": ["eventId"]},
      status="Finding similar experiences…")
async def get_suggested_events(caller: Caller, eventId: str) -> ToolResult:
    safe_info(logger, "--Inside get_suggested_events method--")
    if not is_valid_uuid(eventId):
        return _bad_id("eventId")
    body, err = await _call("GET", "/customers/events/suggested-events", caller,
                            params={"eventId": eventId}, retry=True)
    if err:
        return ToolResult(err)
    rows = body.get("events") if isinstance(body, dict) else body
    return ui.present_event_rows((rows or [])[: settings.search_max_size], title="More like this")


@tool("upsert_cart",
      "Set the user's cart for an event: one schedule slot and the ticket tier quantities (replaces "
      "any previous cart for that event). Optional couponCode. The price breakdown is shown to the "
      "user as a cart card — don't restate amounts in text.",
      {"type": "object",
       "properties": {
           "eventId": {"type": "string"},
           "eventScheduleSlotId": {"type": "string"},
           "tickets": {"type": "array", "items": {
               "type": "object",
               "properties": {"tierId": {"type": "string"}, "quantity": {"type": "integer", "minimum": 1}},
               "required": ["tierId", "quantity"]}},
           "couponCode": {"type": "string"},
       },
       "required": ["eventId", "eventScheduleSlotId", "tickets"]},
      status="Updating your cart…")
async def upsert_cart(caller: Caller, eventId: str, eventScheduleSlotId: str,
                      tickets: list[dict], couponCode: str | None = None, *,
                      ctx: ClientContext | None = None) -> ToolResult:
    safe_info(logger, "--Inside upsert_cart method--")
    if not is_valid_uuid(eventId):
        return _bad_id("eventId")
    if not is_valid_uuid(eventScheduleSlotId):
        return _bad_id("eventScheduleSlotId")
    lines = []
    for t in (tickets if isinstance(tickets, list) else [])[:_MAX_CART_LINES]:
        if not isinstance(t, dict) or not is_valid_uuid(t.get("tierId")):
            return _bad_id("tierId")
        qty = t.get("quantity")
        if not is_int(qty) or not 1 <= qty <= _MAX_QUANTITY:
            return _error(ToolErrorCode.INVALID_ARGUMENTS, "Each ticket quantity must be a whole number of at least 1.")
        lines.append({"tierId": t["tierId"], "quantity": qty})
    if not lines:
        return _error(ToolErrorCode.INVALID_ARGUMENTS, "Pick at least one ticket tier and quantity.")
    body: dict[str, Any] = {"eventId": eventId, "eventScheduleSlotId": eventScheduleSlotId, "tickets": lines}
    if coupon := clean_text(couponCode, 64):
        body["couponCode"] = coupon
    out, err = await _call("PUT", "/customers/cart", caller, json_body=body, retry=True)  # full replace → idempotent
    return ToolResult(err) if err else ui.present_cart(out, with_total=bool(ctx and ctx.voice))


@tool("get_cart",
      "Get the user's existing cart for an event (to resume). Shown as a cart card.",
      {"type": "object", "properties": {"eventId": {"type": "string"}}, "required": ["eventId"]},
      status="Loading your cart…")
async def get_cart(caller: Caller, eventId: str, *, ctx: ClientContext | None = None) -> ToolResult:
    safe_info(logger, "--Inside get_cart method--")
    if not is_valid_uuid(eventId):
        return _bad_id("eventId")
    body, err = await _call("GET", "/customers/cart", caller, params={"eventId": eventId}, retry=True)
    return ToolResult(err) if err else ui.present_cart(body, with_total=bool(ctx and ctx.voice))


# ---- Executor-handled (no backend call): hand-offs to the app's own screens -----------------
register_special(
    "start_checkout",
    "Hand the user's current cart to the app's own checkout screen (RSVP form for RSVP events), "
    "where they review, apply coupons and pay. Only after upsert_cart AND the user's explicit 'yes' "
    "in their latest message. Takes no arguments — the cart comes from the session. This does NOT "
    "book anything; the app confirms the booking.",
    {"type": "object", "properties": {}},
    status="Opening checkout…",
    requires_confirmation=True,
)

register_special(
    "open_in_app",
    "Show a button that opens an app screen: an event page (slug or eventId), a club page (slug), "
    "a booking/ticket (bookingId), the user's tickets, the explore map, or Communitie's WhatsApp support "
    "chat (support: refunds, cancellations, booking problems, reaching a person).",
    {"type": "object",
     "properties": {
         "screen": {"type": "string",
                    "enum": ["event", "club", "booking", "tickets", "explore_map", "support"]},
         "slug": {"type": "string", "description": "Event or club slug."},
         "eventId": {"type": "string"},
         "bookingId": {"type": "string"},
     },
     "required": ["screen"]},
    status="Opening that for you…",
)


# ---- Bookings + clubs -----------------------------------------------------------------------

@tool("list_my_bookings",
      "The user's own tickets: UPCOMING (default), PAST or ALL. kind=COURSE lists only their courses, "
      "EVENT everything else; leave it out for both. A course stays UPCOMING until its last session. "
      "Shown as ticket cards.",
      {"type": "object",
       "properties": {"filter": {"type": "string", "enum": _values(BookingFilter)},
                      "kind": {"type": "string", "enum": _values(KindFilter)},
                      "page": {"type": "integer", "minimum": 0}}},
      status="Fetching your tickets…")
async def list_my_bookings(caller: Caller, filter: str = BookingFilter.UPCOMING, kind: str | None = None,  # noqa: A002 — backend param name
                           page: int = 0) -> ToolResult:
    safe_info(logger, "--Inside list_my_bookings method--")
    params: dict[str, Any] = {"filter": filter if filter in BookingFilter else BookingFilter.UPCOMING,
                              "page": max(0, int(page or 0)), "size": settings.search_max_size}
    if kind in KindFilter:  # anything else is a 400 (registration.kind.invalid): ask for both instead
        params["kind"] = kind
    body, err = await _call("GET", "/customers/me/events", caller, params=params, retry=True)
    return ToolResult(err) if err else ui.present_booking_page(body)


@tool("get_booking",
      "One of the user's bookings by its booking id (registrationId from list_my_bookings): date, "
      "venue, tickets, QR status. Shown as a mini receipt.",
      {"type": "object", "properties": {"bookingId": {"type": "string"}}, "required": ["bookingId"]},
      status="Fetching your booking…")
async def get_booking(caller: Caller, bookingId: str) -> ToolResult:
    safe_info(logger, "--Inside get_booking method--")
    booking_id = (bookingId or "").strip()
    if not _BOOKING_ID_RE.match(booking_id):
        return _bad_id("bookingId")
    body, err = await _call("GET", f"/customers/events/booking/{booking_id}", caller, retry=True)
    return ToolResult(err) if err else ui.present_booking(body)


@tool("search_clubs",
      "Find clubs in a city (cityId from list_active_cities), optionally by text. Shown as club cards.",
      {"type": "object",
       "properties": {"cityId": {"type": "string"}, "q": {"type": "string"},
                      "page": {"type": "integer", "minimum": 0}},
       "required": ["cityId"]},
      status="Finding clubs…")
async def search_clubs(caller: Caller, cityId: str, q: str | None = None, page: int = 0) -> ToolResult:
    safe_info(logger, "--Inside search_clubs method--")
    if not is_valid_uuid(cityId):
        return _bad_id("cityId")
    params: dict[str, Any] = {"cityId": cityId, "page": max(0, int(page or 0)), "size": settings.search_max_size}
    if query := clean_text(q, 100):
        params["q"] = query
    body, err = await _call("GET", "/customers/events/clubs/search", caller, params=params, retry=True)
    if err:
        return ToolResult(err)
    word = ui.search_word(params["q"]) if params.get("q") else None
    if word and word != params["q"].lower() and _empty_page(body):
        # Same one-piece text match as event search: "active fitness" found nothing and the model
        # told the user there were no clubs for active people (2026-11-04 eval).
        retry_body, retry_err = await _call("GET", "/customers/events/clubs/search", caller,
                                            params={**params, "q": word}, retry=True)
        if not retry_err and not _empty_page(retry_body):
            return ui.present_club_page(retry_body, note=f"Nothing matched that exact text; these match '{word}'.")
    return ui.present_club_page(body)


@tool("get_club",
      "One club's profile by slug: tagline, members, categories, captain. Shown as a club card.",
      {"type": "object", "properties": {"slug": {"type": "string"}}, "required": ["slug"]},
      status="Loading the club…")
async def get_club(caller: Caller, slug: str) -> ToolResult:
    safe_info(logger, "--Inside get_club method--")
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug):
        return _bad_slug("club")
    body, err = await _call("GET", f"/customers/events/clubs/slug/{slug}", caller, retry=True)
    return ToolResult(err) if err else ui.present_club(body)


# ---- Appended 2026-11-02 (backend #768 club events, #760 RSVP request read) — keep at the END ----



@tool("get_club_events",
      "A club's events by slug: UPCOMING (default; bookable) or PAST (what the club has run before). "
      "Use after get_club, or with clubSlug from get_event. Shown as cards.",
      {"type": "object",
       "properties": {"slug": {"type": "string"},
                      "timing": {"type": "string", "enum": _values(ClubEventsTiming)},
                      "page": {"type": "integer", "minimum": 0}},
       "required": ["slug"]},
      status="Loading the club's experiences…")
async def get_club_events(caller: Caller, slug: str, timing: str = ClubEventsTiming.UPCOMING,
                          page: int = 0) -> ToolResult:
    safe_info(logger, "--Inside get_club_events method--")
    slug = (slug or "").strip().lower()
    if not SLUG_RE.match(slug):
        return _bad_slug("club")
    params = {"timing": timing if timing in ClubEventsTiming else ClubEventsTiming.UPCOMING,
              "page": max(0, int(page or 0)), "size": settings.search_max_size}
    body, err = await _call("GET", f"/customers/events/clubs/slug/{slug}/events", caller,
                            params=params, retry=True)
    if err:
        return ToolResult(err)
    title = "Coming up" if params["timing"] == ClubEventsTiming.UPCOMING else "Past experiences"
    return ui.present_event_page(body, title=title)


@tool("get_my_rsvp_request",
      "The user's own request for an invite-only event (rsvpInviteOnly): whether they've asked, and "
      "its status — SUBMITTED (host reviewing), INVITED (approved; pay on the event page), PAID "
      "(booked), REJECTED or EXPIRED (they may request again). requested=false means no request yet. "
      "eventId is the experience's id from a tool result: with only its name, call search_events first.",
      {"type": "object", "properties": {"eventId": {"type": "string"}}, "required": ["eventId"]},
      status="Checking your request…")
async def get_my_rsvp_request(caller: Caller, eventId: str) -> ToolResult:
    safe_info(logger, "--Inside get_my_rsvp_request method--")
    if not is_valid_uuid(eventId):
        return _bad_id("eventId")
    body, err = await _call("GET", f"/customers/me/events/{eventId}/rsvp-submission", caller, retry=True)
    if err:
        # 404 (rsvp.submission.not.found) is the normal "hasn't requested yet" answer, not a failure.
        if json_object(err).get("error_code") == ToolErrorCode.NOT_FOUND:
            return ui.present_rsvp_request(None, event_id=eventId)
        return ToolResult(err)
    return ui.present_rsvp_request(body, event_id=eventId)


@tool("list_my_clubs",
      "The clubs the user has joined, most recently joined first, each with its next event. Joined "
      "members are notified when the club posts a new event. Shown as club cards.",
      {"type": "object", "properties": {"page": {"type": "integer", "minimum": 0}}},
      status="Fetching your clubs…")
async def list_my_clubs(caller: Caller, page: int = 0) -> ToolResult:
    safe_info(logger, "--Inside list_my_clubs method--")
    params = {"page": max(0, int(page or 0)), "size": settings.search_max_size}
    body, err = await _call("GET", "/customers/me/clubs", caller, params=params, retry=True)
    return ToolResult(err) if err else ui.present_club_page(body)


@tool("get_my_club_events",
      "Upcoming events from the clubs the user has joined, in one call: their 3 most recently joined "
      "clubs, up to 3 events each (clubName on every row). Empty when they've joined no club or none "
      "has anything coming up. For one specific club use get_club_events. Shown as cards.",
      {"type": "object",
       "properties": {"citySlug": {"type": "string", "description": "Defaults to the app's city."}}},
      status="Checking your clubs' experiences…")
async def get_my_club_events(caller: Caller, citySlug: str | None = None, *,
                             ctx: ClientContext | None = None) -> ToolResult:
    safe_info(logger, "--Inside get_my_club_events method--")
    section, err = await _home_section(caller, citySlug, ctx, HomeSection.PICKED_FOR_YOU)
    if err:
        return err
    # Groups are per club (clubId, clubName, events[]); flatten to one card list, de-duplicated by id.
    rows = list({e.get("id"): e for g in dicts(section.get("groups"))
                 for e in dicts(g.get("events"))}.values())
    return ui.present_event_rows(rows[: settings.search_max_size], title="From your clubs")
