"""
Real-time voice call endpoint (docs/VOICE_BOT_DESIGN.md, docs/MOBILE_AGENT_DESIGN.md §3).

Uses Pipecat's SmallWebRTCTransport (real WebRTC, not a WebSocket) so barge-in is a genuine
track-level stop instead of a buffered-audio-queue problem: the previous FastAPIWebsocketTransport
setup left already-streamed-but-not-yet-played audio stuck in the client's playback buffer with no
way to clear it. WebRTC audio is a real media track; stopping/replacing it on interruption is
immediate.

This is a signaling exchange (SDP offer/answer + ICE candidates over plain HTTP, handled by
Pipecat's own SmallWebRTCRequestHandler), not a persistent WebSocket. The STT <-> agent <-> TTS
pipeline is built per call inside `_run_voice_pipeline`:
transport.input() -> stt -> turn processor -> AgentProcessor -> tts -> transport.output().

Auth (D1): the offer's requestData carries the same identity the app sends /chat — the Supabase
access token plus X-App-* headers — and is verified ONCE, at call setup. The resulting Caller lives
only in this process for the call (capped at voice.max-call-seconds); it is never persisted.
The backend's `assistant_chat` flag (api/access.py) is checked at the same point, ONCE per offer: a call
already running is not re-checked turn by turn (a follow-up for when voice deploys).

Known follow-up (not yet done): WebRTC media needs a UDP path, which an HTTP-only host (a load balancer,
the hosted demo) doesn't have. Verify locally; solve TURN / public-IP tasks before deploying.
"""
from __future__ import annotations

import logging
import time
import uuid

from fastapi import APIRouter, BackgroundTasks, Request
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.processors.frameworks.rtvi.frames import RTVIServerMessageFrame
from pipecat.services.sarvam.stt import SarvamSTTService, SarvamSTTSettings
from pipecat.services.sarvam.tts import SarvamTTSService, SarvamTTSSettings
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.request_handler import (
    SmallWebRTCPatchRequest,
    SmallWebRTCRequest,
    SmallWebRTCRequestHandler,
)
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.turns.user_turn_processor import UserTurnProcessor
from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from agentic.agents.assistant import agent
from agentic.agents.assistant.api import access
from agentic.agents.assistant.api.schemas import ClientContext
from agentic.agents.assistant.voice.agent_processor import AgentProcessor
from agentic.core import analytics, telemetry
from agentic.core.api.errors import error_response
from agentic.core.auth import AuthError, Caller, authenticate
from agentic.core.config import settings
from agentic.core.error_codes import ApiErrorCode
from agentic.core.llm import sarvam_client
from agentic.core.logging import (
    bind_request_context,
    get_correlation_id,
    safe_error,
    safe_info,
    safe_warn,
    set_user_id,
)
from agentic.core.session import ratelimit
from agentic.core.session import store as session_store
from agentic.core.utils import is_valid_uuid

router = APIRouter(tags=["voice"])
logger = logging.getLogger(__name__)

# bulbul needs a concrete xx-IN target language; STT may auto-detect (voice.language unset) but TTS
# can't, so an unset voice.language speaks en-IN (the app's primary language).
_TTS_FALLBACK_LANGUAGE = "en-IN"

# Singleton: tracks aiortc RTCPeerConnections across offer/patch (ICE candidate) requests for the
# lifetime of the process, same as Pipecat's own reference FastAPI integration.
_webrtc_handler = SmallWebRTCRequestHandler()

# pc_id -> owning user id, for peer connections created by an AUTHENTICATED offer. The handler's
# own map would accept any pc_id it knows, and a POST carrying a known pc_id RENEGOTIATES that call
# (media hijack). Gating both routes on this map means only the caller who opened a call can
# renegotiate it, and the unauthenticated ICE PATCH only reaches calls we set up. A pc_id is an
# unguessable uuid4 hex, so knowing one is itself a capability. Entries drop when the call closes.
_call_owners: dict[str, str] = {}


def _auth_view(http_request: Request, request_data: dict) -> dict:
    """Identity inputs for authenticate(): requestData keys win, real HTTP headers fill gaps.

    Design §3 puts the token + X-App-* inside requestData (what a raw RTCPeerConnection client can
    send). Pipecat's own JS/RN SmallWebRTC transport can also set real headers on the offer
    (`webrtcRequestParams.headers`), so accept those too rather than force one style on the app.
    """
    view: dict[str, str] = {k: v for k, v in http_request.headers.items()}
    view.update({k: v for k, v in request_data.items() if isinstance(v, str)})
    return view


