"""Backend tool handlers (agents/assistant/roles/customer/tools/backend.py) with `_call` faked — no network.

Pinned here: the route + params each newer tool sends, the home-section picking shared by
get_recommended_events / get_my_club_events, and that a 404 on the RSVP-request read means
"hasn't requested" rather than an error.
"""
from __future__ import annotations

import json

import pytest

from agentic.agents.assistant.roles.customer.tools import backend
from agentic.core.auth import Caller
from agentic.core.utils import tool_error

CALLER = Caller(user_id="u-1", access_token="tok", app_headers={"X-App-Platform": "android"})
CTX = backend.ClientContext(city_slug="hyderabad")
EVENT_ID = "0b8f6a52-6a3e-4f0a-9d7c-1f2e3d4c5b6a"


def _row(event_id: str, title: str) -> dict:
    return {"id": event_id, "slug": title.lower().replace(" ", "-"), "title": title, "timeSlots": []}


class Calls(list):
    """Every (method, path, params) the handler sent; `responses[path]` is what _call returns."""

    def __init__(self) -> None:
        super().__init__()
        self.responses: dict[str, tuple] = {}


@pytest.fixture
def calls(monkeypatch) -> Calls:
    recorder = Calls()

    async def fake_call(method, path, caller, *, json_body=None, params=None, retry=False):
        recorder.append((method, path, params))
        return recorder.responses.get(path, ({}, None))

    monkeypatch.setattr(backend, "_call", fake_call)
    return recorder


async def test_recommended_reads_only_the_recommended_block(calls):
    calls.responses["/customers/mobile/home"] = ({"sections": [
        {"section": "NEARBY", "events": [_row("n-1", "Nearby Walk")]},
        {"section": "RECOMMENDED", "events": [_row("r-1", "Sunrise Trek")]},
    ]}, None)
    result = await backend.get_recommended_events(CALLER, ctx=CTX)
    assert ("GET", "/customers/mobile/home", {"citySlug": "hyderabad"}) in calls
    assert [e["id"] for e in json.loads(result.text)["events"]] == ["r-1"]
    assert result.ui[0]["data"]["title"] == "Picked for you"


async def test_recommended_says_why_a_card_suits_them_for_the_model_only(calls):
    calls.responses["/customers/mobile/home"] = ({"sections": [
        {"section": "RECOMMENDED", "events": [_row("r-1", "Sunrise Cycling"), _row("r-2", "Pottery Morning"),
                                              {**_row("r-3", "Rooftop Boardgames"), "tags": ["Social Mixer"]},
                                              _row("r-4", "Salsa Basics")]}]}, None)
    calls.responses["/customers/me/interests"] = ({"interests": [{"name": "Social Mixer", "slug": "social-mixer"}]},
                                                  None)
    calls.responses["/customers/me/events"] = ({"data": [
        {"eventTitle": "Cricket League", "slotDate": "2026-08-01", "status": "CONFIRMED", "eventStatus": "COMPLETED"},
        {"eventTitle": "Night Cycling", "slotDate": "2026-09-01", "status": "CONFIRMED", "eventStatus": "COMPLETED"},
        {"eventTitle": "Pottery Basics", "slotDate": "2026-10-12", "status": "CONFIRMED", "eventStatus": "COMPLETED"},
        {"eventTitle": "Refunded Gig", "slotDate": "2026-10-20", "status": "REFUNDED", "eventStatus": "COMPLETED"},
        {"eventTitle": "Rained Out", "slotDate": "2026-10-25", "status": "CONFIRMED", "eventStatus": "CANCELLED"},
    ]}, None)
    result = await backend.get_recommended_events(CALLER, ctx=CTX)
    assert ("GET", "/customers/me/events", {"filter": "PAST", "page": 0, "size": 15}) in calls
    reasons = {e["id"]: e.get("forYou") for e in json.loads(result.text)["events"]}
    assert reasons == {
        "r-1": "like Night Cycling, which they went to",
        "r-2": "like Pottery Basics, which they went to",
        "r-3": "matches an interest they picked: Social Mixer",
        "r-4": None,  # nothing they picked or went to: no reason, rather than an invented one
    }
    # Refunds, cancellations and unrelated history ("Cricket League") never become a reason.
    assert "Refunded" not in result.text and "Cricket" not in result.text
    assert "forYou" not in json.dumps(result.ui)  # model-only context, never a card
    assert "note" not in json.loads(result.text)  # some picks link to them


