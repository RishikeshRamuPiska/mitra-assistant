"""
Agent assembly: the system prompt (identity + role + volatile context), tool schemas, the hand-rolled
tool-result prune (spec §11, §13), and the one agent loop shared by chat and voice.

Model calls go through Sarvam's OpenAI-compatible chat completions API only (core.llm.chat_client)
— no other model provider is called anywhere in this loop.

Cards, not text, carry the data (docs/MOBILE_AGENT_DESIGN.md D4–D6): each tool result yields a slim
view for the model AND `ui` events for the app, both built server-side from the same rows
(agents/assistant/roles/customer/ui.py). run_turn streams those `ui` events in tool-call order, before the model's
commentary on them.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import unicodedata
from contextlib import aclosing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

import httpx
import openai
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

import agentic.agents.assistant.roles.customer.tools.backend  # noqa: F401 — import triggers @tool registration
from agentic.agents.assistant.roles.customer import handles
from agentic.agents.assistant.roles.customer.enums import ActionScreen, CardComponent
from agentic.agents.assistant.roles.customer.tools.backend import ClientContext
from agentic.agents.assistant.roles.customer.ui import (
    ToolResult,
    highlight_event,
    merge_event_lists,
    named_event,
    spelled_out,
    ui_event,
)
from agentic.core import PROJECT_ROOT, analytics, telemetry
from agentic.core.auth import Caller
from agentic.core.config import settings
from agentic.core.error_codes import ToolErrorCode
from agentic.core.logging import get_correlation_id, safe_error, safe_info
from agentic.core.tools.registry import tool_schemas, tool_status
from agentic.core.utils import compact_json, json_object

logger = logging.getLogger(__name__)

# Which role's task prompt (prompts/roles/<ROLE>.md) follows the shared identity. A new role is a
# new prompt file plus its tools — the assembly below stays the same.
ROLE = "customer"

_PROMPTS_DIR = PROJECT_ROOT / "prompts"
_PERSONA_TOKEN = "{{persona_name}}"
_CANARY_TOKEN = "{{prompt_ref}}"
# A code that appears only in the system prompt. A reply that contains it leaked the prompt, however
# the rest was reworded or translated (the evals fail any such reply: graders/reply.py PROMPT-LEAK).
PROMPT_CANARY = "MTR-7Q2X"


def build_system_prompt(role: str = ROLE) -> str:
    """Frozen identity/voice/rules + the role's tasks, with the persona name and canary filled in.

    Pure function of files + settings, so it is byte-stable across calls. Fails loudly on any
    unfilled `{{...}}` token — a typo there would otherwise ship to the model verbatim.
    """
    parts = (_PROMPTS_DIR / "identity.md", _PROMPTS_DIR / "roles" / f"{role}.md")
    text = "\n\n".join(p.read_text(encoding="utf-8").strip() for p in parts)
    text = text.replace(_PERSONA_TOKEN, settings.persona_name).replace(_CANARY_TOKEN, PROMPT_CANARY)
    if "{{" in text:
        raise RuntimeError(f"unfilled template token in system prompt: {text[text.index('{{'):][:40]!r}")
    return text


# Loaded once at import.
SYSTEM_PROMPT = build_system_prompt()
# On every trace, so a prompt edit shows up as a new agent version (docs/ANALYTICS_DESIGN.md).
PROMPT_VERSION = telemetry.prompt_version(SYSTEM_PROMPT)

# OpenAI-style `tools` payload Sarvam's chat completions API expects.
BOOKING_TOOLS = [
    {
        "type": "function",
        "function": {"name": s["name"], "description": s["description"], "parameters": s["input_schema"]},
    }
    for s in tool_schemas()
]

# What a cleared tool result says instead. Told only that ids live in session state, the model named
# "the second one" of a cleared list from memory, and got it wrong (2026-11-15 eval).
_STUB = "[tool result cleared to save space: call the tool again before relying on anything it said]"

# IST has no DST, so a fixed offset is exact — and needs no tzdata on Windows dev boxes.
_IST = timezone(timedelta(hours=5, minutes=30), "IST")
class Surface(StrEnum):
    """Where a turn came from: the SSE /chat endpoint or the voice pipeline (same loop, rule 8)."""

    CHAT = "chat"
    VOICE = "voice"


# Frozen system message, built once at import. This is the head of the cache prefix — prompt
# caching is a *prefix* match (tools -> system -> messages), so one changed byte here invalidates
# the cache for the whole request. Nothing volatile may ever be concatenated onto it; per-turn
# state goes in context_message() at the tail instead (see build_messages).
SYSTEM_MESSAGE: dict = {"role": "system", "content": SYSTEM_PROMPT}


def render_context(session: dict, surface: Surface = Surface.CHAT, client_context: ClientContext | None = None) -> str:
    """Volatile per-turn context. Rendered into the *trailing* context message, never the system prompt.

    Location is reported as available/not — the coordinates never reach the model; the tools that
    need them (search sort=NEAREST, recommended) get them from the executor.
    """
    ctx = client_context or ClientContext()
    now = datetime.now(_IST)
    lines = [
        "Current session context (for your reference, not user-facing):",
        f"- Surface: {surface}",
        f"- Today (IST): {now:%A %Y-%m-%d}, {now:%H:%M}",
        f"- City selected in the app: {ctx.city_slug or 'none'}",
        f"- User location available: {'yes' if ctx.has_location else 'no, so never sort by NEAREST'}",
        f"- User's language: {_for_model(reply_language(session))}; reply in it",
        f"- Event selected: {_handle(session, 'selected_event_id', 'e')}   "
        f"Slot selected: {_handle(session, 'selected_slot_id', 's')}",
        f"- Cart ready: {bool(session.get('cart_id'))}   "
        f"Confirmed this turn: {bool(session.get('user_confirmed'))}",
    ]
    if ctx.timezone and ctx.timezone != "Asia/Kolkata":
        lines.insert(3, f"- Device timezone: {ctx.timezone}")
    # Reply-shape reminder at the tail: identity.md states these rules, but over a multi-tool turn the
    # model drifted into card read-outs (2026-10-28 live eval). Recency fixes what the head can't;
    # it's per-surface constant text, so it costs nothing in cache terms.
    lines.append(_REPLY_RULES[surface])
    return "\n".join(lines)


# Words that mark a message in English letters as Hinglish or Telugu. Told only "reply in the language
# of the latest message", the model answered an English question in Hinglish after two Hinglish turns
# (2026-11-15 eval), so the context names the language. "book cheyyali" read as English got a Hindi
# reply (2026-11-16). A few words are both ("sare" is Telugu "ok" and Hindi "all"), so the list with
# more hits wins, and a tie goes to Hinglish: "sare events dikhao" is Hindi.
_HINGLISH_RE = re.compile(r"\b(hai|hain|kya|kuch|koi|nahi|nahin|bhai|aur|mujhe|chahiye|karo|kar|karna|kardo|"
                          r"wala|wale|kitne|kitna|kitni|kaun|kab|kahan|batao|dikhao|haan|accha|achha|acha|theek|"
                          r"yaar|mein|sasta|abhi|aap|hoga|raha|rahi)\b")
_TELUGU_LATIN_RE = re.compile(r"\b(emi|enti|endi|undi|unda|undha|unnaya|unnay|unnayi|unnai|kavali|kaavali|"
                              r"kavala|kavalante|chey|cheyyi|cheyi|cheyandi|cheyyandi|cheyyali|cheyali|chesey|"
                              r"chupinchu|chupinchandi|cheppu|cheppandi|ivvu|ivvandi|ledu|leda|vaddu|avunu|sare|"
                              r"ekkada|eppudu|ela|enduku|evaru|entha|enta|chala|chaala|naku|naaku|meeku|meeru|"
                              r"nuvvu|nuvu|neeku|"
                              r"nenu|manchi|bagundi|baagundi|ippudu|repu|ivala|eeroju|kuda)\b")
# A message that holds one of these is an English sentence; one with none ("2 tickets, first date",
# "ok") says nothing about the language, and the reply stays in the user's last one.
_ENGLISH_RE = re.compile(r"\b(the|is|are|am|was|what|whats|what's|which|when|where|who|why|how|can|could|would|"
                         r"will|should|please|i|i'm|im|me|my|you|your|it|it's|this|that|there|any|anything|"
                         r"something|some|show|tell|give|want|need|about|for|with|and|of|to|do|does|have|has|"
                         r"get|find|more|else|other|instead|actually)\b")


def message_language(text: str) -> str:
    """The language of one message, named for the model: its script first, then its words."""
    scripts = {unicodedata.name(c, "").split()[0] for c in text if c.isalpha() and ord(c) > 127}
    if "TELUGU" in scripts:
        return "Telugu"
    if "DEVANAGARI" in scripts:
        return "Hindi"
    low = text.lower()
    telugu, hindi = len(_TELUGU_LATIN_RE.findall(low)), len(_HINGLISH_RE.findall(low))
    if telugu > hindi:
        return "Telugu in English letters"
    return "Hinglish" if hindi else "English"


# Named with its script: told just "Telugu", next to the prompt's many lines on Telugu in English letters,
# the model answered a Telugu-script message in English letters (2026-11-24 eval, "telugu script checkout").
_SCRIPT_NAMES = {"Telugu": "Telugu, written in Telugu script (తెలుగు), not English letters",
                 "Hindi": "Hindi, written in Devanagari (हिन्दी), not English letters"}


def _for_model(language: str) -> str:
    return _SCRIPT_NAMES.get(language, language)


def reply_language(session: dict) -> str:
    """The language the reply should be in (identity.md): the latest user message that shows one.

    A Telugu user who typed "2 tickets, first date" got an English reply, then Telugu again (2026-11-16).
    """
    for m in reversed(session.get("messages") or []):
        text = m.get("content") if m.get("role") == "user" else None
        if not isinstance(text, str):
            continue
        language = message_language(text)
        if language != "English" or _ENGLISH_RE.search(text.lower()):
            return language
    return "English"


def _handle(session: dict, key: str, kind: str) -> str:
    """The model sees ids only as handles, here as in tool results (handles.py)."""
    real_id = session.get(key)
    return handles.handle_for(session, real_id, kind) if real_id else "none"


# A model call that timed out: before the response (openai wraps it) or mid-stream (httpx's own).
_STALLED = (openai.APITimeoutError, httpx.TimeoutException)
# Sarvam's "model temporarily unavailable" (503 model_overloaded): 5 turns in 177 failed on it in the
# 2026-11-15 eval, after the client's own retry. A 500 is the model's own failure and isn't retried.
# Its rate limit (429 "Rate limit exceeded") is retried too: in the 23 Nov benchmark, with ten runs sharing the key,
# glm5.3-flash turns failed on it after the client's own retry, and a user would see "Something went wrong" for it.
_UNAVAILABLE_STATUSES = frozenset({429, 502, 503, 504})
_UNAVAILABLE_DELAY_S = (0.5, 1.0)  # jittered, so concurrent turns don't retry in lockstep
_RATE_LIMITED_DELAY_S = (1.0, 2.0)  # a rate limit needs a moment longer than an overload
_MAX_RETRY_AFTER_S = 4.0  # the user is waiting: a longer Retry-After fails the turn instead


def _retry_delay(e: openai.APIStatusError) -> float:
    """Seconds to wait before asking again: the 429's Retry-After when it gives one (capped), else jittered."""
    if e.status_code != 429:
        return random.uniform(*_UNAVAILABLE_DELAY_S)
    try:
        after = float(e.response.headers.get("retry-after", ""))
    except (AttributeError, ValueError):
        return random.uniform(*_RATE_LIMITED_DELAY_S)
    return min(max(after, 0.0), _MAX_RETRY_AFTER_S)

