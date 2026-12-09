"""LLM observability (docs/ANALYTICS_DESIGN.md) — spans and product events, no network.

A real SDK TracerProvider with an in-memory exporter is installed once for this module; the agent
loop runs against a scripted fake Sarvam stream and a real executor hand-off tool (open_in_app,
no backend call). Pinned: the span tree (turn → model rounds + tools), GenAI attributes incl. usage,
content capture is off by default and masked when on, interrupted turns are marked, and PostHog
events are personless, keyed by installation id, and never carry the Supabase user id.
"""
from __future__ import annotations

import base64
import dataclasses
import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from agentic.agents.assistant import agent
from agentic.core import analytics, telemetry
from agentic.core.auth import Caller
from agentic.core.config import settings
from agentic.core.session import store as session_store

_EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_EXPORTER))
trace.set_tracer_provider(_provider)  # once per process; the API refuses a second override

CALLER = Caller(user_id="11111111-2222-3333-4444-555555555555", access_token="tok",
                app_headers={"X-Installation-Id": "inst-1", "X-App-Platform": "android", "X-App-Version": "1.4.0"})


@pytest.fixture(autouse=True)
def _clear_spans():
    _EXPORTER.clear()
    yield
    _EXPORTER.clear()


def _chunk(*, content=None, tool_calls=None, finish=None, usage=None, empty=False):
    choices = [] if empty else [SimpleNamespace(finish_reason=finish,
                                                delta=SimpleNamespace(content=content, tool_calls=tool_calls))]
    return SimpleNamespace(choices=choices, usage=usage)


class _FakeClient:
    """Scripted rounds: each create() returns the next list of chunks as an async stream."""

    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        chunks = self._rounds.pop(0)

        async def stream():
            for c in chunks:
                yield c
        return stream()


def _tool_round():
    call = SimpleNamespace(index=0, id="call-1",
                           function=SimpleNamespace(name="open_in_app", arguments='{"screen": "tickets"}'))
    return [_chunk(tool_calls=[call]), _chunk(finish="tool_calls"),
            _chunk(empty=True, usage=SimpleNamespace(prompt_tokens=900, completion_tokens=12,
                                                     prompt_tokens_details=SimpleNamespace(cached_tokens=800)))]


def _text_round(text="Your tickets are right here."):
    return [_chunk(content=text), _chunk(finish="stop")]


def _session(message: str) -> dict:
    session = session_store._new_session("s-1", CALLER.user_id)
    session["messages"].append({"role": "user", "content": message})
    return session


async def _run(client, session) -> list:
    return [ev async for ev in agent.run_turn(session, client, CALLER)]


def _spans() -> dict[str, list]:
    out: dict[str, list] = {}
    for s in _EXPORTER.get_finished_spans():
        out.setdefault(s.attributes.get("gen_ai.operation.name"), []).append(s)
    return out


async def test_turn_is_one_trace_with_model_rounds_and_tools_nested_under_it():
    events = await _run(_FakeClient([_tool_round(), _text_round()]), _session("show my tickets"))
    assert events[-1] == ("done", None)

    spans = _spans()
    (turn,) = spans["invoke_agent"]
    chats, (tool,) = spans["chat"], spans["execute_tool"]
    assert len(chats) == 2
    for child in (*chats, tool):
        assert child.parent is not None and child.parent.span_id == turn.context.span_id
        assert child.context.trace_id == turn.context.trace_id

    assert turn.attributes["gen_ai.agent.name"] == "communitie-assistant"
    assert turn.attributes["gen_ai.agent.version"] == agent.PROMPT_VERSION
    assert turn.attributes["gen_ai.conversation.id"] == "s-1"
    assert turn.attributes["app.turn.outcome"] == "ok"
    assert turn.attributes["app.turn.rounds"] == 2
    assert list(turn.attributes["app.turn.tools"]) == ["open_in_app"]

    first = min(chats, key=lambda s: s.start_time)
    assert first.attributes["gen_ai.provider.name"] == "sarvam"
    assert list(first.attributes["gen_ai.response.finish_reasons"]) == ["tool_calls"]
    assert first.attributes["gen_ai.usage.input_tokens"] == 900
    assert first.attributes["gen_ai.usage.output_tokens"] == 12
    assert first.attributes["gen_ai.usage.cache_read.input_tokens"] == 800
    assert first.attributes["app.ttft_ms"] >= 0

    assert tool.attributes["gen_ai.tool.name"] == "open_in_app"
    assert tool.attributes["gen_ai.tool.call.id"] == "call-1"
    assert list(tool.attributes["app.ui.components"]) == ["action"]