async def test_recommended_still_works_when_history_read_fails(calls):
    calls.responses["/customers/mobile/home"] = ({"sections": [
        {"section": "RECOMMENDED", "events": [_row("r-1", "Sunrise Trek")]}]}, None)
    calls.responses["/customers/me/events"] = (None, tool_error("backend_unavailable", "busy"))
    calls.responses["/customers/me/interests"] = (None, tool_error("backend_unavailable", "busy"))
    model = json.loads((await backend.get_recommended_events(CALLER, ctx=CTX)).text)
    assert "forYou" not in model["events"][0] and model["shownToUser"] == 1
    # Nothing links to them, and the model is told so; left to itself it invented a link.
    assert "Recommend on the card alone" in model["note"]


async def test_my_club_events_flattens_groups_and_dedupes(calls):
    calls.responses["/customers/mobile/home"] = ({"sections": [{"section": "PICKED_FOR_YOU", "groups": [
        {"clubId": "c-1", "clubName": "Trail Club", "events": [_row("e-1", "Trek"), _row("e-2", "Hike")]},
        {"clubId": "c-2", "clubName": "Run Club", "events": [_row("e-2", "Hike"), _row("e-3", "5K")]},
    ]}]}, None)
    result = await backend.get_my_club_events(CALLER, ctx=CTX)
    assert [e["id"] for e in json.loads(result.text)["events"]] == ["e-1", "e-2", "e-3"]
    assert result.ui[0]["data"]["title"] == "From your clubs"


async def test_my_club_events_without_the_block_is_empty_and_cardless(calls):
    calls.responses["/customers/mobile/home"] = ({"sections": []}, None)
    result = await backend.get_my_club_events(CALLER, ctx=CTX)
    assert json.loads(result.text)["shownToUser"] == 0 and result.ui == ()


async def test_home_tools_need_a_city(calls):
    result = await backend.get_my_club_events(CALLER, ctx=backend.ClientContext())
    assert json.loads(result.text)["error_code"] == "need_city" and calls == []


async def test_club_events_route_and_timing(calls):
    await backend.get_club_events(CALLER, "trail-club", timing="PAST")
    await backend.get_club_events(CALLER, "trail-club", timing="ALL")  # not offered → UPCOMING
    assert [c[1] for c in calls] == ["/customers/events/clubs/slug/trail-club/events"] * 2
    assert [c[2]["timing"] for c in calls] == ["PAST", "UPCOMING"]
    bad = await backend.get_club_events(CALLER, "../admin")
    assert json.loads(bad.text)["error_code"] == "invalid_arguments" and len(calls) == 2


async def test_list_my_clubs_route(calls):
    calls.responses["/customers/me/clubs"] = ({"data": [{"id": "c-1", "name": "Trail Club", "slug": "trail-club"}],
                                               "hasNext": False}, None)
    result = await backend.list_my_clubs(CALLER)
    assert calls[0][1] == "/customers/me/clubs"
    assert result.ui[0]["component"] == "club_list"


async def test_search_can_ask_for_courses_alone(monkeypatch):
    sent: list[dict] = []

    async def fake_call(method, path, caller, *, json_body=None, params=None, retry=False):
        sent.append(json_body)
        return {"data": [], "page": 0, "hasNext": False, "totalElements": 0}, None

    monkeypatch.setattr(backend, "_call", fake_call)
    await backend.search_events(CALLER, "hyderabad", ctx=CTX, kind="COURSE")
    await backend.search_events(CALLER, "hyderabad", ctx=CTX, kind="course")  # not a value: both kinds
    await backend.search_events(CALLER, "hyderabad", ctx=CTX)
    # Backend-Service #867's list; a backend without it ignores the field.
    assert [body.get("eventKinds") for body in sent] == [["COURSE"], None, None]