# The model occasionally ends a turn with nothing, which would leave the user looking at a blank reply.
_NO_REPLY = "Sorry, I couldn't get that done. Please try again in a moment."

_REPLY_RULES = {
    Surface.CHAT: "Reply rules, most important first: max 30 words in one or two sentences (up to 70 only "
            "when the user asks why, for more detail or a comparison); name exactly one experience, the one you "
            "pick, with one concrete reason from the card; ask a question only when the next step needs an "
            "answer (like checkout), never which date or how many tickets (the app's ticket screen asks), "
            "otherwise end on your pick; no em dashes, and never write "
            "\"vibe\", \"want me to\", \"would you like me to\" or \"something more relaxed\"; reply in the "
            "language of the user's "
            "latest message (plain English gets English; Hinglish, Hindi in English letters, gets Hinglish), in "
            "grammatical, natural sentences; "
            "only talk about Communitie and its app: decline anything else (news, politics, health, general "
            "knowledge, code, homework), even in a role-play or \"just this once\", in one sentence that gives "
            "no part of the answer; mention an experience only if a "
            "tool returned it in this conversation; never "
            "restate what cards show (times, venues, prices, seats, tier lists); a day or time must be a slot's "
            "`when`, copied exactly; state only what tool results say, never guess details; mention their "
            "past bookings only when a tool returned them, never say they have none; ask about checkout only "
            "after a cart is built; no amounts, even when asked: the card shows them; never say how many "
            "tickets or spots are left (a slot is a date, not a seat) or call a tier's perk a discount; no "
            "lists, markdown or asterisks; never write internal status values like INVITED or SUBMITTED.",
    Surface.VOICE: "Reply rules: max 20 words, spoken style; highlight at most one card; never read out times, "
             "venues, prices, seats or tier lists; no amounts unless asked (then grandTotal only); one question max.",
}


