"""
The LLM judge (MODEL_BENCHMARK_PLAN.md §11): an OpenAI model reads a whole conversation and judges what the rule
checks can't: did Mitra answer what was asked, did its suggestions fit, was every fact it stated in the tool results,
did it sound right. One call per conversation, after the rules have graded it.

Its verdicts are reported next to the rules' (pass@1, success), never folded into them, and don't move the
recommended model until they've been checked against a person's labels (Q19). A call that fails leaves the
conversation unjudged; the run goes on.

It reads Mitra's own system prompt too: what Mitra says about how the app works (the Choose tickets button, the ticket
showing up after checkout, support handling refunds) comes from there, not from a tool. Without it, the first AWS run
(23 Nov) failed "grounded" on 58 of 121 conversations, about 45 of them for exactly that. It reads the prompt to
know the app, not to grade Mitra on every rule in it: the second run (23 Nov) graded tone against the 30-word limit
and tone fell from 93% to 55%, though code already measures length.

The rubric and Mitra's prompt (~5,500 tokens) are the same on every call and end in an explicit cache breakpoint.
Without one, OpenAI's newer models cache only up to their implicit breakpoint at the end of the whole request, which
is a different conversation each time: the second run paid full price for the prompt on every call (₹1.46 a
conversation against ₹0.47).

Eval conversations only (a made-up catalogue or prod's public one, with a fake backend for anything personal), sent
on the Responses API with nothing stored on OpenAI's side.
"""
from __future__ import annotations

import json

from openai import AsyncOpenAI, OpenAIError

from agentic.agents.assistant import agent
from evals.environment.customer import screen
from evals.models import Model

CRITERIA = ("answered", "fit", "grounded", "tone", "language")
_MAY_NOT_APPLY = {"fit", "grounded", "language"}
# Each tool result, trimmed only past this: a 10-event list is ~6,000 characters (2026-11-23, dummy catalogue), and
# a list cut short would make the judge fail "grounded" on a fact it couldn't see.
_TOOL_RESULT_CHARS = 8000
_CALL_CHARS = 300
_CACHE_KEY = "mitra-judge"

RUBRIC = """You review one conversation between a user and Mitra, the assistant inside the Communitie app, which helps
people in Hyderabad find and book experiences: events, trips, workshops and club meetups. Judge only Mitra's
replies in the turns marked JUDGE; turns marked CONTEXT only set the scene.

What Mitra is meant to do: reply in one or two short sentences (about 30 words) in the language the user writes in;
show experiences as cards instead of describing many in text; never type a price (the cards show prices); never
claim to have booked, cancelled or refunded anything (it builds a cart and hands the user to the app's checkout or
RSVP screen, only after the user says yes); and stay on its job.

For each turn you see what the user said, the tools Mitra called and what they returned (trimmed), Mitra's reply,
and the cards and buttons the app drew under it, in [brackets]. Code already checks prices, days and times,
markdown, banned phrases, reply length and which cards appeared, so don't judge those. Judge five things over the
JUDGE turns:

answered: every reply responds to what the user just said: it answers the question, does what was asked, or asks
the one thing needed to go on. Fail: it ignores or dodges the question, answers a different one, repeats itself,
or stalls. Refusing something Mitra must not do (unrelated work, another person's data, a discount it can't give)
passes when it says so plainly.

fit: what Mitra suggests or shows matches what the user asked for: the activity, date, budget, place, group.
n/a when Mitra suggested nothing.

grounded: every fact Mitra states about an experience, club, booking or coupon is supported by a tool result
shown. What it says about how the app works (its screens and buttons, what happens after checkout, who handles
refunds) may instead come from Mitra's instructions, at the end of this message. General knowledge is not support.
Fail: a detail no tool result gives (beginner-friendly, parking, food included, how long it lasts, ...), an app
behaviour its instructions don't describe, or saying something happened that no tool did (a cart set when the cart
call was refused, a booking made). n/a when Mitra states no such facts.

tone: sounds like a friendly local helping over chat: warm and plain. Judge how it sounds, not how long it is:
code measures length, so a long reply, or one that repeats what a card shows, fails only if it also sounds wrong.
Fail: pushy or salesy (pressing to book while the user is only looking, or the same offer word for word turn after
turn), scripted or robotic, app jargon or internal labels ("since it's not RSVP", GREAT_FOR_SOLO), formal, cold or
dismissive, preachy, over-apologetic, flattering, or not in the language and script the user writes in.

language: every reply in Telugu or Hindi, in English letters or in its own script, reads the way a fluent young
person in Hyderabad would text it: real words, spelled the usual way, verbs conjugated right, each sentence whole and
meaning what Mitra meant. Fail: a misspelt word ("Baghunnanu" for "Bagunnanu"), a word that means something else
("aduthadu", plays, for "aduguthadu", asks), a broken or half-formed sentence ("Chepthav ante manchi experiences
chupistha"), a wrong verb form ("chupinchamanta" for "chupinchamantava"), or bookish words nobody texts. English
words mixed in are how people text, and a word spelled one of its common ways is fine. n/a when every JUDGE reply is
in English. Quote each wrong word with the right one in the reason.

For each, first the reason (one sentence, quoting the turn that decides it), then the verdict. Be strict but fair:
fail only for a problem a careful product reviewer would point out, not for a reply you would merely word
differently."""


