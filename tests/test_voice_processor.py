"""Voice surface: AgentProcessor event mapping + barge-in contract, and /voice/offer gating. No network.

AgentProcessor is driven directly (no running pipeline): push_frame is replaced with a recorder,
agent.run_turn with a scripted fake and the session store's save with a no-op. The /voice/offer
tests stop before any WebRTC work — what's under test is auth, session_id and pc_id gating.
"""
from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.processors.frameworks.rtvi.frames import RTVIClientMessageFrame, RTVIServerMessageFrame

from agentic.agents.assistant import agent
from agentic.agents.assistant.api import voice
from agentic.agents.assistant.voice import agent_processor as ap_mod
from agentic.agents.assistant.voice.agent_processor import AgentProcessor, close_dangling_tool_calls
from agentic.core.auth import AuthError, Caller
from agentic.core.config import settings
from agentic.core.session import store as session_store

CALLER = Caller(user_id="11111111-2222-3333-4444-555555555555", access_token="tok")


def _processor(monkeypatch, events, *, hang: bool = False):
    calls: list[dict] = []

    async def fake_run_turn(session, client, caller, **kwargs):
        calls.append({"caller": caller, **kwargs})
        for ev in events:
            yield ev
        if hang:
            await asyncio.Event().wait()  # stand-in for a model/tool call the barge-in cancels

    async def fake_save(session_id, session):
        return None

    monkeypatch.setattr(agent, "run_turn", fake_run_turn)
    monkeypatch.setattr(ap_mod.session_store, "save_session", fake_save)

    proc = AgentProcessor(
        client=None,
        session=session_store._new_session("s1", CALLER.user_id),
        session_id="s1",
        caller=CALLER,
        client_context={"citySlug": "hyderabad"},
    )
    pushed: list = []

    async def record(frame, direction=None):
        pushed.append(frame)

    proc.push_frame = record  # type: ignore[method-assign]
    return proc, pushed, calls


def _messages(pushed) -> list[dict]:
    return [f.data for f in pushed if isinstance(f, RTVIServerMessageFrame)]


async def test_maps_run_turn_events_to_sse_shapes(monkeypatch):
    events = [
        ("tool_status", {"tool": "search_events", "text": "Searching experiences…"}),
        ("ui", {"component": "event_list", "data": {"events": []}}),
        ("token", "Saturday's packed."),
        ("done", None),
    ]
    proc, pushed, calls = _processor(monkeypatch, events)

    await proc._run_turn("anything fun this weekend")

    assert _messages(pushed) == [
        {"type": "transcript", "text": "anything fun this weekend", "final": True},
        {"type": "state", "value": "thinking"},
        {"type": "status", "tool": "search_events", "text": "Searching experiences…"},
        {"type": "ui", "component": "event_list", "data": {"events": []}},
        {"type": "state", "value": "speaking"},
        {"type": "text_delta", "text": "Saturday's packed."},
        {"type": "done"},
        {"type": "state", "value": "listening"},
    ]
    tts_frames = [f for f in pushed if not isinstance(f, RTVIServerMessageFrame)]
    assert [type(f) for f in tts_frames] == [LLMFullResponseStartFrame, LLMTextFrame, LLMFullResponseEndFrame]
    assert calls == [
        {
            "caller": CALLER,
            "surface": "voice",
            "model": settings.voice_llm_model,
            "client_context": {"citySlug": "hyderabad"},
            "trace_parent": None,  # tracing off: no pipecat turn span to nest under
        }
    ]


async def test_error_event_closes_response_and_uses_turn_failed(monkeypatch):
    proc, pushed, _ = _processor(monkeypatch, [("error", "Something went wrong. Please try again.")])

    await proc._run_turn("hello")

    assert {"type": "error", "code": "turn_failed", "message": "Something went wrong. Please try again."} in _messages(
        pushed
    )
    assert isinstance([f for f in pushed if not isinstance(f, RTVIServerMessageFrame)][-1], LLMFullResponseEndFrame)


async def test_user_confirmed_is_per_turn(monkeypatch):
    proc, _, _ = _processor(monkeypatch, [("done", None)])
    proc.session["messages"].append({"role": "assistant", "content": "Shall I take you to checkout?"})

    await proc._run_turn("yes book it")
    assert proc.session["user_confirmed"] is True
    await proc._run_turn("what time does it start")
    assert proc.session["user_confirmed"] is False