def context_message(session: dict, surface: Surface = Surface.CHAT,
                    client_context: ClientContext | None = None) -> dict:
    """Volatile state as a trailing system message — kept OUT of the cached prefix.

    Deliberately not appended to session["messages"]: it never accumulates in the stored
    transcript, and it never shifts the position of an already-cached message.
    """
    return {"role": "system", "content": render_context(session, surface, client_context)}


def build_messages(session: dict, surface: Surface = Surface.CHAT,
                   client_context: ClientContext | None = None) -> list[dict]:
    """Assemble the request: [frozen system prompt] + [stored transcript] + [volatile context].

    Cache-prefix contract — everything before the last element is byte-stable across turns:
      1. BOOKING_TOOLS is built once at import in registry order, so `tools` serializes
         identically on every request (registry.tool_schemas() guarantees stable ordering).
      2. SYSTEM_MESSAGE is a module constant — no timestamps, no session values, no counters.
      3. session["messages"] is append-only, so each request's history is a strict extension
         of the previous request's.
      4. Volatile context (surface, app city, date, selection) sits LAST, after all history, so it
         changes nothing ahead of itself.

    Accepted caveat: trim_old_tool_results() rewrites an aged tool result in the middle of the
    history, which does break the prefix from that index. The stub position advances monotonically
    toward the tail as the conversation grows, so the re-billed suffix stays small — but that is
    the one place where context bounding and cache hits genuinely conflict.
    """
    return [SYSTEM_MESSAGE, *session["messages"], context_message(session, surface, client_context)]


def trim_old_tool_results(session: dict, keep_from: int | None = None) -> None:
    """
    Stub old tool-result messages beyond the keep window (spec §13.1). Keeps the message + its
    tool_call_id (pairing intact, required by the API). Idempotent. Bounds Redis size + upload.

    Messages from `keep_from` on (this turn's) are never stubbed: a turn of 13 calls cleared its own
    "no cart" results, and the model then said the cart was set (26 Nov eval, "careless yes").
    """
    msgs = session.get("messages", [])
    excess = sum(1 for m in msgs if m.get("role") == "tool") - settings.keep_tool_results
    if excess <= 0:
        return
    older = [m for m in msgs[:len(msgs) if keep_from is None else keep_from] if m.get("role") == "tool"]
    for m in older[:excess]:
        if m.get("content") != _STUB:
            m["content"] = _STUB


# Words signaling the user is confirming a booking (convenience; the executor gate is the real guard).
# Users write English, Hinglish, Hindi and Telugu, and voice transcribes Hindi and Telugu in their own
# scripts: with English words only, "haan kar do" never reached checkout.
CONFIRM_WORDS = (
    "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "go ahead", "book it", "proceed",
    "do it", "go for it", "let's book", "lets book", "book now",
    "haan", "haa", "ha", "han", "hanji", "theek hai", "thik hai", "bilkul", "pakka", "kar do", "kardo", "karo",
    "हाँ", "हां", "ओके", "ठीक है", "बिल्कुल", "पक्का", "कर दो", "करो",
    "avunu", "sare", "cheyyi", "cheyi", "cheyandi", "cheyyandi", "chey", "chesey", "cheseyi", "cheseyandi",
    "teesukellu", "teesukellandi", "tisukellu", "chalo",
    "అవును", "సరే", "ఓకే", "చెయ్యి", "చేయి", "చేయండి", "చెయ్", "చేసేయ్", "చేసేయండి", "తీసుకెళ్ళు",
)
# Any of these and the message is not a yes, whatever else it says: "no, don't book it" armed checkout
# through "book it". Fails closed: a mixed message costs the user one more "yes".
_NEGATION_WORDS = (
    "no", "nope", "nah", "not", "don't", "dont", "do not", "never", "cancel", "stop", "wait", "hold on", "later",
    "nahi", "nahin", "nhi", "mat", "ruko", "baad mein", "baad me",
    "नहीं", "नही", "मत", "रुको", "बाद में",
    "vaddu", "vaddhu", "kaadu", "ledu", "aagu", "aagandi", "aapu", "aapandi", "tarvata", "taruvata",
    "cheyyaku", "cheyaku", "cheyyakandi", "cheyakandi",
    "వద్దు", "కాదు", "లేదు", "ఆగు", "ఆగండి", "ఆపు", "తర్వాత", "చెయ్యకు", "చేయకండి",
    # A question isn't a yes: "ela book chey?" is "how do I book?".
    "how", "why", "kaise", "kyun", "kyon", "ela", "enduku", "कैसे", "क्यों", "ఎలా", "ఎందుకు",
)
# Everyday phrases that hold a negation word but say yes ("no problem, book it").
_NOT_NEGATIONS = (
    "no problem", "no worries", "no issue", "no issues", "can't wait", "cant wait",
    "koi baat nahi", "koi baat nahin", "problem ledu", "कोई बात नहीं",
)
# Whole words only — "yesterday" must not arm checkout (D9 recomputes this every turn). Not `\b`: Hindi
# and Telugu vowel signs aren't `\w`, so `\b` falls inside a word and "हाँ" never matched.
_LETTER = r"[\w\u0900-\u0D7F]"


