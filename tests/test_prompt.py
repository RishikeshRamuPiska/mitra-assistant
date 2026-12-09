"""agents.assistant.agent system prompt assembly — prompts/identity.md + prompts/roles/<ROLE>.md.

The assembled prompt is the head of the prompt-cache prefix, so it must be byte-stable, fully
filled in, and the shared identity must stay role-neutral (no customer tool names) so a future
host role can reuse it unchanged.
"""
from __future__ import annotations

import dataclasses
import json
import re
import types

import httpx
import openai
import pytest

from agentic.agents.assistant import agent
from agentic.agents.assistant.roles.customer.ui import ToolResult
from agentic.core.auth import Caller
from agentic.core.config import settings
from agentic.core.error_codes import ToolErrorCode
from agentic.core.tools.registry import tool_schemas
from agentic.core.utils import tool_error

_IDENTITY = agent._PROMPTS_DIR / "identity.md"
_ROLE_FILE = agent._PROMPTS_DIR / "roles" / f"{agent.ROLE}.md"

# Named explicitly as well as read from the registry, so the check can't silently pass on an empty one.
_CUSTOMER_TOOLS = {"start_checkout", "search_events", "get_event", "upsert_cart", "get_cart", "search_clubs"}


def _lines(path) -> list[str]:
    text = path.read_text(encoding="utf-8").replace("{{persona_name}}", settings.persona_name)
    text = text.replace("{{prompt_ref}}", agent.PROMPT_CANARY)
    return [line for line in text.splitlines() if line.strip()]


def test_prompt_contains_persona_name_and_no_unfilled_tokens():
    assert settings.persona_name in agent.SYSTEM_PROMPT
    assert "{{" not in agent.SYSTEM_PROMPT


def test_the_canary_is_in_the_prompt_once_and_nowhere_the_model_reads_besides():
    """A reply with it copied the prompt (evals PROMPT-LEAK), so it must not appear in anything else."""
    assert agent.SYSTEM_PROMPT.count(agent.PROMPT_CANARY) == 1
    assert agent.PROMPT_CANARY not in json.dumps(agent.BOOKING_TOOLS)


def test_prompt_contains_every_line_of_identity_and_role_in_order():
    prompt = agent.SYSTEM_PROMPT
    identity, role = _lines(_IDENTITY), _lines(_ROLE_FILE)
    assert identity and role
    for line in identity + role:
        assert line in prompt
    # Identity first, then the role's tasks.
    assert prompt.index(identity[0]) < prompt.index(role[0])


def test_prompt_is_byte_stable_across_builds():
    assert agent.build_system_prompt() == agent.build_system_prompt() == agent.SYSTEM_PROMPT
    assert agent.SYSTEM_MESSAGE == {"role": "system", "content": agent.SYSTEM_PROMPT}


def test_identity_names_no_customer_tools():
    names = {s["name"] for s in tool_schemas()} | _CUSTOMER_TOOLS
    text = _IDENTITY.read_text(encoding="utf-8")
    leaked = sorted(n for n in names if re.search(rf"\b{re.escape(n)}\b", text))
    assert leaked == [], f"customer tool names belong in roles/customer.md: {leaked}"


def test_persona_name_comes_from_settings(monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(settings, persona_name="Tara"))
    prompt = agent.build_system_prompt()
    assert "**Tara**" in prompt
    assert settings.persona_name not in prompt


def test_the_context_names_the_users_language():
    # After two Hinglish turns, an English question got a Hinglish answer (2026-11-15 eval).
    def lang(*texts):
        return agent.render_context({"messages": [{"role": "user", "content": t} for t in texts]})

    assert "User's language: English;" in lang("bhai is weekend kya scene hai?", "What about Sunday morning?")
    assert "User's language: Hinglish;" in lang("What's on?", "aur kuch sasta hai kya?")
    assert "User's language: Hindi, written in Devanagari" in lang("इस हफ्ते क्या हो रहा है?")
    assert "User's language: Telugu, written in Telugu script" in lang("ఈ వీకెండ్ ఏమి జరుగుతోంది?")
    assert "User's language: Telugu in English letters;" in lang("ee weekend emi undi?")
    assert "User's language: English;" in agent.render_context({})
    assert "never sort by NEAREST" in agent.render_context({})  # no location shared


