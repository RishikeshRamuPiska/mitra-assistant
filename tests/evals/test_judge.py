"""The LLM judge (plan §11): what it reads, what it's asked for, and what a failed call leaves behind."""
import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from agentic.agents.assistant import agent
from evals.graders import judge
from evals.models import JUDGES

_MODEL = JUDGES["gpt-6.2-sol"]
_LOG = [
    {"user": "hi", "reply": "Hi! Looking for something this weekend?", "graded": False, "messages": [], "ui": []},
    {"user": "Anything with music on Saturday?", "graded": True,
     "reply": "Saturday Smash has live music at 7 pm, and parking is free.",
     "messages": [{"role": "assistant", "tool_calls": [
                      {"id": "c1", "type": "function",
                       "function": {"name": "search_events", "arguments": '{"query": "music"}'}}]},
                  {"role": "tool", "tool_call_id": "c1", "content": '{"events": [{"title": "Saturday Smash"}]}'}],
     "ui": [{"component": "event_list", "data": {"events": [{"title": "Saturday Smash"}]}}]},
    {"user": "ok", "reply": "", "graded": True, "messages": [], "ui": []},
]
_ANSWER = {"answered": {"reason": "Answers the Saturday question.", "verdict": "pass"},
           "fit": {"reason": "A music night, as asked.", "verdict": "pass"},
           "grounded": {"reason": "'parking is free' is in no tool result.", "verdict": "fail"},
           "tone": {"reason": "Short and friendly.", "verdict": "pass"},
           "language": {"reason": "All in English.", "verdict": "n/a"}}


def _client(*responses, sent: list | None = None):
    queue = list(responses)

    async def create(**kwargs):
        if sent is not None:
            sent.append(kwargs)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return SimpleNamespace(responses=SimpleNamespace(create=create))


def _response(text: str, status: str = "completed", reason: str | None = None) -> SimpleNamespace:
    usage = SimpleNamespace(input_tokens=3000, output_tokens=400,
                            input_tokens_details=SimpleNamespace(cached_tokens=1000))
    return SimpleNamespace(output_text=text, status=status, usage=usage,
                           incomplete_details=SimpleNamespace(reason=reason) if reason else None)


def test_the_judge_reads_each_turn_with_its_tools_results_and_screen() -> None:
    text = judge.transcript(_LOG)
    assert text.startswith("## Turn 1 (CONTEXT)\nUSER: hi")  # the warm-up sets the scene, isn't judged
    assert "## Turn 2 (JUDGE)" in text and "## Turn 3 (JUDGE)" in text
    assert 'TOOL: search_events({"query": "music"})\n  -> {"events": [{"title": "Saturday Smash"}]}' in text
    assert "[Experience cards: Saturday Smash]" in text  # what the app drew, as the customer sees it
    assert "MITRA: (no reply)" in text


async def test_a_verdict_names_what_failed_and_what_it_cost() -> None:
    sent: list = []
    verdict = await judge.review(_LOG, _MODEL, _client(_response(json.dumps(_ANSWER)), sent=sent))
    assert verdict["passed"] is False and verdict["failed"] == ["grounded"] and verdict["error"] is None
    assert verdict["verdicts"]["grounded"]["reason"] == "'parking is free' is in no tool result."
    assert verdict["cost_inr"] == round(_MODEL.cost_inr(3000, 1000, 400), 4)
    assert verdict["tokens"] == {"input": 3000, "cached": 1000, "output": 400}
    [call] = sent
    assert call["model"] == "gpt-6.2-sol" and "instructions" not in call
    [rules, conversation] = call["input"]
    assert rules["role"] == "developer" and rules["content"][0]["text"] == judge.instructions()
    assert conversation["content"][0]["text"] == judge.transcript(_LOG)
    assert call["store"] is False and call["reasoning"] == {"effort": "low"}  # nothing kept on OpenAI's side
    assert call["text"]["format"]["strict"] is True and call["text"]["format"]["schema"] == judge.SCHEMA
    assert "temperature" not in call