def _client_context(raw: object) -> dict | None:
    """Validate requestData.client_context with the same model /chat uses; bad input is dropped, not fatal."""
    if not isinstance(raw, dict):
        return None
    try:
        ctx = ClientContext.model_validate(raw).model_dump(exclude_none=True)
    except Exception:
        safe_warn(logger, "ignoring invalid voice client_context")
        return None
    return ctx or None


@router.post("/voice/offer")
async def voice_offer(http_request: Request, background_tasks: BackgroundTasks):
    safe_info(logger, "--Inside voice_offer method--")
    if not settings.voice_enabled:
        return error_response(404, ApiErrorCode.VOICE_DISABLED, "Voice is not enabled in this environment.")

    # SmallWebRTCRequest is a plain dataclass; FastAPI's automatic body binding matches field names
    # exactly and doesn't know about SmallWebRTCRequest.from_dict()'s requestData->request_data
    # normalization — but the JS/RN clients send camelCase `requestData`. Parse the raw body and
    # use their own normalizer so it actually reaches us.
    try:
        request = SmallWebRTCRequest.from_dict(await http_request.json())
    except Exception:
        return error_response(400, ApiErrorCode.INVALID_OFFER, "Malformed WebRTC offer.")
    request_data = request.request_data if isinstance(request.request_data, dict) else {}

    try:
        caller = await authenticate(_auth_view(http_request, request_data))
    except AuthError as e:
        return error_response(e.status, e.code, e.message)
    set_user_id(caller.user_id)  # MDC `id` = the Supabase user id from here on

    if request.pc_id and _call_owners.get(request.pc_id) != caller.user_id:
        # Unknown, closed, or someone else's call — never renegotiate it. 404, not 403: don't
        # confirm that a pc_id exists.
        return error_response(404, ApiErrorCode.CALL_NOT_FOUND, "Call not found.")

    if not await ratelimit.check(caller.user_id):
        return error_response(429, ApiErrorCode.RATE_LIMITED, "Too many requests. Please slow down.")

    raw_session_id = request_data.get("session_id")
    if raw_session_id is not None and not is_valid_uuid(str(raw_session_id)):
        # It becomes part of the Redis key — same check as /chat.
        return error_response(400, ApiErrorCode.INVALID_SESSION_ID, "session_id must be a UUID.")
    session_id = str(raw_session_id).strip() if raw_session_id else str(uuid.uuid4())

    if (refused := await access.refusal(caller)) is not None:
        return refused

    try:
        session = await session_store.load_session(session_id, caller.user_id)
    except Exception as e:
        safe_error(logger, "voice session load failed (redis unavailable)", e)
        return error_response(503, ApiErrorCode.SERVICE_UNAVAILABLE,
                              "Service temporarily unavailable. Please try again.")

    client_context = _client_context(request_data.get("client_context"))

    async def webrtc_connection_callback(connection: SmallWebRTCConnection) -> None:
        # Only fires for a NEW peer connection (a renegotiation reuses the running pipeline).
        _call_owners[connection.pc_id] = caller.user_id

        @connection.event_handler("closed")
        async def _forget_call(conn: SmallWebRTCConnection) -> None:
            _call_owners.pop(conn.pc_id, None)

        background_tasks.add_task(
            _run_voice_pipeline, connection, session, session_id, caller, client_context
        )

    return await _webrtc_handler.handle_web_request(
        request=request, webrtc_connection_callback=webrtc_connection_callback
    )


@router.patch("/voice/offer")
async def voice_ice_candidate(request: SmallWebRTCPatchRequest):
    if not settings.voice_enabled:
        return error_response(404, ApiErrorCode.VOICE_DISABLED, "Voice is not enabled in this environment.")
    if request.pc_id not in _call_owners:
        return error_response(404, ApiErrorCode.CALL_NOT_FOUND, "Call not found.")
    await _webrtc_handler.handle_patch_request(request)
    return {"status": "success"}