async def test_barge_in_records_partial_reply(monkeypatch):
    proc, _, _ = _processor(monkeypatch, [("token", "The sunrise trek"), ("token", " is my pick")], hang=True)

    task = asyncio.create_task(proc._run_turn("suggest something"))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert proc.session["messages"][-1] == {
        "role": "assistant",
        "content": "The sunrise trek is my pick … [interrupted by user]",
    }
    assert (proc.turns, proc.interrupted_turns) == (1, 1)


async def test_turn_span_nests_under_pipecats_turn_and_turns_are_counted(monkeypatch):
    proc, _, calls = _processor(monkeypatch, [("done", None)])
    turn_ctx = object()  # stand-in for the Context pipecat's TracingContext hands out
    proc._tracing_context = SimpleNamespace(get_turn_context=lambda: turn_ctx)

    await proc._run_turn("hello")
    await proc._run_turn("and tomorrow?")

    assert [c["trace_parent"] for c in calls] == [turn_ctx, turn_ctx]
    assert (proc.turns, proc.interrupted_turns) == (2, 0)


def test_close_dangling_tool_calls_stubs_only_unanswered():
    session = {
        "messages": [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [{"id": "a", "type": "function"}, {"id": "b", "type": "function"}],
            },
            {"role": "tool", "tool_call_id": "a", "content": "{}"},
        ]
    }
    close_dangling_tool_calls(session)

    tool_ids = [m["tool_call_id"] for m in session["messages"] if m["role"] == "tool"]
    assert tool_ids == ["a", "b"]
    assert "interrupted" in session["messages"][-1]["content"]


# --- /voice/offer gating -------------------------------------------------------------------------

OFFER = {"sdp": "v=0", "type": "offer"}


@pytest.fixture
def client(monkeypatch):
    # Settings is frozen; swap the voice module's reference for an enabled copy.
    monkeypatch.setattr(voice, "settings", dataclasses.replace(settings, voice_enabled=True))

    async def ok_auth(view):
        return CALLER

    async def allow(user_id):
        return True

    async def flag_on(caller, key):
        return True

    monkeypatch.setattr(voice, "authenticate", ok_auth)
    monkeypatch.setattr(voice.ratelimit, "check", allow)
    monkeypatch.setattr(voice.access.features, "is_enabled", flag_on)
    app = FastAPI()
    app.include_router(voice.router)
    return TestClient(app)


def test_offer_auth_error_envelope(client, monkeypatch):
    async def reject(view):
        raise AuthError(401, "token_expired", "Your session expired. Please try again.")

    monkeypatch.setattr(voice, "authenticate", reject)
    r = client.post("/voice/offer", json={**OFFER, "requestData": {"access_token": "x"}})
    assert r.status_code == 401
    assert r.json() == {"error_code": "token_expired", "message": "Your session expired. Please try again."}


def test_offer_auth_reads_request_data(client, monkeypatch):
    seen: dict = {}

    async def capture(view):
        seen.update(view)
        raise AuthError(403, "app_only", "x")

    monkeypatch.setattr(voice, "authenticate", capture)
    client.post("/voice/offer", json={**OFFER, "requestData": {"access_token": "t", "X-App-Platform": "ios"}})
    assert seen["access_token"] == "t" and seen["X-App-Platform"] == "ios"


@pytest.mark.parametrize(("flag", "status", "code"),
                         [(False, 403, "assistant_disabled"), (None, 503, "service_unavailable")],
                         ids=["off", "unknown"])
def test_offer_is_refused_when_assistant_chat_is_off_or_unknown(client, monkeypatch, flag, status, code):
    checked: list[str] = []
    loaded: list[str] = []

    async def flag_state(caller, key):
        checked.append(key)
        return flag

    async def load(session_id, user_id):
        loaded.append(session_id)
        return session_store._new_session(session_id, user_id)

    monkeypatch.setattr(voice.access.features, "is_enabled", flag_state)
    monkeypatch.setattr(voice.session_store, "load_session", load)
    r = client.post("/voice/offer", json={**OFFER, "requestData": {"access_token": "t"}})

    assert r.status_code == status
    assert r.json()["error_code"] == code
    assert checked == ["assistant_chat"]
    assert loaded == []  # refused before the session loads or any WebRTC work