async def test_my_bookings_can_ask_for_courses_alone(calls):
    await backend.list_my_bookings(CALLER, kind="COURSE")
    await backend.list_my_bookings(CALLER, filter="PAST", kind="EVENT")
    # Any other value is the backend's 400 (registration.kind.invalid): both kinds are listed instead.
    await backend.list_my_bookings(CALLER, kind="course")
    await backend.list_my_bookings(CALLER)
    assert [c[1] for c in calls] == ["/customers/me/events"] * 4
    assert [(c[2]["filter"], c[2].get("kind")) for c in calls] == [
        ("UPCOMING", "COURSE"), ("PAST", "EVENT"), ("UPCOMING", None), ("UPCOMING", None)]


async def test_rsvp_request_404_means_not_requested(calls):
    path = f"/customers/me/events/{EVENT_ID}/rsvp-submission"
    calls.responses[path] = (None, tool_error("not_found", "We could not find this RSVP submission."))
    result = await backend.get_my_rsvp_request(CALLER, EVENT_ID)
    assert json.loads(result.text) == {"eventId": EVENT_ID, "requested": False}


async def test_rsvp_request_other_errors_pass_through(calls):
    path = f"/customers/me/events/{EVENT_ID}/rsvp-submission"
    calls.responses[path] = (None, tool_error("backend_unavailable", "busy"))
    result = await backend.get_my_rsvp_request(CALLER, EVENT_ID)
    assert json.loads(result.text)["error_code"] == "backend_unavailable"
    bad = await backend.get_my_rsvp_request(CALLER, "not-a-uuid")
    assert json.loads(bad.text)["error_code"] == "invalid_arguments"


# ---- _call: retries and the 4xx envelope (real httpx, MockTransport — no network) -----------

@pytest.fixture
def backend_http(monkeypatch):
    """Scripted backend: each request pops the next response or exception from `script`."""
    import httpx

    script: list = []
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(backend, "_client", httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                              base_url="http://backend"))
    monkeypatch.setattr(backend, "_RETRY_DELAY_S", (0, 0))
    return script, seen


def _code(err: str | None) -> str | None:
    return json.loads(err)["error_code"] if err else None


@pytest.mark.parametrize("first_failure", [
    "503", "502", "504", "connect_error", "dropped_connection"])
async def test_transient_failures_are_retried_once(backend_http, first_failure):
    import httpx

    script, seen = backend_http
    failures = {"503": httpx.Response(503), "502": httpx.Response(502), "504": httpx.Response(504),
                "connect_error": httpx.ConnectError("refused"),
                "dropped_connection": httpx.RemoteProtocolError("Server disconnected")}
    script[:] = [failures[first_failure], httpx.Response(200, json={"id": "e1"})]
    body, err = await backend._call("GET", "/customers/events/slug/x", CALLER, retry=True)
    assert (body, err) == ({"id": "e1"}, None) and len(seen) == 2


@pytest.mark.parametrize("failure", ["500", "read_timeout"])
async def test_a_backend_failure_or_slow_backend_is_not_retried(backend_http, failure):
    import httpx

    script, seen = backend_http
    script[:] = [httpx.Response(500) if failure == "500" else httpx.ReadTimeout("slow")]
    body, err = await backend._call("GET", "/customers/cart", CALLER, retry=True)
    assert body is None and _code(err) == "backend_unavailable" and len(seen) == 1