async def _run_voice_pipeline(
    connection: SmallWebRTCConnection,
    session: dict,
    session_id: str,
    caller: Caller,
    client_context: dict | None,
) -> None:
    # Runs after the HTTP response, outside any request context — bind the MDC here.
    # correlation_id is internal (never sent to the client).
    bind_request_context(str(uuid.uuid4()), caller.user_id)
    safe_info(logger, "--voice call started--")

    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            audio_in_sample_rate=settings.voice_sample_rate,
        ),
    )
    # SarvamSTTService (/speech-to-text/ws), not SarvamRealtimeSTTService
    # (/speech-to-text-realtime/ws). Both serve saaras:v4 in pipecat 1.14 and both turn Sarvam's
    # server VAD into barge-in proposals. Realtime adds interim transcripts, but pipecat wants a
    # local VAD analyzer (Silero, CPU on a small instance) for it, it has no equivalent of
    # interrupt_min_speech_frames (our echo/self-barge-in guard), and it is the newer path. The
    # cost of staying here: the user caption is final-only (`transcript` with final=true).
    stt = SarvamSTTService(
        api_key=settings.sarvam_api_key,
        sample_rate=settings.voice_sample_rate,
        mode=settings.voice_stt_mode,  # init arg (connect-time), not a Settings field
        settings=SarvamSTTSettings(
            model=settings.voice_stt_model,
            language=settings.voice_language,  # None = Sarvam auto-detect ("unknown")
            vad_signals=True,
            high_vad_sensitivity=settings.voice_vad_high_sensitivity,
            interrupt_min_speech_frames=settings.voice_interrupt_min_speech_frames,
        ),
    )
    # Since pipecat 1.13 Sarvam's START/END_SPEECH arrive as *Proposed* turn frames; something has
    # to resolve them into UserStartedSpeakingFrame + InterruptionFrame. Normally that's the LLM
    # user aggregator, which this pipeline doesn't have (AgentProcessor replaces it), so without
    # this processor barge-in silently stops working.
    turns = UserTurnProcessor(user_turn_strategies=ExternalUserTurnStrategies())
    tts = SarvamTTSService(
        api_key=settings.sarvam_api_key,
        settings=SarvamTTSSettings(
            model=settings.voice_tts_model,
            voice=settings.voice_tts_speaker,
            language=settings.voice_language or _TTS_FALLBACK_LANGUAGE,
            pace=settings.voice_tts_pace,
        ),
    )
    agent_processor = AgentProcessor(
        client=sarvam_client,
        session=session,
        session_id=session_id,
        caller=caller,
        client_context=client_context,
    )
    pipeline = Pipeline([transport.input(), stt, turns, agent_processor, tts, transport.output()])
    # RTVI stays on (PipelineWorker's default): pipecat's JS/RN client transports only surface
    # data-channel messages carrying the RTVI label, and the client's bot-ready handshake needs it.
    # Tracing follows ours (on only when spans are exported): the call is one trace — pipecat's
    # `conversation` → `turn` → stt / tts, with our invoke_agent under each turn (AgentProcessor).
    task = PipelineWorker(
        pipeline,
        idle_timeout_secs=settings.voice_max_call_seconds,
        enable_tracing=telemetry.enabled(),
        conversation_id=session_id,
        additional_span_attributes={
            "gen_ai.conversation.id": session_id,
            "session.id": session_id,  # Langfuse's session
            "user.id": caller.user_id,
            "app.surface": "voice",
            "app.role": agent.ROLE,
            "app.correlation_id": get_correlation_id(),
        },
    )
    started = time.monotonic()
    end_reason = "ended"

    @transport.event_handler("on_client_connected")
    async def on_client_connected(_transport, _connection):
        await task.queue_frames([RTVIServerMessageFrame(data={"type": "session", "session_id": session_id})])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(_transport, _connection):
        nonlocal end_reason
        end_reason = "hangup"
        await task.cancel()

    @task.event_handler("on_idle_timeout")
    async def on_idle_timeout(_task):
        nonlocal end_reason
        end_reason = "idle_timeout"  # the worker cancels itself after this

    runner = WorkerRunner(handle_sigint=False)
    try:
        await runner.run(task)
    except Exception as e:
        end_reason = "error"
        safe_error(logger, "voice call failed", e)
    finally:
        _call_owners.pop(connection.pc_id, None)
        try:
            await session_store.save_session(session_id, session)
        except Exception as e:
            safe_error(logger, "voice session save failed (redis unavailable)", e)
        duration_s = int(time.monotonic() - started)
        analytics.capture("assistant_call_ended", agent_processor.caller, {
            "role": agent.ROLE, "duration_s": duration_s, "turns": agent_processor.turns,
            "interrupted_turns": agent_processor.interrupted_turns, "end_reason": end_reason,
        })
        safe_info(logger, "--voice call ended-- (%s, %ss, %s turns)", end_reason, duration_s, agent_processor.turns)