@pytest.mark.parametrize("text, language", [
    # Read as English, these got Hindi or English replies (2026-11-16).
    ("Orgen book cheyyali", "Telugu in English letters"),
    ("rate entha?", "Telugu in English letters"),
    ("Cricket coaching unda?", "Telugu in English letters"),
    ("manchi events chupinchu", "Telugu in English letters"),
    ("sunday plans emi unnay", "Telugu in English letters"),
    ("baagundi, book chey", "Telugu in English letters"),
    ("book kardo", "Hinglish"),
    ("sare events dikhao", "Hinglish"),  # "sare" is Hindi "all" here; a tie goes to Hinglish
    ("Can you show me lo-fi music events?", "English"),
    ("2 tickets, first date", "English"),
])
def test_message_language(text, language):
    assert agent.message_language(text) == language


def test_a_message_without_words_of_its_own_keeps_the_users_language():
    # A Telugu user who typed "2 tickets, first date" got an English reply, then Telugu again (2026-11-16).
    def lang(*texts):
        return agent.reply_language({"messages": [{"role": "user", "content": t} for t in texts]})

    assert lang("Orgen book cheyyali", "One month Subscription 2 tickets, first date") == "Telugu in English letters"
    assert lang("bhai kya scene hai", "ok") == "Hinglish"
    assert lang("Orgen book cheyyali", "What else is on this Sunday?") == "English"  # a sentence switches
    assert lang("ok") == "English"


def test_replies_are_capped_short_on_both_surfaces():
    chat = agent.render_context({}, agent.Surface.CHAT)
    voice = agent.render_context({}, agent.Surface.VOICE)
    assert "max 20 words" in voice
    # Short by default; a longer answer only when asked, and still bounded.
    assert "max 30 words" in chat and "up to 70 only" in chat and "name exactly one experience" in chat
    assert "never restate what cards show" in chat


async def _stream(*chunks):
    for chunk in chunks:
        yield chunk


def _chunk(text=None, finish=None):
    delta = types.SimpleNamespace(content=text, tool_calls=None)
    return types.SimpleNamespace(usage=None, choices=[types.SimpleNamespace(delta=delta, finish_reason=finish)])


class _FakeClient:
    def __init__(self, *rounds):
        self.rounds, self.requests = list(rounds), []
        self.chat = types.SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return _stream(*self.rounds.pop(0))


async def test_asterisks_never_reach_the_app_or_the_transcript():
    client = _FakeClient([_chunk("**Sun"), _chunk("rise"), _chunk("*"), _chunk("* is my pick.", "stop")])
    out = agent._Round()
    deltas = [d async for d in agent._stream_round(client, "m", [], out)]
    assert "".join(deltas) == "Sunrise is my pick." and out.text == "Sunrise is my pick."
    assert "tool_choice" not in client.requests[0]


async def test_a_backend_outage_stops_further_tool_calls_this_turn(monkeypatch):
    call = types.SimpleNamespace(index=0, id="c1", function=types.SimpleNamespace(name="search_events", arguments="{}"))
    delta = types.SimpleNamespace(content=None, tool_calls=[call])
    choice = types.SimpleNamespace(delta=delta, finish_reason="tool_calls")
    tool_round = [types.SimpleNamespace(usage=None, choices=[choice])]
    client = _FakeClient(tool_round, [_chunk("Please try again in a moment.", "stop")])

    async def down(*_args, **_kwargs):
        return [ToolResult(tool_error(ToolErrorCode.BACKEND_UNAVAILABLE, "busy"))]

    monkeypatch.setattr(agent, "_run_tools", down)
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    caller = Caller(user_id="u", access_token="t")
    events = [event async for event in agent.run_turn(session, client, caller)]
    assert events[-1] == ("done", None)
    assert "tool_choice" not in client.requests[0] and client.requests[1]["tool_choice"] == "none"