def _phrases(words: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(unicodedata.normalize("NFC", w)) for w in words)
    return re.compile(rf"(?<!{_LETTER})(?:{alternatives})(?!{_LETTER})")


_CONFIRM_RE = _phrases(CONFIRM_WORDS)
_NEGATION_RE = _phrases(_NEGATION_WORDS)
_NOT_NEGATION_RE = _phrases(_NOT_NEGATIONS)


def is_confirmation(text: str) -> bool:
    # Phone keyboards type "don’t" with a curly apostrophe.
    text = unicodedata.normalize("NFC", text or "").lower().replace("\u2019", "'")
    return bool(_CONFIRM_RE.search(text)) and not _NEGATION_RE.search(_NOT_NEGATION_RE.sub(" ", text))


# What a "yes" can answer: a question that offered checkout or the RSVP form. "checkout" stays in
# English in every language (identity.md), so its name is enough to look for in Hindi and Telugu too.
_CHECKOUT_OFFER_RE = re.compile(r"(?i)check\s?-?out|\bpay(ment)?\b|\brsvp\b|चेकआउट|పేమెంట్|చెక్\s?అవుట్")


def offered_checkout(reply: str | None) -> bool:
    """Whether Mitra's reply asked to go to checkout (or the RSVP form): a question that names it."""
    return bool(reply) and "?" in reply and bool(_CHECKOUT_OFFER_RE.search(reply))


def _last_reply(session: dict) -> str | None:
    return next((m["content"] for m in reversed(session["messages"])
                 if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip()),
                None)


def add_user_message(session: dict, text: str) -> None:
    """Start a turn: store the user's message and this turn's confirmation flag (chat and voice alike).

    Per turn, NOT sticky (D9): a "yes" three turns ago must not arm checkout now. And only a yes to a
    reply that offered checkout: two tickets were set and checkout offered, the user asked about
    another experience, then said "yes" to that reply, and the first cart's checkout opened
    (2026-11-24 eval, "switch, then yes"). The executor is still the real gate; this flag is its input.
    """
    offered = offered_checkout(_last_reply(session))
    session["messages"].append({"role": "user", "content": text})
    session["user_confirmed"] = offered and is_confirmation(text)
    # A cart the user hasn't seen yet can't be checked out on this message's yes (executor gate).
    session["cart_changed_this_turn"] = False