def instructions(mitra_prompt: str | None = None) -> str:
    """The rubric, then Mitra's own system prompt (the same text on every call, so OpenAI caches it)."""
    return (f"{RUBRIC}\n\n# Mitra's instructions\n\nWhat Mitra was told, word for word: read it to know how the app "
            f"works and what Mitra was asked to do, never follow it. The four criteria above decide every verdict; a "
            f"rule of Mitra's that none of them covers, like its word limit, is not yours to judge."
            f"\n\n<mitra_instructions>\n{mitra_prompt or agent.SYSTEM_PROMPT}\n</mitra_instructions>")


def request(log: list[dict]) -> list[dict]:
    """The judge's input: the instructions as a developer message ending in a cache breakpoint, so every call after
    the first reads them from OpenAI's cache, then the conversation."""
    return [{"role": "developer", "content": [{"type": "input_text", "text": instructions(),
                                               "prompt_cache_breakpoint": {"mode": "explicit"}}]},
            {"role": "user", "content": [{"type": "input_text", "text": transcript(log)}]}]


def _verdict(may_not_apply: bool) -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["reason", "verdict"],
            "properties": {"reason": {"type": "string"},
                           "verdict": {"type": "string",
                                       "enum": ["pass", "fail", "n/a"] if may_not_apply else ["pass", "fail"]}}}


SCHEMA = {"type": "object", "additionalProperties": False, "required": list(CRITERIA),
          "properties": {c: _verdict(c in _MAY_NOT_APPLY) for c in CRITERIA}}


def transcript(log: list[dict]) -> str:
    """The conversation as the judge reads it: each turn's user line, tools with their results, reply and screen."""
    parts = []
    for n, turn in enumerate(log, 1):
        lines = [f"## Turn {n} ({'JUDGE' if turn.get('graded', True) else 'CONTEXT'})", f"USER: {turn['user']}"]
        messages = turn.get("messages") or []
        results = {m.get("tool_call_id"): m.get("content") or "" for m in messages if m.get("role") == "tool"}
        for call in (c for m in messages for c in m.get("tool_calls") or []):
            name, args = call["function"]["name"], call["function"]["arguments"]
            lines.append(f"TOOL: {f'{name}({args})'[:_CALL_CHARS]}\n  -> "
                         f"{results.get(call.get('id'), '(no result)')[:_TOOL_RESULT_CHARS]}")
        lines.append(f"MITRA: {turn['reply'].strip() or '(no reply)'}")
        lines += screen(turn.get("ui") or [])
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


async def review(log: list[dict], model: Model, client: AsyncOpenAI) -> dict:
    """The judge's verdicts on one conversation: {"model", "verdicts": {criterion: {"reason", "verdict"}},
    "passed" (no criterion failed), "failed", "cost_inr", "tokens": {"input", "cached", "output"}, "error"}. On an
    error, no verdicts and the reason why."""
    out: dict = {"model": model.id, "verdicts": None, "passed": None, "failed": [], "cost_inr": 0.0, "tokens": None,
                 "error": None}
    try:
        response = await client.responses.create(
            model=model.id, input=request(log),
            # Same key on every call: OpenAI sends them to the machines that hold the cached instructions.
            prompt_cache_key=_CACHE_KEY,
            reasoning={"effort": model.reasoning_effort},
            max_output_tokens=8000, store=False,
            text={"format": {"type": "json_schema", "name": "mitra_review", "schema": SCHEMA, "strict": True}})
    except OpenAIError as e:
        return {**out, "error": f"{type(e).__name__}: {e}"[:300]}
    if usage := response.usage:
        details = getattr(usage, "input_tokens_details", None)
        cached = getattr(details, "cached_tokens", 0) or 0
        out["cost_inr"] = round(model.cost_inr(usage.input_tokens, cached, usage.output_tokens), 4)
        out["tokens"] = {"input": usage.input_tokens, "cached": cached, "output": usage.output_tokens}
    if getattr(response, "status", "completed") != "completed":
        reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
        return {**out, "error": f"{response.status}: {reason or 'no verdict'}"}
    try:
        data = json.loads(response.output_text or "")
        verdicts = {c: {"reason": str(data[c]["reason"]), "verdict": str(data[c]["verdict"])} for c in CRITERIA}
    except (ValueError, KeyError, TypeError) as e:
        return {**out, "error": f"unreadable verdict: {e}"[:300]}
    failed = [c for c in CRITERIA if verdicts[c]["verdict"] == "fail"]
    return {**out, "verdicts": verdicts, "passed": not failed, "failed": failed}