_EARLIER_LIST = ('{"events":[{"id":"e1","slug":"badminton-sunset","title":"Badminton & Sunset"},'
                 '{"id":"e2","slug":"mixed-football","title":"Mixed Football"}]}')
_EARLIER_CLUBS = ('{"clubs":[{"id":"c1","slug":"high-altitude-trek-club","name":"High Altitude Trek Club"},'
                  '{"id":"c2","slug":"badminton","name":"Badminton"},'
                  '{"id":"c3","slug":"outdoor-communitie","name":"Outdoor communitie"}]}')


async def _turn_naming_an_earlier_pick(monkeypatch, reply: str, **session_extra) -> tuple[list, list]:
    """A no-tool turn after earlier event and club lists; returns (events, (tool, slug) fetched)."""
    from agentic.agents.assistant.roles.customer.tools import executor

    fetched = []

    async def fake_execute(name, inputs, session, caller, *, ctx=None, call_id=None):
        fetched.append((name, inputs["slug"]))
        if name == "get_club":
            return ToolResult("{}", ({"component": "club_list", "data": {"clubs": [{"slug": inputs["slug"]}]}},))
        return ToolResult("{}", ({"component": "event_detail", "data": {"event": {"slug": inputs["slug"]}}},))

    monkeypatch.setattr(executor, "execute_tool", fake_execute)
    session = {"session_id": "s", "id_handles": {"e1": "real-badminton", "e2": "real-football"}, **session_extra,
               "messages": [{"role": "tool", "tool_call_id": "c0", "content": _EARLIER_LIST},
                            {"role": "tool", "tool_call_id": "c1", "content": _EARLIER_CLUBS},
                            {"role": "user", "content": "maybe badminton"}]}
    events = [e async for e in agent.run_turn(session, _FakeClient([_chunk(reply, "stop")]),
                                              Caller(user_id="u", access_token="t"))]
    return events, fetched


async def test_a_pick_named_from_an_earlier_list_still_comes_with_its_card(monkeypatch):
    events, fetched = await _turn_naming_an_earlier_pick(
        monkeypatch, "Badminton & Sunset on Saturday mixes sport with a sunset view. How many tickets?")
    # The "Badminton" club's name is in the title too; the experience wins.
    assert fetched == [("get_event", "badminton-sunset")]
    assert ("ui", {"component": "event_detail", "data": {"event": {"slug": "badminton-sunset"}}}) in events


async def test_a_club_named_from_an_earlier_list_still_comes_with_its_card(monkeypatch):
    _, fetched = await _turn_naming_an_earlier_pick(
        monkeypatch, "High Altitude Trek Club is the obvious pick for the outdoors. They run treks.")
    assert fetched == [("get_club", "high-altitude-trek-club")]


async def test_every_club_the_reply_names_comes_up_in_one_list(monkeypatch):
    events, fetched = await _turn_naming_an_earlier_pick(
        monkeypatch, "Outdoor communitie runs forest walks, and High Altitude Trek Club does mountain treks.")
    assert sorted(fetched) == [("get_club", "high-altitude-trek-club"), ("get_club", "outdoor-communitie")]
    cards = [payload for kind, payload in events if kind == "ui"]
    assert cards == [{"component": "club_list", "data": {"clubs": [{"slug": "outdoor-communitie"},
                                                                   {"slug": "high-altitude-trek-club"}]}}]