def test_offer_rejects_non_uuid_session_id(client):
    r = client.post("/voice/offer", json={**OFFER, "requestData": {"session_id": "chat:session:x"}})
    assert r.status_code == 400
    assert r.json()["error_code"] == "invalid_session_id"


def test_offer_refuses_unknown_or_foreign_pc_id(client, monkeypatch):
    r = client.post("/voice/offer", json={**OFFER, "pc_id": "SmallWebRTCConnection#0-unknown"})
    assert r.status_code == 404

    monkeypatch.setitem(voice._call_owners, "pc-other", "someone-else")
    r = client.post("/voice/offer", json={**OFFER, "pc_id": "pc-other"})
    assert r.status_code == 404


def test_ice_patch_rejects_unknown_pc_id(client):
    r = client.patch("/voice/offer", json={"pc_id": "nope", "candidates": []})
    assert r.status_code == 404
    assert r.json()["error_code"] == "call_not_found"


# --- in-call token refresh (design §3.1) ---------------------------------------------------------

def _fresh_caller(user_id: str = CALLER.user_id, seconds: int = 3600) -> Caller:
    import time
    return Caller(user_id=user_id, access_token=f"tok-{user_id[:4]}-{seconds}",
                  app_headers={"X-App-Platform": "android"}, expires_at=int(time.time()) + seconds)


def _server_messages(pushed) -> list[dict]:
    return [f.data for f in pushed if isinstance(f, RTVIServerMessageFrame)]


async def test_refreshed_token_from_the_app_is_swapped_in(monkeypatch):
    proc, _, calls = _processor(monkeypatch, [("done", None)])
    new = _fresh_caller()
    seen: list[dict] = []

    async def fake_auth(headers):
        seen.append(headers)
        return new

    monkeypatch.setattr(ap_mod, "authenticate", fake_auth)
    await proc.process_frame(RTVIClientMessageFrame(msg_id="m1", type="auth", data={"access_token": "new-tok"}),
                             FrameDirection.DOWNSTREAM)
    assert proc.caller is new
    assert seen[0]["Authorization"] == "Bearer new-tok"
    await proc._run_turn("hello")
    assert calls[0]["caller"] is new  # the next backend calls carry the new token


async def test_refresh_for_another_user_or_a_bad_token_is_ignored(monkeypatch):
    proc, _, _ = _processor(monkeypatch, [])

    async def other_user(headers):
        return _fresh_caller(user_id="99999999-0000-0000-0000-000000000000")

    monkeypatch.setattr(ap_mod, "authenticate", other_user)
    await proc._accept_token({"access_token": "someone-else"})
    assert proc.caller is CALLER

    async def reject(headers):
        raise AuthError(401, "invalid_token", "x")

    monkeypatch.setattr(ap_mod, "authenticate", reject)
    await proc._accept_token({"access_token": "garbage"})
    await proc._accept_token({"nope": 1})
    assert proc.caller is CALLER


async def test_turn_on_a_dying_token_asks_the_app_and_waits_for_the_new_one(monkeypatch):
    proc, pushed, calls = _processor(monkeypatch, [("done", None)])
    proc.caller = _fresh_caller(seconds=30)  # under the 120s floor
    new = _fresh_caller()

    async def fake_auth(headers):
        return new

    monkeypatch.setattr(ap_mod, "authenticate", fake_auth)

    async def app_answers():
        while {"type": "auth_required"} not in _server_messages(pushed):
            await asyncio.sleep(0)
        await proc._accept_token({"access_token": "new-tok"})

    await asyncio.gather(proc._run_turn("book it"), app_answers())
    assert calls[0]["caller"] is new


async def test_token_close_to_the_floor_is_requested_without_waiting(monkeypatch):
    proc, pushed, calls = _processor(monkeypatch, [("done", None)])
    old = _fresh_caller(seconds=200)  # under 2x floor, over the floor
    proc.caller = old
    await proc._run_turn("hello")
    assert {"type": "auth_required"} in _server_messages(pushed)
    assert calls[0]["caller"] is old  # no wait: the old token still outlives this turn


async def test_unanswered_refresh_times_out_and_the_turn_still_runs(monkeypatch):
    monkeypatch.setattr(ap_mod, "settings", dataclasses.replace(settings, voice_auth_wait_seconds=0.01))
    proc, _, calls = _processor(monkeypatch, [("done", None)])
    proc.caller = _fresh_caller(seconds=30)
    await proc._run_turn("hello")
    assert len(calls) == 1