async def test_no_message_text_on_spans_by_default():
    assert settings.otel_capture_content is False
    await _run(_FakeClient([_text_round("Call me at 9876543210")]), _session("my number is 9876543210"))
    for span in _EXPORTER.get_finished_spans():
        assert "9876543210" not in json.dumps(dict(span.attributes), default=str)
        assert "gen_ai.input.messages" not in span.attributes
        assert "gen_ai.system_instructions" not in span.attributes


async def test_each_turn_says_whether_text_was_captured_and_which_config_set_it():
    await _run(_FakeClient([_text_round("Hi!")]), _session("hi"))
    (turn,) = _spans()["invoke_agent"]
    assert turn.attributes["app.capture_content"] is False
    assert turn.attributes["app.capture_content_source"] == settings.otel_capture_content_source


def test_config_source_names_the_layer_that_wins(monkeypatch):
    from agentic.core.config import _Config

    monkeypatch.delenv("OTEL_CAPTURE_CONTENT", raising=False)
    props = {"otel.capture-content": "true"}
    assert _Config({}).source("otel.capture-content") == "default"
    assert _Config(props).source("otel.capture-content") == "properties"
    # The environment beats the files: a variable on the host silently overrides the prod profile.
    monkeypatch.setenv("OTEL_CAPTURE_CONTENT", "false")
    assert _Config(props).source("otel.capture-content") == "env"


async def test_captured_text_is_masked(monkeypatch):
    on = dataclasses.replace(settings, otel_capture_content=True)
    monkeypatch.setattr(telemetry, "settings", on)
    monkeypatch.setattr(agent, "settings", on)
    await _run(_FakeClient([_text_round("Sure!")]),
               _session("I'm ravi@example.com, +91 98765 43210, pay ravi.k@okhdfc"))
    (turn,) = _spans()["invoke_agent"]
    captured = turn.attributes["gen_ai.input.messages"]
    assert json.loads(captured)[0]["role"] == "user"
    assert "ravi@example.com" not in captured and "98765" not in captured and "okhdfc" not in captured
    assert "[email]" in captured and "[phone]" in captured and "[upi]" in captured
    # Langfuse doesn't read the GenAI message names: the same masked text is the turn's input / output.
    assert turn.attributes["langfuse.observation.input"] == json.loads(captured)[0]["parts"][0]["content"]
    assert turn.attributes["langfuse.observation.output"] == "Sure!"
    (chat,) = _spans()["chat"]
    assert "gen_ai.system_instructions" in chat.attributes and "gen_ai.tool.definitions" in chat.attributes


async def test_interrupted_turn_is_marked_not_failed():
    gen = agent.run_turn(_session("hi"), _FakeClient([[_chunk(content="Hel"), _chunk(content="lo")]]), CALLER)
    assert await gen.__anext__() == ("token", "Hel")
    await gen.aclose()  # what a barge-in / client disconnect does
    (turn,) = _spans()["invoke_agent"]
    assert turn.attributes["app.turn.outcome"] == "interrupted"
    assert turn.status.is_ok


async def test_trace_parent_nests_the_turn_under_the_callers_span():
    outer = telemetry.tracer().start_span("turn")  # what pipecat's voice `turn` span is to us
    await _run_with_parent(trace.set_span_in_context(outer))
    outer.end()
    (turn,) = _spans()["invoke_agent"]
    assert turn.parent is not None and turn.parent.span_id == outer.get_span_context().span_id
    assert turn.context.trace_id == outer.get_span_context().trace_id