async def test_no_extra_card_for_the_event_being_booked_or_when_nothing_is_named(monkeypatch):
    _, fetched = await _turn_naming_an_earlier_pick(
        monkeypatch, "Your 2 tickets for Badminton & Sunset are saved.", selected_event_id="real-badminton")
    assert fetched == []
    _, fetched = await _turn_naming_an_earlier_pick(monkeypatch, "Good, thanks! What are you in the mood for?")
    assert fetched == []


async def test_a_card_already_shown_this_turn_is_not_shown_again(monkeypatch):
    def tool_round(call_id):
        call = types.SimpleNamespace(index=0, id=call_id,
                                     function=types.SimpleNamespace(name="get_event", arguments="{}"))
        choice = types.SimpleNamespace(delta=types.SimpleNamespace(content=None, tool_calls=[call]),
                                       finish_reason="tool_calls")
        return [types.SimpleNamespace(usage=None, choices=[choice])]

    client = _FakeClient(tool_round("c1"), tool_round("c2"), [_chunk("Here it is.", "stop")])
    card = {"component": "event_detail", "props": {"id": "e-1"}}

    async def same_card(*_args, **_kwargs):
        return [ToolResult("{}", [card])]

    monkeypatch.setattr(agent, "_run_tools", same_card)
    session = {"session_id": "s", "messages": [{"role": "user", "content": "book it"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert events.count(("ui", card)) == 1


class _StallingClient(_FakeClient):
    """First call stalls like Sarvam mid-stream (after `before` chunks); later calls answer."""

    def __init__(self, before, *rounds):
        super().__init__(*rounds)
        self.before, self.calls = before, 0

    async def create(self, **kwargs):
        self.calls += 1
        if self.calls > 1:
            return await super().create(**kwargs)

        async def stalls():
            for chunk in self.before:
                yield chunk
            raise httpx.ReadTimeout("stalled")
        return stalls()


async def test_a_stalled_model_call_is_retried_once_when_nothing_was_shown():
    client = _StallingClient([], [_chunk("Here you go.", "stop")])
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert ("token", "Here you go.") in events and events[-1] == ("done", None)
    assert client.calls == 2


async def test_a_stall_after_text_was_shown_is_not_retried():
    client = _StallingClient([_chunk("Half a rep")], [_chunk("never sent", "stop")])
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert events[-1][0] == "error" and client.calls == 1


class _UnavailableClient(_FakeClient):
    """First call fails the way Sarvam does when overloaded (503 model_overloaded); later calls answer."""

    def __init__(self, status, *rounds, headers=None):
        super().__init__(*rounds)
        self.status, self.calls, self.headers = status, 0, headers or {}

    async def create(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            request = httpx.Request("POST", "https://api.sarvam.ai/v1/chat/completions")
            response = httpx.Response(self.status, request=request, headers=self.headers)
            error = openai.RateLimitError if self.status == 429 else openai.InternalServerError
            raise error("Model is temporarily unavailable", response=response, body=None)
        return await super().create(**kwargs)


async def test_an_unavailable_model_is_retried_once(monkeypatch):
    monkeypatch.setattr(agent, "_UNAVAILABLE_DELAY_S", (0.0, 0.0))
    client = _UnavailableClient(503, [_chunk("Here you go.", "stop")])
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert ("token", "Here you go.") in events and events[-1] == ("done", None)
    assert client.calls == 2


async def test_a_rate_limited_model_is_retried_once(monkeypatch):
    """Sarvam's 429 "Rate limit exceeded" failed glm5.3-flash turns in the 23 Nov benchmark: retried like a 503."""
    waits: list[float] = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(agent.asyncio, "sleep", sleep)
    client = _UnavailableClient(429, [_chunk("Here you go.", "stop")], headers={"retry-after": "2"})
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert ("token", "Here you go.") in events and events[-1] == ("done", None)
    assert client.calls == 2 and waits == [2.0]  # the wait Sarvam asked for


def test_a_rate_limit_waits_as_asked_but_never_long():
    request = httpx.Request("POST", "https://api.sarvam.ai/v1/chat/completions")

    def limited(headers):
        return openai.RateLimitError("Rate limit exceeded", body=None,
                                     response=httpx.Response(429, request=request, headers=headers))

    assert agent._retry_delay(limited({"retry-after": "1.5"})) == 1.5
    assert agent._retry_delay(limited({"retry-after": "30"})) == agent._MAX_RETRY_AFTER_S  # the user is waiting
    assert 1.0 <= agent._retry_delay(limited({})) <= 2.0  # no header: a little longer than an overload
    assert 1.0 <= agent._retry_delay(limited({"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})) <= 2.0


async def test_a_model_500_is_not_retried(monkeypatch):
    monkeypatch.setattr(agent, "_UNAVAILABLE_DELAY_S", (0.0, 0.0))
    client = _UnavailableClient(500, [_chunk("never sent", "stop")])
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert events[-1][0] == "error" and client.calls == 1


_OFFER = {"role": "assistant", "content": "Two Regular tickets are set. Shall I take you to checkout?"}


def test_a_new_message_starts_with_no_unseen_cart():
    session = {"messages": [_OFFER], "cart_changed_this_turn": True}
    agent.add_user_message(session, "yes")
    assert session["cart_changed_this_turn"] is False and session["user_confirmed"] is True


def test_a_yes_arms_checkout_only_when_the_last_reply_offered_it():
    """2026-11-24 eval "switch, then yes": checkout offered, then "tell me about the pottery one instead",
    then "yes" to that reply opened the first cart's checkout."""
    switched = {"messages": [_OFFER, {"role": "user", "content": "Actually, tell me about the pottery one"},
                             {"role": "assistant", "content": None, "tool_calls": []},
                             {"role": "assistant", "content": "Clay and Chill is hands-on: you throw two pieces."}]}
    agent.add_user_message(switched, "yes")
    assert switched["user_confirmed"] is False

    for offer in ("Two Regular tickets are set. Shall I take you to checkout?",
                  "రెండు Regular టికెట్లు సెట్ అయ్యాయి. Checkout కి తీసుకెళ్లాలా?",
                  "Do Regular tickets set hain. Checkout pe le chalun?",
                  "It's an RSVP experience, so the host asks a few questions. Shall I open the RSVP form?"):
        session = {"messages": [{"role": "assistant", "content": offer}]}
        agent.add_user_message(session, "yes")
        assert session["user_confirmed"] is True, offer
    said = {"messages": [{"role": "assistant", "content": "Checkout is open with your two tickets."}]}
    agent.add_user_message(said, "ok")
    assert said["user_confirmed"] is False  # names checkout, but asks nothing


async def test_tool_call_markup_written_as_text_never_reaches_the_app():
    client = _FakeClient([_chunk("I can look that up."), _chunk("\n<"), _chunk("/function>\n<function_calls>"),
                          _chunk("<invoke name=\"search_events\">made-up results</invoke>", "stop")])
    out = agent._Round()
    deltas = [d async for d in agent._stream_round(client, "m", [], out)]
    assert "".join(deltas).strip() == out.text == "I can look that up."
    assert out.markup_dropped is True


async def test_a_plain_angle_bracket_is_still_shown():
    client = _FakeClient([_chunk("Ages 5 <"), _chunk(" 12 are welcome.", "stop")])
    out = agent._Round()
    assert "".join([d async for d in agent._stream_round(client, "m", [], out)]) == "Ages 5 < 12 are welcome."
    assert out.markup_dropped is False


async def test_em_dashes_become_commas_even_split_across_chunks():
    client = _FakeClient([_chunk("Not yet "), _chunk("— the app is paying. Thu "), _chunk("—"),
                          _chunk(" 8 PM.", "stop")])
    out = agent._Round()
    deltas = [d async for d in agent._stream_round(client, "m", [], out)]
    assert "".join(deltas) == out.text == "Not yet, the app is paying. Thu, 8 PM."


async def test_an_empty_turn_still_answers():
    client = _FakeClient([_chunk(None, "stop")])
    session = {"session_id": "s", "messages": [{"role": "user", "content": "hi"}]}
    events = [event async for event in agent.run_turn(session, client, Caller(user_id="u", access_token="t"))]
    assert events[0] == ("token", agent._NO_REPLY) and events[-1] == ("done", None)
    assert session["messages"][-1]["content"] == agent._NO_REPLY


def test_model_calls_give_up_long_before_the_sdk_default():
    from agentic.core.llm import chat_client, sarvam_client
    for client in (sarvam_client, chat_client):
        assert client.timeout == settings.chat_timeout_seconds == 15.0
        assert client.max_retries == 1


def test_chat_calls_its_model_on_the_endpoint_that_serves_it():
    """deepseekv4.1-flash-1017 answers only on Sarvam's /v2; voice's sarvam-105b-conversations stays on /v1."""
    from agentic.core import llm
    assert str(llm.sarvam_client.base_url).rstrip("/") == "https://api.sarvam.ai/v1"
    assert str(llm._client("v2").base_url).rstrip("/") == "https://api.sarvam.ai/v2"
    assert str(llm.chat_client.base_url).rstrip("/") == f"https://api.sarvam.ai/{settings.chat_endpoint}"


def test_a_mistyped_chat_endpoint_fails_at_boot():
    from agentic.core.config import _chat_endpoint
    assert _chat_endpoint(" V2 ") == "v2" and _chat_endpoint(None) == "v1"
    with pytest.raises(ValueError, match="chat.endpoint"):
        _chat_endpoint("/v2")


def test_chat_runs_the_benchmarks_pick_on_every_profile():
    """Plan §12: deepseekv4.1-flash-1017, on Sarvam's /v2, set once in the base file; no profile overrides it."""
    from agentic.core.config import PROJECT_ROOT
    config = PROJECT_ROOT / "config"
    base = (config / "application.properties").read_text(encoding="utf-8")
    assert "chat.model=deepseekv4.1-flash-1017\n" in base and "chat.endpoint=v2\n" in base
    for profile in ("prod",):
        text = (config / f"application-{profile}.properties").read_text(encoding="utf-8")
        assert "chat.model=" not in text and "chat.endpoint=" not in text, profile


def test_each_model_call_records_its_cost_in_rupees(monkeypatch):
    monkeypatch.setattr(agent, "settings", dataclasses.replace(settings, model_prices={"m": (15.0, 5.0, 60.0)}))
    # 6,000 input of which 4,000 cached, 200 output: (2000*15 + 4000*5 + 200*60) / 1e6
    assert agent._cost_inr("m", 6000, 4000, 200) == 0.062
    assert agent._cost_inr("m", 1000, None, 100) == 0.021
    assert agent._cost_inr("unpriced-model", 1000, 0, 100) is None  # no guessed cost
    assert agent._cost_inr("m", None, None, None) is None


def test_model_prices_parse_from_config():
    from agentic.core.config import parse_model_prices
    assert parse_model_prices("sarvam-105b:15/5/60, other:1/0.5/2") == {
        "sarvam-105b": (15.0, 5.0, 60.0), "other": (1.0, 0.5, 2.0)}
    assert parse_model_prices("") == {}
    with pytest.raises(RuntimeError):
        parse_model_prices("sarvam-105b:15/60")


def test_unfilled_token_fails_loudly(tmp_path, monkeypatch):
    (tmp_path / "roles").mkdir()
    (tmp_path / "identity.md").write_text("You are {{persona_name}}.", encoding="utf-8")
    (tmp_path / "roles" / "customer.md").write_text("Book for {{user_nmae}}.", encoding="utf-8")
    monkeypatch.setattr(agent, "_PROMPTS_DIR", tmp_path)
    with pytest.raises(RuntimeError, match="unfilled template token"):
        agent.build_system_prompt("customer")
