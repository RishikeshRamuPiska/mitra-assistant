"""
Pipecat FrameProcessor bridging the voice pipeline to the shared agent loop
(docs/VOICE_BOT_DESIGN.md). This is the "llm" slot in the standard
transport.input() -> stt -> llm -> tts -> transport.output() pipeline shape, except it wraps
agent.run_turn (the same Sarvam tool-calling loop /chat uses) instead of one of Pipecat's own LLM
services — tools, gates and UI events stay a single shared implementation across both surfaces.

Sarvam's own VAD (SarvamSTTService vad_signals) drives turn-taking: its START_SPEECH becomes a
ProposedUserStartedSpeakingFrame, which the UserTurnProcessor upstream resolves into an
InterruptionFrame. The base FrameProcessor reacts to that generically by cancelling whatever this
processor's process_frame is awaiting, so barge-in needs no hand-rolled cancel logic here;
SarvamTTSService (also a FrameProcessor) gets the same cancellation for its own socket.

Wire format (docs/MOBILE_AGENT_DESIGN.md §4): the data-channel messages are THE SAME objects as the
/chat SSE frames, plus voice-only `state` and `transcript`. Each is sent as an RTVI server-message
(`{"label":"rtvi-ai","type":"server-message","data":<object>}`) because pipecat's JS/RN client
transports drop any data-channel message without the RTVI label; the app reads `data` in its
`onServerMessage` callback. RTVIServerMessageFrame is a system frame, so these also survive the
queue flush an interruption does (an `OutputTransportMessageFrame` queued behind TTS would not).

Token refresh (docs/MOBILE_AGENT_DESIGN.md §3.1): the call outlives the access token it started with.
The app sends every refreshed token as an RTVI client message `{"t":"auth","d":{"access_token":…}}`;
it is verified like the offer's and swapped in for the next backend call. When a turn starts with
the token close to expiry, this asks for one (`auth_required`) and waits briefly. The user never
hears about any of it.

Tracing (docs/ANALYTICS_DESIGN.md §4): each turn's `invoke_agent` span is parented on pipecat's
current `turn` span (from the pipeline's TracingContext), so STT, agent and TTS of one turn sit in
one trace. `turns` / `interrupted_turns` feed the call-level product event.
"""
from __future__ import annotations

import asyncio
import logging