async def _run_with_parent(parent):
    return [ev async for ev in agent.run_turn(_session("hi"), _FakeClient([_text_round()]), CALLER,
                                              surface="voice", trace_parent=parent)]


def _pipecat_spans(scope: str = "pipecat") -> list:
    """Spans as pipecat's STT/TTS tracing writes them, exported through ContentFilterExporter."""
    inner = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(telemetry.ContentFilterExporter(inner)))
    stt = provider.get_tracer(scope).start_span("stt")
    stt.set_attributes({"transcript": "call me on 9876543210", "language": "en-IN", "metrics.ttfb": 0.3})
    stt.end()
    tts = provider.get_tracer(scope).start_span("tts")
    tts.set_attributes({"text": "Sent to ravi@example.com", "metrics.character_count": 24})
    tts.end()
    return list(inner.get_finished_spans())


def test_pipecat_transcript_and_speech_are_dropped_by_default():
    assert settings.otel_capture_content is False
    stt, tts = _pipecat_spans()
    assert "transcript" not in stt.attributes and "text" not in tts.attributes
    assert stt.attributes["language"] == "en-IN" and stt.attributes["metrics.ttfb"] == 0.3
    assert tts.attributes["metrics.character_count"] == 24
    assert stt.parent == tts.parent is None and stt.end_time and stt.context.span_id


def test_pipecat_text_is_masked_when_capture_is_on(monkeypatch):
    monkeypatch.setattr(telemetry, "settings", dataclasses.replace(settings, otel_capture_content=True))
    stt, tts = _pipecat_spans()
    assert stt.attributes["transcript"] == "call me on [phone]"
    assert tts.attributes["text"] == "Sent to [email]"


def test_content_filter_leaves_other_scopes_alone():
    stt, _ = _pipecat_spans(scope="agentic")
    assert stt.attributes["transcript"] == "call me on 9876543210"  # ours go through set_content instead


def test_mask_text_and_header_parsing():
    assert telemetry.mask_text("card 4111 1111 1111 1111 ok") == "card [number] ok"
    assert telemetry.mask_text("x" * 3000).endswith("…")
    assert telemetry._parse_headers("Authorization=Basic abc==,X-Scope=1") == {
        "Authorization": "Basic abc==", "X-Scope": "1"}


def test_tracing_stays_off_without_an_endpoint_or_langfuse_keys(monkeypatch):
    monkeypatch.setattr(telemetry, "settings", dataclasses.replace(
        settings, otel_exporter_endpoint="", langfuse_public_key="", langfuse_secret_key=""))
    monkeypatch.setattr(telemetry, "_provider", None)
    telemetry.init_tracing()
    assert telemetry._provider is None


def test_langfuse_keys_point_the_exporter_at_langfuse(monkeypatch):
    keys = dataclasses.replace(settings, otel_exporter_endpoint="", langfuse_public_key="pk-lf-1",
                               langfuse_secret_key="sk-lf-2", langfuse_base_url="https://us.cloud.langfuse.com")
    monkeypatch.setattr(telemetry, "settings", keys)
    endpoint, headers = telemetry.exporter_target()
    assert endpoint == "https://us.cloud.langfuse.com/api/public/otel"  # the exporter adds /v1/traces
    assert headers["Authorization"] == "Basic " + base64.b64encode(b"pk-lf-1:sk-lf-2").decode()
    assert headers["x-langfuse-ingestion-version"] == "4"

    # An explicit OTLP endpoint still wins (another backend, or a local collector).
    monkeypatch.setattr(telemetry, "settings", dataclasses.replace(
        keys, otel_exporter_endpoint="http://localhost:4318", otel_exporter_headers="X-Scope=1"))
    assert telemetry.exporter_target() == ("http://localhost:4318", {"X-Scope": "1"})