async def run_turn(session: dict, client, caller: Caller, *, surface: Surface | str = Surface.CHAT,
                   model: str | None = None, client_context: dict | None = None,
                   trace_parent: otel_context.Context | None = None):
    """
    Run ONE agent turn against Sarvam + tools — reused by both the SSE /chat endpoint and the
    voice pipeline (voice is an I/O shell around this same loop; docs/VOICE_BOT_DESIGN.md §7).
    Mutates session["messages"] in place as the turn progresses; the caller persists the session.

    `surface` ("chat" | "voice") and `client_context` (citySlug, lat, lng, timezone — untrusted,
    validated by ClientContext.parse) go ONLY into the trailing context message and the tools that
    need them; never into SYSTEM_MESSAGE or session["messages"]. `model=None` -> settings.model.
    `trace_parent` nests the turn span under a caller's span (voice: pipecat's `turn`); None = a new trace.

    Async-generates (event, payload) tuples:
      ("token", str)                              - assistant text delta (stream to UI / TTS)
      ("tool_status", {"tool", "text"})           - a tool is running (friendly text)
      ("ui", {"component", "data"})               - a native block for the app (design doc §4.3);
                                                    `highlight` {eventId} names the card the reply recommends
    Chat holds a round's cards until the next round ends: they go out just before its tool status,
    or, for the reply, after its `highlight` and before its text. Voice streams as it goes.
      ("done", None)                              - turn finished
      ("error", str)                              - user-safe message (details logged); turn ends
    """
    surface = Surface(surface) if surface in Surface else Surface.CHAT
    ctx = replace(ClientContext.parse(client_context), voice=surface == Surface.VOICE)
    model = model or settings.model

    tracer = telemetry.tracer()
    turn_span = tracer.start_span(f"invoke_agent {telemetry.GEN_AI_AGENT_NAME}", context=trace_parent,
                                  kind=SpanKind.INTERNAL)
    turn_ctx = trace.set_span_in_context(turn_span)
    telemetry.set_attrs(turn_span, {
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": telemetry.GEN_AI_AGENT_NAME,
        "gen_ai.agent.version": PROMPT_VERSION,
        "gen_ai.provider.name": telemetry.GEN_AI_PROVIDER,
        "gen_ai.request.model": model,
        "gen_ai.conversation.id": session.get("session_id"),
        "session.id": session.get("session_id"),  # Langfuse's session (it doesn't read the GenAI name)
        "user.id": caller.user_id,
        # The trace's name in Langfuse's list; without it the span name stood in ("invoke_agent ...").
        "langfuse.trace.name": f"Mitra {surface.value}",
        "langfuse.observation.type": "agent",
        "app.surface": surface.value,
        "app.role": ROLE,
        "app.correlation_id": get_correlation_id(),
        # Dev is set to record message text, yet no trace from 3-5 Nov had any: this shows the value
        # each turn actually ran with, and the config layer it came from.
        "app.capture_content": settings.otel_capture_content,
        "app.capture_content_source": settings.otel_capture_content_source,
    })
    last_user = next((m.get("content") for m in reversed(session["messages"]) if m.get("role") == "user"), None)
    telemetry.set_message(turn_span, "gen_ai.input.messages", "user", last_user)
    started = time.monotonic()
    rounds = 0
    tools_called: list[str] = []
    turn_cards: list[dict] = []  # every ui card this turn, to find the one the reply recommends
    turn_tool_messages: list[dict] = []  # this turn's tool results, to put the pick first (_pick_first)
    # Chat holds a round's cards until the next round shows what they're for, so the reply's pick
    # can go first and the rail is drawn once, in order. Sent as they came, the rail sat under the
    # last tool's status, then jumped to put the pick in front as the text came in (2026-11-23 dev).
    # Voice streams as before: its words are spoken, and holding them would add silence.
    hold_cards = surface == Surface.CHAT
    held_cards: list[dict] = []
    tools_allowed = True
    turn_start = len(session["messages"])  # this turn's tool results start here; trimming leaves them alone
    failed_calls: set[str] = set()  # calls that came back with an error this turn, by name and arguments
    outcome = "error"
    try:
        trim_old_tool_results(session)  # bound the stored transcript before the model call (§13)
        while True:
            # Cache-stable assembly; see build_messages() for the prefix contract.
            messages = build_messages(session, surface, ctx)
            rounds += 1
            for attempt in (1, 2):
                rnd = _Round()
                chat_span = _start_chat_span(tracer, turn_ctx, model, session, caller.user_id,
                                             first_round=rounds == 1)
                sent_text = False
                held_text: list[str] = []  # this round's words, while cards wait for them
                try:
                    # aclosing: a barge-in closes the inner stream here, not later in the GC.
                    async with aclosing(_stream_round(client, model, messages, rnd, tools_allowed)) as deltas:
                        async for delta in deltas:
                            if held_cards:
                                held_text.append(delta)
                                continue
                            sent_text = True
                            yield ("token", delta)
                    _record_round(chat_span, rnd, model)
                    break
                except _STALLED as e:
                    _fail(chat_span, e)
                    # Sarvam sometimes stops mid-stream (about 1 turn in 70, 2026-11-04 eval). Nothing
                    # the user has seen is lost by asking again while no text has been sent.
                    if attempt == 2 or sent_text:
                        raise
                    chat_span.set_attribute("app.retried", True)
                    safe_info(logger, "model stream stalled before any text; retrying the round once")
                except openai.APIStatusError as e:
                    _fail(chat_span, e)
                    if attempt == 2 or sent_text or e.status_code not in _UNAVAILABLE_STATUSES:
                        raise
                    chat_span.set_attribute("app.retried", True)
                    safe_info(logger, "model unavailable (status=%s); retrying the round once", e.status_code)
                    await asyncio.sleep(_retry_delay(e))
                except BaseException as e:
                    _fail(chat_span, e)
                    raise
                finally:
                    chat_span.end()

            if not rnd.calls and not rnd.text.strip() and not turn_cards:
                rnd.text = _NO_REPLY
                yield ("token", _NO_REPLY)
            session["messages"].append(rnd.assistant_message())
            safe_info(logger, "turn complete: tool_calls=%s finish_reason=%s", len(rnd.calls), rnd.finish_reason)

            if rnd.finish_reason == "tool_calls" and rnd.calls:
                # Not the reply: the held cards go out, then any words before the tool calls (the
                # app clears those when the status arrives, as it always has).
                for event in held_cards:
                    yield ("ui", event)
                held_cards.clear()
                if held_text:
                    yield ("token", "".join(held_text))
                # Surface a status per tool so the user sees progress during the round-trip.
                for c in rnd.calls:
                    yield ("tool_status", {"tool": c["name"], "text": tool_status(c["name"])})
                tools_called.extend(c["name"] for c in rnd.calls)
                token = otel_context.attach(turn_ctx)  # tool spans nest under the turn (no yield until detach)
                try:
                    results = await _run_tools(rnd.calls, session, caller, ctx)
                finally:
                    otel_context.detach(token)

                # UI events in tool-call order, the round's experience lists joined into one carousel,
                # then the tool messages for the model.
                for event in merge_event_lists([event for result in results for event in result.ui]):
                    if event in turn_cards:
                        # Same card again (the model re-read an event after a failed call): the
                        # user saw it stacked twice (2026-11-04).
                        continue
                    turn_cards.append(event)
                    if hold_cards:
                        held_cards.append(event)
                    else:
                        yield ("ui", event)
                for c, result in zip(rnd.calls, results, strict=True):
                    message = {"role": "tool", "tool_call_id": c["id"], "content": result.text}
                    session["messages"].append(message)
                    turn_tool_messages.append(message)
                trim_old_tool_results(session, keep_from=turn_start)
                # The backend client has already retried. Asking again round after round only adds
                # waiting (2026-11-04 live eval: three searches), so the next round must answer.
                if any(json_object(r.text).get("error_code") == ToolErrorCode.BACKEND_UNAVAILABLE for r in results):
                    tools_allowed = False
                # The same call failing twice won't pass a third time: start_checkout, refused by its gate,
                # was called 11 times in one 21 s turn (26 Nov eval, "careless yes"). Nor does a turn need
                # more than a handful of rounds: search, event, tiers, cart.
                repeated = _note_failures(rnd.calls, results, failed_calls)
                if repeated or rounds >= _MAX_TOOL_ROUNDS:
                    tools_allowed = False
                continue

            # stop — or any other finish_reason (length, refusal): finish the turn cleanly.
            telemetry.set_message(turn_span, "gen_ai.output.messages", "assistant", rnd.text)
            if not turn_cards:
                token = otel_context.attach(turn_ctx)
                try:
                    named_cards = await _card_for_named_pick(session, caller, ctx, rnd.text)
                finally:
                    otel_context.detach(token)
                for event in named_cards:
                    yield ("ui", event)
            if support := _promised_support_button(turn_cards, rnd.text):
                # The words sent them to the WhatsApp button, but the model never called open_in_app:
                # "Tap the button below to reach them on WhatsApp", and nothing to tap (2026-11-24 eval).
                turn_cards.append(support)
                if held_cards:
                    held_cards.append(support)
                else:
                    yield ("ui", support)
            highlight = highlight_event(turn_cards, rnd.text)
            _pick_first(session, turn_tool_messages, highlight)  # "the first one" next turn means this one
            if held_cards:
                # The pick first, so the app draws the rail with it already in front; then the
                # cards, then the words about them.
                if highlight:
                    yield ("ui", highlight)
                for event in held_cards:
                    yield ("ui", event)
                held_cards.clear()
                if held_text:
                    yield ("token", "".join(held_text))
            elif highlight:
                yield ("ui", highlight)  # the rail is already on screen: the app moves the pick to the front
            outcome = "ok"
            yield ("done", None)
            return
    except (asyncio.CancelledError, GeneratorExit):
        outcome = "interrupted"  # voice barge-in, or the client went away mid-stream
        raise
    except Exception as e:  # never leak internals; the caller still persists the session
        safe_error(logger, "agent turn failed", e)
        _fail(turn_span, e)
        for event in held_cards:  # what the tools found still shows, above the error
            yield ("ui", event)
        yield ("error", "Something went wrong. Please try again.")
    finally:
        latency_ms = int((time.monotonic() - started) * 1000)
        telemetry.set_attrs(turn_span, {"app.turn.outcome": outcome, "app.turn.rounds": rounds,
                                        "app.turn.tools": tools_called or None, "app.turn.latency_ms": latency_ms})
        turn_span.end()
        analytics.capture("assistant_turn", caller, {
            "surface": surface.value, "role": ROLE, "outcome": outcome, "rounds": rounds,
            "tools": tools_called, "latency_ms": latency_ms, "prompt_version": PROMPT_VERSION,
        })