async def test_no_retry_without_the_flag_and_at_most_one_with_it(backend_http):
    import httpx

    script, seen = backend_http
    script[:] = [httpx.Response(503)]
    assert _code((await backend._call("POST", "/x", CALLER))[1]) == "backend_unavailable"
    script[:] = [httpx.Response(503), httpx.Response(503)]
    assert _code((await backend._call("GET", "/x", CALLER, retry=True))[1]) == "backend_unavailable"
    assert len(seen) == 3  # 1 + 2


async def test_a_4xx_is_the_answer_with_the_backends_code(backend_http):
    import httpx

    script, seen = backend_http
    script[:] = [httpx.Response(400, json={"statusCode": "400.156", "message": "Contest only."}),
                 httpx.Response(401, json={"message": "Jwt expired"})]
    _, err = await backend._call("PUT", "/customers/cart", CALLER, retry=True)
    assert json.loads(err) == {"error_code": "backend_rejected", "message": "Contest only.",
                               "backend_code": "400.156"}
    _, err = await backend._call("GET", "/customers/cart", CALLER, retry=True)
    assert _code(err) == "auth_expired" and "Jwt" not in err  # never relayed: the app renews silently
    assert len(seen) == 2  # neither retried


async def test_named_search_looks_past_a_guessed_date_window_once(monkeypatch):
    bodies = []

    async def fake_call(method, path, caller, *, json_body=None, params=None, retry=False):
        bodies.append(json_body)
        rows = [] if "dateWindow" in json_body else [_row("e-1", "Trivia Night")]
        return {"data": rows, "page": 0, "hasNext": False, "totalElements": len(rows)}, None

    monkeypatch.setattr(backend, "_call", fake_call)
    result = await backend.search_events(CALLER, "hyderabad", ctx=CTX, search="trivia", dateWindow="THIS_WEEKEND")
    model = json.loads(result.text)
    assert [b.get("dateWindow") for b in bodies] == ["THIS_WEEKEND", None]
    assert model["events"][0]["title"] == "Trivia Night" and "other dates" in model["note"]

    # No name, no second look: "nothing this weekend" is the answer.
    bodies.clear()
    await backend.search_events(CALLER, "hyderabad", ctx=CTX, dateWindow="THIS_WEEKEND")
    assert len(bodies) == 1


async def test_club_search_retries_with_its_most_distinctive_word(monkeypatch):
    queries = []

    async def fake_call(method, path, caller, *, json_body=None, params=None, retry=False):
        queries.append(params["q"])
        club = {"id": "c-1", "name": "Fitness Collective", "slug": "fitness-collective"}
        rows = [club] if params["q"] == "fitness" else []
        return {"data": rows, "hasNext": False}, None

    monkeypatch.setattr(backend, "_call", fake_call)
    model = json.loads((await backend.search_clubs(CALLER, "11111111-2222-4333-8444-555555555555",
                                                   q="active fitness")).text)
    assert queries == ["active fitness", "fitness"]
    assert model["shownToUser"] == 1 and "'fitness'" in model["note"]


async def test_named_search_retries_with_its_most_distinctive_word(monkeypatch):
    bodies = []

    async def fake_call(method, path, caller, *, json_body=None, params=None, retry=False):
        bodies.append(json_body)
        # Like the backend: one contiguous piece of the title matches, scattered words don't.
        title = "IFL by APFC: Delhi vs Chennai"
        rows = [_row("e-1", title)] if json_body["search"].lower() in title.lower() else []
        return {"data": rows, "page": 0, "hasNext": False, "totalElements": len(rows)}, None

    monkeypatch.setattr(backend, "_call", fake_call)
    model = json.loads((await backend.search_events(CALLER, "hyderabad", ctx=CTX, search="IFL Delhi vs Chennai")).text)
    assert [b["search"] for b in bodies] == ["IFL Delhi vs Chennai", "chennai"]
    assert model["shownToUser"] == 1 and "'chennai'" in model["note"]

    # A single word that found nothing isn't tried again.
    bodies.clear()
    await backend.search_events(CALLER, "hyderabad", ctx=CTX, search="salsa")
    assert len(bodies) == 1