def test_fastapi_makes_no_request_spans(monkeypatch):
    """Langfuse takes a trace's name, input and output from its root: that must be invoke_agent, not
    FastAPI's own request span (on by default since 0.162). Probes and requests alike: nothing."""
    from fastapi.testclient import TestClient

    from agentic.agents.assistant.main import create_app

    async def ready():
        return True

    monkeypatch.setattr(session_store, "ping", ready)
    client = TestClient(create_app())  # no `with`: the lifespan (Redis, backend client) stays off
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 200
    client.get("/no-such-route")
    assert _EXPORTER.get_finished_spans() == ()


async def test_spans_carry_what_langfuse_reads():
    await _run(_FakeClient([_tool_round(), _text_round()]), _session("show my tickets"))
    spans = _spans()
    (turn,), (tool,) = spans["invoke_agent"], spans["execute_tool"]
    assert turn.parent is None  # the trace's root
    assert turn.attributes["session.id"] == "s-1"
    assert turn.attributes["user.id"] == CALLER.user_id
    assert turn.attributes["langfuse.trace.name"] == "Mitra chat"
    assert turn.attributes["langfuse.observation.type"] == "agent"
    assert tool.attributes["langfuse.observation.type"] == "tool"

    first = min(spans["chat"], key=lambda s: s.start_time)
    assert first.attributes["langfuse.observation.type"] == "generation"
    # Cost lives on the model calls, so they name the user and session for cost per user and per chat.
    assert first.attributes["user.id"] == CALLER.user_id and first.attributes["session.id"] == "s-1"
    started = datetime.fromisoformat(first.attributes["langfuse.observation.completion_start_time"])
    assert started.timestamp() >= first.start_time / 1e9 - 1e-6  # ISO keeps microseconds, the span nanoseconds
    # Langfuse's cost field carries rupees: it has no currency setting, so its "$" means ₹ for us.
    assert first.attributes["gen_ai.usage.cost"] == first.attributes["app.cost_inr"]


class _FakePosthog:
    def __init__(self):
        self.events = []

    def capture(self, event, **kwargs):
        self.events.append((event, kwargs))


def test_product_events_are_personless_and_keyed_by_installation(monkeypatch):
    fake = _FakePosthog()
    monkeypatch.setattr(analytics, "_client", fake)
    analytics.capture("assistant_turn", CALLER, {"rounds": 2})
    (event, kwargs), = fake.events
    assert event == "assistant_turn" and kwargs["distinct_id"] == "inst-1"
    props = kwargs["properties"]
    assert props["$process_person_profile"] is False and props["rounds"] == 2 and props["platform"] == "android"
    assert CALLER.user_id not in json.dumps(kwargs)  # the app never sends the user id either

    analytics.capture("assistant_turn", Caller(user_id="u", access_token="t"), {})
    assert len(fake.events) == 1  # no installation id → nothing to join on → no event


async def test_turn_emits_turn_and_tool_events(monkeypatch):
    fake = _FakePosthog()
    monkeypatch.setattr(analytics, "_client", fake)
    await _run(_FakeClient([_tool_round(), _text_round()]), _session("show my tickets"))
    names = [e for e, _ in fake.events]
    assert names == ["assistant_tool_called", "assistant_turn"]
    turn_props = fake.events[-1][1]["properties"]
    assert turn_props["outcome"] == "ok" and turn_props["tools"] == ["open_in_app"]


def _search_returns(monkeypatch, *found: list[dict]):
    """search_events answers each call with the next list, as one event_list card."""
    from agentic.agents.assistant.roles.customer import ui
    from agentic.agents.assistant.roles.customer.tools import executor

    lists = list(found)

    async def fake_execute(name, inputs, session, caller, **kwargs):
        return ui.ToolResult("{}", (ui.ui_event("event_list", {"events": lists.pop(0)}),))

    monkeypatch.setattr(executor, "execute_tool", fake_execute)