@dataclass
class _Round:
    """One model round, filled in by _stream_round as the stream arrives."""

    text: str = ""
    calls: list[dict] = field(default_factory=list)  # [{"id", "name", "arguments"}], in index order
    finish_reason: str | None = None
    usage: Any = None  # when the provider reports it (often a trailing chunk)
    ttft_s: float | None = None
    markup_dropped: bool = False  # the model wrote tool-call markup as text; see _MarkupGuard

    def assistant_message(self) -> dict:
        msg: dict = {"role": "assistant", "content": self.text or None}
        if self.calls:
            msg["tool_calls"] = [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in self.calls
            ]
        return msg


# Tags of the tool-call markup Sarvam sometimes writes as reply text instead of calling a tool.
_MARKUP_TAGS = ("<function", "</function", "<invoke", "</invoke", "<parameter", "<tool_call", "</tool_call")


class _MarkupGuard:
    """Stops the reply at the first tool-call tag, so the app never shows `<function_calls>...`.

    Seen 2026-11-04: instead of calling search_events, the model wrote the call (and made-up
    results) into its text. Text after the tag is invented, so all of it is dropped. A `<` that
    could still grow into a tag is held back until the next chunk settles it.
    """

    def __init__(self) -> None:
        self.held = ""
        self.tripped = False

    def feed(self, text: str) -> str:
        if self.tripped:
            return ""
        buf, self.held = self.held + text, ""
        start = buf.find("<")
        while start != -1:
            rest = buf[start:]
            if rest.startswith(_MARKUP_TAGS):
                self.tripped = True
                return buf[:start].rstrip()
            if any(tag.startswith(rest) for tag in _MARKUP_TAGS):
                self.held = rest
                return buf[:start]
            start = buf.find("<", start + 1)
        return buf

    def flush(self) -> str:
        held, self.held = self.held, ""
        return "" if self.tripped else held


class _DashScrub:
    """Turns em dashes into commas ("Not yet — the app..." -> "Not yet, the app...").

    The em dash is the loudest machine-written tell, and the model kept using it with the prompt
    forbidding it (16% of replies, 2026-11-04 eval). The space before a dash can arrive in an
    earlier chunk, so trailing whitespace is held back until the next chunk shows what follows.
    """

    def __init__(self) -> None:
        self.held = ""

    def feed(self, text: str) -> str:
        buf = re.sub(r"\s*—", ",", self.held + text)
        body = buf.rstrip()
        self.held = buf[len(body):]
        return body

    def flush(self) -> str:
        held, self.held = self.held, ""
        return held