from pipecat.frames.frames import (
    Frame,
    InterimTranscriptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    TranscriptionFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor, FrameProcessorSetup
from pipecat.processors.frameworks.rtvi.frames import RTVIClientMessageFrame, RTVIServerMessageFrame

from agentic.agents.assistant import agent
from agentic.core.auth import AuthError, Caller, authenticate
from agentic.core.config import settings
from agentic.core.error_codes import ApiErrorCode, ToolErrorCode
from agentic.core.logging import safe_error, safe_warn
from agentic.core.session import store as session_store
from agentic.core.utils import tool_error

logger = logging.getLogger(__name__)

_INTERRUPTED_TOOL_RESULT = tool_error(
    ToolErrorCode.INTERRUPTED,
    "The user interrupted before this finished. "
    "Re-check state (e.g. get_cart) before assuming it did or did not happen.",
)


def close_dangling_tool_calls(session: dict) -> None:
    """Give every unanswered tool_call in the transcript a stub result.

    A barge-in can cancel the turn after run_turn stored an assistant message with tool_calls but
    before the tool results were appended. OpenAI-style APIs reject a transcript where a tool_call
    has no matching tool message, so without this every later turn of the call would fail.
    """
    answered = {m.get("tool_call_id") for m in session["messages"] if m.get("role") == "tool"}
    for msg in reversed(session["messages"]):
        if msg.get("role") != "assistant" or not msg.get("tool_calls"):
            continue
        for tc in msg["tool_calls"]:
            if tc.get("id") not in answered:
                session["messages"].append(
                    {"role": "tool", "tool_call_id": tc.get("id"), "content": _INTERRUPTED_TOOL_RESULT}
                )
        return  # only the latest tool-calling message can be unanswered


class AgentProcessor(FrameProcessor):
    """Runs one `agent.run_turn()` call per finalized user utterance."""

    def __init__(
        self,
        *,
        client,
        session: dict,
        session_id: str,
        caller: Caller,
        client_context: dict | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.client = client
        self.session = session
        self.session_id = session_id
        # Verified at call setup, then replaced by each refreshed token the app sends (same user only).
        # Request-scoped, never persisted.
        self.caller = caller
        self.client_context = client_context
        self._token_refreshed = asyncio.Event()
        self._tracing_context = None  # pipecat's, set in setup() when the worker traces
        self.turns = 0
        self.interrupted_turns = 0

    async def setup(self, setup: FrameProcessorSetup) -> None:
        await super().setup(setup)
        self._tracing_context = setup.tracing_context

    def _turn_trace_parent(self):
        """Pipecat's current `turn` span context, or None (tracing off, or no turn open yet)."""
        return self._tracing_context.get_turn_context() if self._tracing_context else None

    async def _send(self, message: dict) -> None:
        """One data-channel message to the app (see module docstring for the envelope)."""
        await self.push_frame(RTVIServerMessageFrame(data=message))

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)

        # InterimTranscriptionFrame subclasses neither TranscriptionFrame nor vice versa; check it
        # first anyway. SarvamSTTService emits finals only — interim is for a realtime STT swap.
        if isinstance(frame, InterimTranscriptionFrame):
            if frame.text.strip():
                await self._send({"type": "transcript", "text": frame.text, "final": False})
            return

        if isinstance(frame, TranscriptionFrame):
            transcript = frame.text.strip()
            if transcript:
                await self._run_turn(transcript)
            return

        # A system frame: handled even while a turn is awaiting, so _ensure_fresh_token can wait on it.
        if isinstance(frame, RTVIClientMessageFrame) and frame.type == "auth":
            await self._accept_token(frame.data)
            return

        await self.push_frame(frame, direction)

    async def _accept_token(self, data: object) -> None:
        """Swap in a refreshed access token from the app — verified, and only for the same user."""
        token = data.get("access_token") if isinstance(data, dict) else None
        if not isinstance(token, str) or not token.strip():
            safe_warn(logger, "voice auth message without a token — ignored")
            return
        try:
            refreshed = await authenticate({**self.caller.app_headers, "Authorization": f"Bearer {token.strip()}"})
        except AuthError as e:
            safe_warn(logger, "voice auth refresh rejected (%s) — keeping the current token", e.code)
            return
        if refreshed.user_id != self.caller.user_id:
            # A different account can't take over a live call (and its session).
            safe_warn(logger, "voice auth refresh for a different user — ignored")
            return
        self.caller = refreshed
        self._token_refreshed.set()

    async def _ensure_fresh_token(self) -> None:
        """Before a turn: ask the app for a new token when this one is close to expiry.

        Asked early (under 2x the floor) without waiting; under the floor, waits briefly so this turn's
        backend calls carry the new one. On timeout the turn runs anyway — the old token may still
        have a little life, and the next turn asks again.
        """
        floor = settings.auth_min_token_remaining_seconds
        left = self.caller.seconds_left()
        if left >= 2 * floor:
            return
        self._token_refreshed.clear()
        await self._send({"type": "auth_required"})
        if left >= floor:
            return
        try:
            await asyncio.wait_for(self._token_refreshed.wait(), timeout=settings.voice_auth_wait_seconds)
        except TimeoutError:
            safe_warn(logger, "voice token not refreshed within %ss — running the turn anyway",
                      settings.voice_auth_wait_seconds)

    async def _run_turn(self, transcript: str) -> None:
        """One voice turn: transcript -> shared agent loop -> TTS.

        Cancellable: a barge-in cancels whatever this coroutine is awaiting, via the base
        FrameProcessor's generic interruption handling. The CancelledError handler records what
        the assistant managed to say (and closes any half-finished tool round) so the stored transcript stays
        valid for the next turn.
        """
        spoken: list[str] = []  # text of the CURRENT model round, not yet stored by run_turn
        speaking = False
        response_open = False
        self.turns += 1
        try:
            await self._send({"type": "transcript", "text": transcript, "final": True})
            await self._send({"type": "state", "value": "thinking"})
            await self._ensure_fresh_token()
            agent.add_user_message(self.session, transcript)

            await self.push_frame(LLMFullResponseStartFrame())
            response_open = True
            async for kind, payload in agent.run_turn(
                self.session,
                self.client,
                self.caller,
                surface=agent.Surface.VOICE,
                model=settings.voice_llm_model,
                client_context=self.client_context,
                trace_parent=self._turn_trace_parent(),
            ):
                if kind == "token":
                    spoken.append(payload)
                    if not speaking:
                        speaking = True
                        await self._send({"type": "state", "value": "speaking"})
                    await self._send({"type": "text_delta", "text": payload})
                    await self.push_frame(LLMTextFrame(text=payload))
                elif kind == "tool_status":
                    # run_turn stores the round's assistant message before running tools, so the
                    # text spoken so far is already in the transcript — don't record it twice.
                    spoken.clear()
                    await self._send({"type": "status", **payload})  # {"tool", "text"}
                elif kind == "ui":
                    await self._send({"type": "ui", **payload})  # {"component", "data"}
                elif kind == "error":
                    # payload is already user-safe; internals went to the logs in run_turn.
                    await self._send({"type": "error", "code": ApiErrorCode.TURN_FAILED, "message": payload})
                elif kind == "done":
                    await self._send({"type": "done"})
                    await self.push_frame(LLMFullResponseEndFrame())
                    response_open = False
                else:
                    safe_warn(logger, "skipping unknown turn event kind=%s", kind)

            if response_open:  # error path: close the response so TTS flushes what it buffered
                await self.push_frame(LLMFullResponseEndFrame())
            await self._persist()
            await self._send({"type": "state", "value": "listening"})
        except asyncio.CancelledError:
            self.interrupted_turns += 1
            close_dangling_tool_calls(self.session)
            if spoken:
                self.session["messages"].append(
                    {"role": "assistant", "content": "".join(spoken).strip() + " … [interrupted by user]"}
                )
            await self._persist()
            raise
        except Exception as e:
            safe_error(logger, "voice turn failed", e)
            await self._send(
                {"type": "error", "code": ApiErrorCode.TURN_FAILED,
"message": "Something went wrong. Please try again."}
            )

    async def _persist(self) -> None:
        """Save the session, shielded so a barge-in cancellation can't abort the write mid-flight."""
        try:
            await asyncio.shield(session_store.save_session(self.session_id, self.session))
        except Exception as e:
            safe_error(logger, "voice session save failed (redis unavailable)", e)