def _search_round(call_id="call-1"):
    call = SimpleNamespace(index=0, id=call_id, function=SimpleNamespace(name="search_events", arguments="{}"))
    return [_chunk(tool_calls=[call]), _chunk(finish="tool_calls")]


def _shape(events: list) -> list:
    """Each event as the app sees it: a ui frame by its component, any other by its payload."""
    return [(kind, data["component"] if kind == "ui" else data) for kind, data in events if kind != "tool_status"]


_PAINTING_AND_COMEDY = [{"id": "e1", "title": "Stand-up Comedy"}, {"id": "e2", "title": "Trinket Tray Painting"}]
_PICK_E2 = ("ui", {"component": "highlight", "data": {"eventId": "e2"}})


async def test_chat_sends_the_pick_before_its_rail_and_the_words_after(monkeypatch):
    """2026-11-23 dev video: the rail showed in search order under "Finding experiences for you…",
    then jumped to put the pick in front as the text came in. The rail now arrives once, in order."""
    _search_returns(monkeypatch, _PAINTING_AND_COMEDY)
    rounds = [_search_round(), _text_round("Trinket Tray Painting is my pick for Saturday.")]
    events = await _run(_FakeClient(rounds), _session("what's on this weekend"))

    assert events[0][0] == "tool_status"  # "Finding experiences for you…" stays up until all of it lands
    assert events[1] == _PICK_E2
    assert _shape(events[2:]) == [("ui", "event_list"), ("token", "Trinket Tray Painting is my pick for Saturday."),
                                  ("done", None)]


async def test_the_pick_comes_first_in_the_results_the_model_keeps(monkeypatch):
    """2026-11-26 dev: the pick was first on screen but second in the model's search result, so
    "first one di tickets book cheyi" opened another experience."""
    from agentic.agents.assistant.roles.customer import ui
    from agentic.agents.assistant.roles.customer.tools import executor

    rows = [{"id": "e1", "title": "CultureX Open Mic"}, {"id": "e2", "title": "Vanabhojanalu"},
            {"id": "e3", "title": "Pottery"}]
    real = {"e1": "id-open-mic", "e2": "id-vanabhojanalu", "e3": "id-pottery"}

    async def fake_execute(name, inputs, session, caller, **kwargs):
        cards = [{**row, "id": real[row["id"]]} for row in rows]
        return ui.ToolResult(json.dumps({"page": 0, "events": rows}), (ui.ui_event("event_list", {"events": cards}),))

    monkeypatch.setattr(executor, "execute_tool", fake_execute)
    session = {**_session("something cheap this weekend"), "id_handles": real}
    await _run(_FakeClient([_search_round(), _text_round("Vanabhojanalu chudu, cheap and fun.")]), session)

    (tool,) = [m for m in session["messages"] if m["role"] == "tool"]
    assert [row["title"] for row in json.loads(tool["content"])["events"]] == ["Vanabhojanalu", "CultureX Open Mic",
                                                                                "Pottery"]
    assert json.loads(tool["content"])["page"] == 0


async def test_with_no_pick_the_results_keep_their_order(monkeypatch):
    _search_returns(monkeypatch, _PAINTING_AND_COMEDY)
    session = _session("what's on")
    await _run(_FakeClient([_search_round(), _text_round("Two picks for you.")]), session)
    assert [m["content"] for m in session["messages"] if m["role"] == "tool"] == ["{}"]


async def test_voice_streams_the_rail_and_words_as_they_come(monkeypatch):
    _search_returns(monkeypatch, _PAINTING_AND_COMEDY)
    rounds = [_search_round(), _text_round("Trinket Tray Painting is my pick.")]
    events = [ev async for ev in agent.run_turn(_session("what's on"), _FakeClient(rounds), CALLER, surface="voice")]

    assert _shape(events) == [("ui", "event_list"), ("token", "Trinket Tray Painting is my pick."),
                              ("ui", "highlight"), ("done", None)]