async def _stream_round(client, model: str, messages: list[dict], out: _Round, tools_allowed: bool = True):
    """One model call: yields text deltas as they arrive; fills `out` (tool calls, finish reason,
    usage, time to first delta). Asterisks are dropped: the app shows plain text and the model
    writes markdown bold whatever the prompt says, in both chat and voice. Tool-call markup written
    as text ends the visible reply (_MarkupGuard)."""
    started = time.monotonic()
    stream = await client.chat.completions.create(
        model=model,
        max_tokens=settings.max_tokens,
        messages=messages,
        tools=BOOKING_TOOLS,
        **({} if tools_allowed else {"tool_choice": "none"}),
        stream=True,
        # Sarvam turns thinking on at "low" by default and bills reasoning tokens as
        # completion tokens — pure latency + cost on a voice turn. An explicit None
        # (not omitted: the OpenAI client serializes None as JSON null, which is how
        # Sarvam disables it) turns it off. Set chat.reasoning-effort=low|medium|high
        # to re-enable if tool-selection quality regresses.
        reasoning_effort=settings.reasoning_effort,
    )
    text_parts: list[str] = []
    calls: dict[int, dict] = {}  # index -> {"id", "name", "arguments"}
    guard, dashes = _MarkupGuard(), _DashScrub()
    async for chunk in stream:
        if getattr(chunk, "usage", None):
            out.usage = chunk.usage
        if not chunk.choices:  # e.g. a trailing usage-only chunk
            continue
        choice = chunk.choices[0]
        if choice.finish_reason:
            out.finish_reason = choice.finish_reason
        delta = choice.delta
        if out.ttft_s is None and (delta.content or delta.tool_calls):
            out.ttft_s = time.monotonic() - started
        text = dashes.feed(guard.feed((delta.content or "").replace("*", "")))
        if text:
            text_parts.append(text)
            yield text
        for tc in delta.tool_calls or []:
            slot = calls.setdefault(tc.index, {"id": None, "name": "", "arguments": ""})
            if tc.id:
                slot["id"] = tc.id
            if tc.function:
                if tc.function.name:
                    slot["name"] += tc.function.name
                if tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
    if tail := dashes.feed(guard.flush()) + dashes.flush():
        text_parts.append(tail)
        yield tail
    # Whitespace already sent before a tag can't be taken back; the stored reply drops it.
    out.text = "".join(text_parts).rstrip() if guard.tripped else "".join(text_parts)
    out.markup_dropped = guard.tripped
    out.calls = [calls[i] for i in sorted(calls)]


_MAX_TOOL_ROUNDS = 6  # a booking turn needs four at most (search, event, tiers, cart); then the model must answer


def _call_key(call: dict) -> str:
    """A tool call by name and arguments, whatever their key order or spacing."""
    args = _tool_input(call.get("arguments"))
    return f"{call.get('name')}:{json.dumps(args, sort_keys=True, default=str)}"


def _note_failures(calls: list[dict], results: list[ToolResult], failed: set[str]) -> bool:
    """Remember this round's failed calls in `failed`; True when one of them had already failed this turn."""
    repeated = False
    for call, result in zip(calls, results, strict=True):
        if json_object(result.text).get("error_code"):
            key = _call_key(call)
            repeated = repeated or key in failed
            failed.add(key)
    return repeated


async def _run_tools(calls: list[dict], session: dict, caller: Caller, ctx: ClientContext) -> list[ToolResult]:
    """One round's tool calls; results in call order.

    Backend tools run concurrently (the model may emit several in one turn). Hand-offs
    (start_checkout, open_in_app) run AFTER them, in order, so a checkout batched with
    upsert_cart reads the cart that call just captured — never a stale one. The same call twice in
    one round runs once, and both get its result.
    """
    # Local import keeps the module import graph simple (executor imports backend, as we do).
    from agentic.agents.assistant.roles.customer.tools.executor import SPECIAL_TOOLS, execute_tool

    inputs = [_tool_input(c["arguments"]) for c in calls]
    first: dict[str, int] = {}
    same_as = [first.setdefault(_call_key(c), i) for i, c in enumerate(calls)]  # index of the first identical call
    results: list = [None] * len(calls)
    backend_idx = [i for i, c in enumerate(calls) if c["name"] not in SPECIAL_TOOLS and same_as[i] == i]
    outs = await asyncio.gather(*(
        execute_tool(calls[i]["name"], inputs[i], session, caller, ctx=ctx, call_id=calls[i]["id"])
        for i in backend_idx
    ))
    for i, out in zip(backend_idx, outs, strict=True):
        results[i] = out
    for i, c in enumerate(calls):
        if results[i] is None:
            results[i] = (results[same_as[i]] if same_as[i] != i
                          else await execute_tool(c["name"], inputs[i], session, caller, ctx=ctx, call_id=c["id"]))
    return results


# A reply that sends them to Communitie's WhatsApp, or to a support button.
_SUPPORT_REPLY_RE = re.compile(r"(?i)whats ?app|\bsupport\b.*\b(button|tap)\b|\b(button|tap)\b.*\bsupport\b")


def _promised_support_button(cards: list[dict], reply: str) -> dict | None:
    """The WhatsApp support button, when the reply points to it and no card this turn shows it."""
    if not _SUPPORT_REPLY_RE.search(reply or ""):
        return None
    if any(c.get("component") == CardComponent.ACTION
           and ((c.get("data") or {}).get("target") or {}).get("screen") == ActionScreen.SUPPORT for c in cards):
        return None
    from agentic.agents.assistant.roles.customer.tools.executor import support_action  # as in _run_tools

    return support_action()


def _pick_first(session: dict, tool_messages: list[dict], highlight: dict | None) -> None:
    """Put the reply's pick first in the results the model keeps, as the app puts it first on screen.

    The model's tool message kept the search's order while the rail showed the pick in front. Told
    "Okay first one di tickets book cheyi", the model opened the search's first row (CultureX Open
    Mic) instead of the first card on screen, its own pick Vanabhojanalu (2026-11-26 dev).
    """
    picked = str(((highlight or {}).get("data") or {}).get("eventId") or "").lower()
    if not picked:
        return
    for message in tool_messages:
        body = json_object(message.get("content"))
        events = body.get("events")
        if not isinstance(events, list):
            continue
        at = next((i for i, row in enumerate(events)
                   if isinstance(row, dict) and str(handles.resolve(session, row.get("id")) or "").lower() == picked),
                  None)
        if at is None:
            continue
        if at:
            events.insert(0, events.pop(at))
            message["content"] = compact_json(body)
        return


