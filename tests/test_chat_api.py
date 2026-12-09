"""POST /chat wire contract (docs/MOBILE_AGENT_DESIGN.md §3–§4) + session ownership. No network, no Redis.

A minimal app mounts only chat.router + the AuthError handler (no lifespan, so no Redis/backend
clients are opened). authenticate (as the require_caller dependency sees it), the rate limiter,
the feature-flag read, the session store and agent.run_turn are monkeypatched; what's under test is
the route: auth/429/403/503 envelopes, the `assistant_chat` gate, SSE frame mapping and order,
per-turn user_confirmed (D9), client_context pass-through, and that the session is saved after the turn.
"""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentic.agents.assistant.api import chat
from agentic.core.api import auth as api_auth
from agentic.core.auth import AuthError, Caller
from agentic.core.config import settings
from agentic.core.session import store as session_store

USER_ID = "11111111-2222-3333-4444-555555555555"
CALLER = Caller(user_id=USER_ID, access_token="tok", app_headers={"X-App-Platform": "android"})
HEADERS = {"Authorization": "Bearer tok", "X-App-Platform": "android"}


class Harness:
    """Records what the route handed to its collaborators."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.loaded: list[str] = []
        self.saved: list[str] = []
        self.run_turn_calls: list[dict] = []
        self.events: list[tuple[str, object]] = [("token", "hi"), ("done", None)]
        self.flag: bool | None = True  # what core.features answers for assistant_chat (None = unknown)
        self.flag_checks: list[tuple[str, str]] = []


@pytest.fixture
def h(monkeypatch) -> Harness:
    harness = Harness()

    async def fake_authenticate(headers):
        return CALLER

    async def fake_check(user_id):
        return True

    async def fake_is_enabled(caller, key):
        harness.flag_checks.append((caller.user_id, key))
        return harness.flag

    async def fake_load(session_id, user_id):
        harness.loaded.append(session_id)
        return harness.sessions.setdefault(session_id, session_store._new_session(session_id, user_id))

    async def fake_save(session_id, session):
        harness.saved.append(session_id)
        harness.sessions[session_id] = session

    async def fake_run_turn(session, client, caller, *, surface, client_context=None):
        harness.run_turn_calls.append(
            {"caller": caller, "surface": surface, "client_context": client_context,
             "user_confirmed": session["user_confirmed"], "last": session["messages"][-1]}
        )
        for event in harness.events:
            yield event

    monkeypatch.setattr(api_auth, "authenticate", fake_authenticate)
    monkeypatch.setattr(chat.ratelimit, "check", fake_check)
    monkeypatch.setattr(chat.access.features, "is_enabled", fake_is_enabled)
    monkeypatch.setattr(chat.session_store, "load_session", fake_load)
    monkeypatch.setattr(chat.session_store, "save_session", fake_save)
    monkeypatch.setattr(chat.agent, "run_turn", fake_run_turn)
    monkeypatch.setattr(chat.agent, "is_confirmation", lambda m: m.strip().lower() == "yes")
    return harness


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    api_auth.install_auth_error_handler(app)
    app.include_router(chat.router)
    return TestClient(app)


def _frames(resp) -> list[dict]:
    return [json.loads(line[len("data: "):]) for line in resp.text.splitlines() if line.startswith("data: ")]


def test_maps_every_event_kind_to_typed_frames_in_order(h, client):
    h.events = [
        ("tool_status", {"tool": "search_events", "text": "Searching experiences…"}),
        ("ui", {"component": "event_list", "data": {"events": [], "page": 0}}),
        ("token", "Saturday's packed."),
        ("some_future_kind", {"x": 1}),  # unknown → skipped, not an error
        ("error", "Something went wrong."),
        ("done", None),
    ]
    resp = client.post("/chat", json={"message": "anything fun?"}, headers=HEADERS)

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    frames = _frames(resp)
    session_id = frames[0]["session_id"]
    assert uuid.UUID(session_id)
    assert frames == [
        {"type": "session", "session_id": session_id},
        {"type": "status", "tool": "search_events", "text": "Searching experiences…"},
        {"type": "ui", "component": "event_list", "data": {"events": [], "page": 0}},
        {"type": "text_delta", "text": "Saturday's packed."},
        {"type": "error", "code": "turn_failed", "message": "Something went wrong."},
        {"type": "done"},
    ]
    assert all("type" in f for f in frames)
    assert h.saved == [session_id]  # finally: save_session ran


def test_passes_caller_surface_and_client_context(h, client):
    sid = str(uuid.uuid4())
    body = {"message": "hi", "session_id": sid,
            "client_context": {"citySlug": "hyderabad", "lat": 17.43, "lng": 78.41}}
    client.post("/chat", json=body, headers=HEADERS)

    call = h.run_turn_calls[0]
    assert call["caller"] is CALLER
    assert call["surface"] == "chat"
    assert call["client_context"] == {"citySlug": "hyderabad", "lat": 17.43, "lng": 78.41}  # Nones dropped
    assert call["last"] == {"role": "user", "content": "hi"}
    assert h.sessions[sid]["user_id"] == USER_ID
    assert "access_token" not in json.dumps(h.sessions[sid])  # token never persisted
    assert "tok" not in json.dumps(h.sessions[sid])


def test_empty_or_missing_client_context_is_none(h, client):
    client.post("/chat", json={"message": "hi"}, headers=HEADERS)
    client.post("/chat", json={"message": "hi", "client_context": {}}, headers=HEADERS)
    assert [c["client_context"] for c in h.run_turn_calls] == [None, None]


def test_user_confirmed_is_per_turn_not_sticky(h, client):
    sid = str(uuid.uuid4())
    for message in ("book it", "yes", "what about sunday?"):
        client.post("/chat", json={"message": message, "session_id": sid}, headers=HEADERS)
        if message == "book it":  # the fake agent writes no reply: this one offers checkout
            h.sessions[sid]["messages"].append({"role": "assistant", "content": "Shall I take you to checkout?"})
    assert [c["user_confirmed"] for c in h.run_turn_calls] == [False, True, False]
    assert len(h.sessions[sid]["messages"]) == 4


@pytest.mark.parametrize(
    "error",
    [AuthError(401, "login_required", "Please sign in to chat with Mitra."),
     AuthError(401, "token_expired", "Your session expired. Please try again."),
     AuthError(403, "app_only", "Mitra is available in the Communitie app.")],
)
def test_auth_error_envelope(h, client, monkeypatch, error):
    async def reject(headers):
        raise error

    monkeypatch.setattr(api_auth, "authenticate", reject)
    resp = client.post("/chat", json={"message": "hi"})
    assert resp.status_code == error.status
    assert resp.json() == {"error_code": error.code, "message": error.message}
    assert h.run_turn_calls == []


def test_auth_runs_before_body_validation(h, client, monkeypatch):
    # An anonymous caller gets 401, not a 422 describing the request schema.
    async def reject(headers):
        raise AuthError(401, "login_required", "Please sign in to chat with Mitra.")

    monkeypatch.setattr(api_auth, "authenticate", reject)
    resp = client.post("/chat", json={"message": ""})
    assert resp.status_code == 401
    assert resp.json()["error_code"] == "login_required"


def test_rate_limited_is_429_keyed_by_user_id(h, client, monkeypatch):
    seen: list[str] = []

    async def deny(user_id):
        seen.append(user_id)
        return False

    monkeypatch.setattr(chat.ratelimit, "check", deny)
    resp = client.post("/chat", json={"message": "hi"}, headers=HEADERS)
    assert resp.status_code == 429
    assert resp.json()["error_code"] == "rate_limited"
    assert seen == [USER_ID]
    assert h.run_turn_calls == []
    assert h.flag_checks == []  # the limit comes first, so a flood can't turn into backend reads


# ---- the assistant_chat gate (api/access.py; Backend-Service FEATURE_FLAGS_DESIGN.md §8) -------

def test_flag_off_is_403_assistant_disabled_before_any_work(h, client):
    h.flag = False
    resp = client.post("/chat", json={"message": "hi"}, headers=HEADERS)

    assert resp.status_code == 403
    assert resp.json() == {"error_code": "assistant_disabled",
                           "message": f"{settings.persona_name} isn't available for you right now."}
    assert h.flag_checks == [(USER_ID, "assistant_chat")]
    assert h.loaded == [] and h.run_turn_calls == [] and h.saved == []  # no session, no model call


def test_flag_unknown_is_503_not_a_refusal(h, client):
    # The backend couldn't answer and nothing recent is cached: "try again", never "you lost access".
    h.flag = None
    resp = client.post("/chat", json={"message": "hi"}, headers=HEADERS)

    assert resp.status_code == 503
    assert resp.json()["error_code"] == "service_unavailable"
    assert h.loaded == [] and h.run_turn_calls == []


def test_every_message_is_checked(h, client):
    # Turning the flag off reaches a chat that is already open (core.features caches it per user).
    sid = str(uuid.uuid4())
    client.post("/chat", json={"message": "hi", "session_id": sid}, headers=HEADERS)
    h.flag = False
    resp = client.post("/chat", json={"message": "still there?", "session_id": sid}, headers=HEADERS)

    assert resp.status_code == 403
    assert h.flag_checks == [(USER_ID, "assistant_chat")] * 2
    assert len(h.run_turn_calls) == 1


def test_redis_down_on_load_is_503(h, client, monkeypatch):
    async def boom(session_id, user_id):
        raise ConnectionError("redis down")

    monkeypatch.setattr(chat.session_store, "load_session", boom)
    resp = client.post("/chat", json={"message": "hi"}, headers=HEADERS)
    assert resp.status_code == 503
    assert resp.json()["error_code"] == "service_unavailable"


def test_save_failure_does_not_break_the_stream(h, client, monkeypatch):
    async def boom(session_id, session):
        raise ConnectionError("redis down")

    monkeypatch.setattr(chat.session_store, "save_session", boom)
    resp = client.post("/chat", json={"message": "hi"}, headers=HEADERS)
    assert resp.status_code == 200
    assert _frames(resp)[-1] == {"type": "done"}


@pytest.mark.parametrize(
    "body",
    [{"message": ""},
     {"message": "x" * 4001},
     {"message": "hi", "client_context": {"citySlug": "Hyderabad"}},
     {"message": "hi", "client_context": {"citySlug": "-bad"}},
     {"message": "hi", "client_context": {"lat": 91}},
     {"message": "hi", "client_context": {"lng": -181}},
     {"message": "hi", "client_context": {"timezone": "x" * 65}}],
)
def test_request_validation_is_422(h, client, body):
    assert client.post("/chat", json=body, headers=HEADERS).status_code == 422


def test_non_uuid_session_id_is_400(h, client):
    resp = client.post("/chat", json={"message": "hi", "session_id": "chat:session:other"}, headers=HEADERS)
    assert resp.status_code == 400
    assert resp.json()["error_code"] == "invalid_session_id"


def test_contact_route_is_gone(client):
    assert client.post("/contact", json={}).status_code == 404


# ---- store.load_session ownership (real function, fake Redis pool) ----------------------------

class _FakePool:
    def __init__(self, data: dict[str, str]) -> None:
        self.data = data

    async def get(self, key: str) -> str | None:
        return self.data.get(key)


@pytest.mark.parametrize(
    "stored",
    [{"session_id": "s", "user_id": "someone-else", "cart_id": "c1", "messages": [{"role": "user", "content": "x"}]},
     {"session_id": "s", "guest_id": "legacy-guest", "name": "A", "email": "a@b.c", "phone": "+91",
      "cart_id": "c1", "messages": [{"role": "user", "content": "x"}]},
     "not json{"],
)
async def test_load_session_never_returns_another_owners_data(monkeypatch, stored):
    raw = stored if isinstance(stored, str) else json.dumps(stored)
    monkeypatch.setattr(session_store, "_pool", _FakePool({"chat:session:s": raw}))

    session = await session_store.load_session("s", USER_ID)

    assert session == session_store._new_session("s", USER_ID)
    assert session["messages"] == [] and session["cart_id"] is None
    assert not {"guest_id", "name", "email", "phone"} & session.keys()


async def test_load_session_returns_own_session(monkeypatch):
    own = {**session_store._new_session("s", USER_ID), "cart_id": "c1"}
    monkeypatch.setattr(session_store, "_pool", _FakePool({"chat:session:s": json.dumps(own)}))
    assert await session_store.load_session("s", USER_ID) == own