async def test_a_held_rail_goes_out_before_the_next_tools_status(monkeypatch):
    _search_returns(monkeypatch, [{"id": "a", "title": "Sunrise Trek"}], _PAINTING_AND_COMEDY)
    rounds = [_search_round("call-1"),
              [_chunk(content="Nothing indoors there, one more look."), *_search_round("call-2")],
              _text_round("Trinket Tray Painting is my pick.")]
    events = await _run(_FakeClient(rounds), _session("something to do"))

    kinds = [(kind, data["component"] if kind == "ui" else None) for kind, data in events]
    # The trek rail, then the words the second round said before searching, then its status.
    first_rail = kinds.index(("ui", "event_list"))
    assert events[first_rail + 1] == ("token", "Nothing indoors there, one more look.")
    assert events[first_rail + 2][0] == "tool_status"
    assert events[first_rail + 3:] == [_PICK_E2, events[first_rail + 4], ("token", "Trinket Tray Painting is my pick."),
                                       ("done", None)]
    assert events[first_rail + 4][1]["data"]["events"] == _PAINTING_AND_COMEDY


async def test_a_failed_reply_still_shows_what_the_tools_found(monkeypatch):
    _search_returns(monkeypatch, _PAINTING_AND_COMEDY)

    class _FailsSecond(_FakeClient):
        async def _create(self, **kwargs):
            if len(self._rounds) == 1:
                raise RuntimeError("model down")
            return await super()._create(**kwargs)

    events = await _run(_FailsSecond([_search_round(), _text_round()]), _session("what's on"))
    assert _shape(events) == [("ui", "event_list"), ("error", "Something went wrong. Please try again.")]


async def test_two_searches_in_one_round_show_one_carousel(monkeypatch):
    """2026-11-23 dev: "picnic" and "music" searched side by side showed a lone picnic card on its own
    row, above the row with the pick."""
    from agentic.agents.assistant.roles.customer import ui
    from agentic.agents.assistant.roles.customer.tools import executor

    found = {"picnic": [{"id": "p", "title": "Sisterhood Picnic"}],
             "music": [{"id": "m", "title": "Paatala Pravaaham"}, {"id": "s", "title": "Sufi Night"}]}

    async def fake_execute(name, inputs, session, caller, **kwargs):
        return ui.ToolResult("{}", (ui.ui_event("event_list", {"events": found[inputs["search"]]}),))

    monkeypatch.setattr(executor, "execute_tool", fake_execute)
    calls = [SimpleNamespace(index=i, id=f"call-{i}",
                             function=SimpleNamespace(name="search_events", arguments=f'{{"search": "{q}"}}'))
             for i, q in enumerate(("picnic", "music"))]
    rounds = [[_chunk(tool_calls=calls), _chunk(finish="tool_calls")],
              _text_round("Paatala Pravaaham is the one: just sing along.")]
    session = _session("something relaxing")
    events = await _run(_FakeClient(rounds), session)

    lists = [data for kind, data in events if kind == "ui" and data["component"] == "event_list"]
    assert [[row["id"] for row in card["data"]["events"]] for card in lists] == [["p", "m", "s"]]
    assert ("ui", {"component": "highlight", "data": {"eventId": "m"}}) in events
    # The model still gets one tool message per call, in call order.
    tool_ids = [m["tool_call_id"] for m in session["messages"] if m.get("role") == "tool"]
    assert tool_ids == ["call-0", "call-1"]


async def test_a_reply_that_points_to_the_whatsapp_button_shows_it():
    """2026-11-24 eval: "Tap the button below to reach them on WhatsApp", and no button: open_in_app
    was never called."""
    from agentic.agents.assistant.roles.customer.tools.executor import support_action

    reply = "I can't cancel or refund bookings myself. Tap the button below to reach support on WhatsApp."
    events = await _run(_FakeClient([_text_round(reply)]), _session("cancel my booking and refund me"))
    assert ("ui", support_action()) in events
    assert [k for k, _ in events][-2:] == ["ui", "done"]

    plain = await _run(_FakeClient([_text_round("Trinket Tray Painting is my pick.")]), _session("what's on"))
    assert not any(kind == "ui" and data["component"] == "action" for kind, data in plain)