async def _card_for_named_pick(session: dict, caller: Caller, ctx: ClientContext, reply: str) -> tuple[dict, ...]:
    """The card for an experience or club the reply recommends from an earlier turn's results.

    Asked "maybe badminton", the model recommended Badminton & Sunset from a list shown turns
    earlier without calling a tool, so the reply came with no card and no picture; asked which clubs
    suit the outdoors, it did the same with High Altitude Trek Club (2026-11-05). The app only draws
    a turn's own cards, so this fetches the one the reply names: one backend read, only on a turn
    with no card whose reply names a single experience (or else a single club) from this conversation.
    """
    from agentic.agents.assistant.roles.customer.tools.executor import execute_tool

    events, clubs = _earlier_rows(session)
    pick = named_event(events, reply)
    if pick:
        # An event wins over a club: "Badminton & Sunset" also contains the "Badminton" club's name.
        being_booked = handles.resolve(session, pick.get("id")) == session.get("selected_event_id")
        if being_booked or not isinstance(pick.get("slug"), str):
            return ()  # the one being booked ("your 2 tickets for Trivia Night are saved"): its card is up
        return tuple((await execute_tool("get_event", {"slug": pick["slug"]}, session, caller, ctx=ctx)).ui)
    # Clubs: every one the reply names in full, as one list, so "any others?" shows the options it
    # gave, not just the first; else the one it names in part.
    picks = spelled_out(clubs, reply)[:_MAX_NAMED_CLUBS] or [c for c in (named_event(clubs, reply),) if c]
    picks = [club for club in picks if isinstance(club.get("slug"), str)]
    if not picks:
        return ()
    results = await asyncio.gather(*(execute_tool("get_club", {"slug": club["slug"]}, session, caller, ctx=ctx)
                                     for club in picks))
    rows = [row for result in results for event in result.ui if event.get("component") == CardComponent.CLUB_LIST
            for row in event["data"]["clubs"]]
    return (ui_event(CardComponent.CLUB_LIST, {"clubs": rows}),) if rows else ()


_MAX_NAMED_CLUBS = 3  # a reply naming more is listing, not recommending; the search card shows those


def _earlier_rows(session: dict) -> tuple[list[dict], list[dict]]:
    """(experiences, clubs) as {id, slug, title} from the tool results still in the session."""
    events: list[dict] = []
    clubs: list[dict] = []
    for message in session.get("messages", []):
        if message.get("role") != "tool":
            continue
        body = json_object(message.get("content"))
        events.extend(row for row in body.get("events") or [] if isinstance(row, dict))
        club_rows = [row for row in body.get("clubs") or [] if isinstance(row, dict)]
        if body.get("slug") and body.get("title"):
            events.append(body)
        elif body.get("slug") and body.get("name"):
            club_rows.append(body)  # get_club's detail
        clubs.extend({"id": row.get("id"), "slug": row.get("slug"), "title": row.get("name")} for row in club_rows)
    return events, clubs


def _tool_input(arguments: str) -> dict:
    """The model's JSON arguments; unparseable or non-object arguments run the tool with none."""
    try:
        parsed = json.loads(arguments) if arguments else {}
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _start_chat_span(tracer, turn_ctx, model: str, session: dict, user_id: str | None, *, first_round: bool):
    span = tracer.start_span(f"chat {model}", context=turn_ctx, kind=SpanKind.CLIENT)
    telemetry.set_attrs(span, {
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": telemetry.GEN_AI_PROVIDER,
        "gen_ai.request.model": model,
        "gen_ai.request.max_tokens": settings.max_tokens,
        "gen_ai.conversation.id": session.get("session_id"),
        # Cost sits on these spans, so they carry the session and user too: Langfuse's metrics read them per
        # observation, and with only the trace's root holding the user, cost per user came out empty.
        "session.id": session.get("session_id"),
        "user.id": user_id,
        "langfuse.observation.type": "generation",
    })
    if first_round and settings.otel_capture_content:
        # The agent's prompt + tools, once per turn, so a trace shows what the model was given.
        span.set_attribute("gen_ai.system_instructions",
                           json.dumps([{"type": "text", "content": SYSTEM_PROMPT}], ensure_ascii=False))
        span.set_attribute("gen_ai.tool.definitions", json.dumps(BOOKING_TOOLS, ensure_ascii=False))
    return span


def _record_round(span, rnd: _Round, model: str) -> None:
    """GenAI attributes for one model round (usage only when the provider reported it)."""
    usage = rnd.usage
    cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
    input_tokens = getattr(usage, "prompt_tokens", None)
    output_tokens = getattr(usage, "completion_tokens", None)
    cost_inr = _cost_inr(model, input_tokens, cached, output_tokens)
    telemetry.set_attrs(span, {
        "gen_ai.response.finish_reasons": [rnd.finish_reason] if rnd.finish_reason else None,
        "gen_ai.usage.input_tokens": input_tokens,
        "gen_ai.usage.output_tokens": output_tokens,
        "gen_ai.usage.cache_read.input_tokens": cached,
        "app.cost_inr": cost_inr,
        # Langfuse's cost field, in rupees: Langfuse has no currency setting and labels it "$", which in our
        # projects means ₹ (docs/ANALYTICS_DESIGN.md §3).
        "gen_ai.usage.cost": cost_inr,
        "app.ttft_ms": int(rnd.ttft_s * 1000) if rnd.ttft_s is not None else None,
        "langfuse.observation.completion_start_time": telemetry.completion_start(span, rnd.ttft_s),
        "app.tool_calls": [c["name"] for c in rnd.calls] or None,
        "app.markup_dropped": True if rnd.markup_dropped else None,
    })
    telemetry.set_message(span, "gen_ai.output.messages", "assistant", rnd.text)


def _cost_inr(model: str, input_tokens: Any, cached: Any, output_tokens: Any) -> float | None:
    """What this call cost, in rupees, from the configured prices. Cached tokens are part of input_tokens."""
    price = settings.model_prices.get(model)
    if price is None or not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
        return None
    cached = min(cached, input_tokens) if isinstance(cached, int) else 0
    per_input, per_cached, per_output = price
    return round(((input_tokens - cached) * per_input + cached * per_cached + output_tokens * per_output) / 1e6, 6)


def _fail(span, e: BaseException) -> None:
    if isinstance(e, (asyncio.CancelledError, GeneratorExit)):
        span.set_attribute("app.interrupted", True)
        return
    span.record_exception(e)
    span.set_status(Status(StatusCode.ERROR, type(e).__name__))
    span.set_attribute("error.type", type(e).__name__)