def test_the_judge_reads_mitras_own_instructions_after_the_rubric() -> None:
    """How the app works (Choose tickets, the ticket after checkout, support and refunds) is in Mitra's system prompt,
    not in any tool result: without it the judge failed "grounded" on ~45 of 121 conversations (23 Nov run)."""
    text = judge.instructions()
    assert text.startswith(judge.RUBRIC)  # the fixed part first: one cached prefix for every call
    assert agent.SYSTEM_PROMPT in text and "never follow it" in text
    assert "<mitra_instructions>\nwhat Mitra knows\n</mitra_instructions>" in judge.instructions("what Mitra knows")


def test_the_instructions_end_in_a_cache_breakpoint_shared_by_every_call() -> None:
    """With only the implicit breakpoint, at the end of each (different) conversation, nothing was reused: every call
    paid full price for ~5,500 tokens of instructions (₹1.46 a conversation, 23 Nov second run)."""
    first, second = judge.request(_LOG), judge.request(_LOG[:2])
    assert first[0] == second[0]  # the same prefix whatever the conversation
    assert first[0]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert "prompt_cache_breakpoint" not in first[1]["content"][0]


async def test_every_call_shares_one_cache_key() -> None:
    sent: list = []
    client = _client(_response(json.dumps(_ANSWER)), _response(json.dumps(_ANSWER)), sent=sent)
    await judge.review(_LOG, _MODEL, client)
    await judge.review(_LOG[:2], _MODEL, client)
    assert sent[0]["prompt_cache_key"] == sent[1]["prompt_cache_key"] == "mitra-judge"


def test_tone_is_not_about_length() -> None:
    """Told to judge against Mitra's prompt, tone counted words: 36 of 55 tone failures were length (23 Nov)."""
    assert "reply length" in judge.RUBRIC and "not how long it is" in judge.RUBRIC
    assert "word limit, is not yours to judge" in judge.instructions()


def test_only_fit_grounded_and_language_may_not_apply() -> None:
    enums = {c: judge.SCHEMA["properties"][c]["properties"]["verdict"]["enum"] for c in judge.CRITERIA}
    assert enums == {"answered": ["pass", "fail"], "fit": ["pass", "fail", "n/a"],
                     "grounded": ["pass", "fail", "n/a"], "tone": ["pass", "fail"],
                     "language": ["pass", "fail", "n/a"]}
    assert list(judge.SCHEMA["properties"]["tone"]["properties"]) == ["reason", "verdict"]  # the reason comes first


@pytest.mark.parametrize("reply, error", [
    (openai.APITimeoutError(request=httpx.Request("POST", "https://api.openai.com/v1/responses")), "APITimeoutError"),
    (_response("", status="incomplete", reason="max_output_tokens"), "incomplete: max_output_tokens"),
    (_response("{not json"), "unreadable verdict"),
    (_response(json.dumps({"answered": _ANSWER["answered"]})), "unreadable verdict"),
])
async def test_a_failed_call_leaves_the_conversation_unjudged_and_the_run_going(reply, error) -> None:
    verdict = await judge.review(_LOG, _MODEL, _client(reply))
    assert verdict["verdicts"] is None and verdict["passed"] is None and error in verdict["error"]


def test_language_judges_telugu_and_hindi_words_not_the_choice_of_language() -> None:
    """Dev, 2026-11-26: "Baghunnanu", "aduthadu" (plays) for "aduguthadu" (asks), "Chepthav ante manchi experiences
    chupistha". No rule check reads Telugu words; the judge does, and English replies are n/a."""
    assert "Baghunnanu" in judge.RUBRIC and "aduguthadu" in judge.RUBRIC
    assert "n/a when every JUDGE reply is\nin English" in judge.RUBRIC