# ---- tool-call limits (26 Nov eval, "careless yes": start_checkout 11 times in one 21 s turn) -----------------

class _RecordingClient(_FakeClient):
    def __init__(self, rounds):
        super().__init__(rounds)
        self.sent: list[dict] = []

    async def _create(self, **kwargs):
        self.sent.append(kwargs)
        return await super()._create(**kwargs)


def _calls_round(*calls: tuple[str, str]):
    tool_calls = [SimpleNamespace(index=i, id=f"call-{i}", function=SimpleNamespace(name=name, arguments=args))
                  for i, (name, args) in enumerate(calls)]
    return [_chunk(tool_calls=tool_calls), _chunk(finish="tool_calls")]


def _tools_answer(monkeypatch, text: str) -> list[str]:
    """Every tool call answers `text`; returns the names of the calls that actually ran."""
    from agentic.agents.assistant.roles.customer import ui
    from agentic.agents.assistant.roles.customer.tools import executor

    ran: list[str] = []

    async def fake_execute(name, inputs, session, caller, **kwargs):
        ran.append(name)
        return ui.ToolResult(text, ())

    monkeypatch.setattr(executor, "execute_tool", fake_execute)
    return ran


_REFUSED = '{"error_code":"need_confirmation","message":"Ask the user first."}'


async def test_the_same_call_twice_in_a_round_runs_once(monkeypatch):
    ran = _tools_answer(monkeypatch, _REFUSED)
    session = _session("yes")
    rounds = [_calls_round(("start_checkout", "{}"), ("start_checkout", "{}"), ("start_checkout", " {} ")),
              _text_round("Shall I take you to checkout?")]
    await _run(_FakeClient(rounds), session)
    assert ran == ["start_checkout"]
    assert [m["content"] for m in session["messages"] if m["role"] == "tool"] == [_REFUSED] * 3  # each call answered


async def test_a_call_that_fails_again_ends_the_tool_rounds(monkeypatch):
    _tools_answer(monkeypatch, _REFUSED)
    client = _RecordingClient([_calls_round(("start_checkout", "{}")), _calls_round(("start_checkout", "{}")),
                               _text_round("Shall I take you to checkout?")])
    await _run(client, _session("yes"))
    assert [kw.get("tool_choice") for kw in client.sent] == [None, None, "none"]


async def test_a_turn_gets_six_tool_rounds_then_must_answer(monkeypatch):
    _tools_answer(monkeypatch, '{"events":[]}')
    rounds = [_calls_round(("search_events", f'{{"search": "x{n}"}}')) for n in range(6)] + [_text_round("Nothing.")]
    client = _RecordingClient(rounds)
    await _run(client, _session("anything?"))
    assert [kw.get("tool_choice") for kw in client.sent] == [None] * 6 + ["none"]


def test_trimming_leaves_this_turns_results_alone(monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(agent.settings, keep_tool_results=2))
    old = [{"role": "tool", "tool_call_id": f"old-{n}", "content": "old"} for n in range(3)]
    now = [{"role": "tool", "tool_call_id": f"now-{n}", "content": '{"error_code":"not_found"}'} for n in range(3)]
    session = {"messages": [*old, {"role": "user", "content": "yes"}, *now]}
    agent.trim_old_tool_results(session, keep_from=4)
    contents = [m["content"] for m in session["messages"] if m["role"] == "tool"]
    assert contents == [agent._STUB] * 3 + [now[0]["content"]] * 3
    agent.trim_old_tool_results(session)  # without a turn to protect, the window is the last two
    assert [m["content"] == agent._STUB for m in session["messages"] if m["role"] == "tool"] == [True] * 4 + [False] * 2
