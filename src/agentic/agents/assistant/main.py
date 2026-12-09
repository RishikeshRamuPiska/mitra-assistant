"""
Application composition root (spec §12).

Wires the FastAPI app: logging, lifecycle (open/close shared clients), middleware, and the
HTTP routers (api.health, api.chat, api.voice). The agent loop, safety gates, and integrations
live in their own packages; this module only assembles them.

The assistant's only client is the Communitie mobile app (docs/MOBILE_AGENT_DESIGN.md D1/D2): callers are
authenticated per request by core.auth, not by anything wired here. In demo mode (auth.mode=demo,
backend.api-url=demo) the demo page at `/` is the client instead, against the in-process demo backend.

Run:  uvicorn agentic.agents.assistant.main:app
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from agentic.agents.assistant import agent
from agentic.agents.assistant.api import chat, voice
from agentic.agents.assistant.roles.customer.tools import backend
from agentic.core import analytics, features, loki, telemetry
from agentic.core.api import health
from agentic.core.api.auth import install_auth_error_handler
from agentic.core.api.middleware import CorrelationIdMiddleware
from agentic.core.auth import FORWARDED_APP_HEADERS
from agentic.core.config import settings
from agentic.core.logging import safe_info, setup_logging
from agentic.core.session import ratelimit
from agentic.core.session import store as session_store
from agentic.demo import backend as demo_backend
from agentic.demo import page as demo_page

setup_logging(settings.log_level, settings.profile)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: open shared clients. Loki first, so the startup lines reach it too.
    loki.init_logging()
    if demo_backend.enabled():
        demo_backend.freeze_clock()  # the made-up catalogue's "now", as in an eval
    backend.init_client()
    session_store.init_redis()
    ratelimit.init_redis()
    features.init_clients()
    telemetry.init_tracing()  # each a no-op until its endpoint/key is configured
    analytics.init_analytics()
    safe_info(logger, "Assistant agent started (model=%s, %d tools)", settings.model, len(agent.BOOKING_TOOLS))
    yield
    # Graceful shutdown.
    await backend.aclose_client()
    await session_store.aclose_redis()
    await ratelimit.aclose_redis()
    await features.aclose_clients()
    telemetry.shutdown_tracing()  # flush pending spans/events
    analytics.shutdown_analytics()
    loki.shutdown_logging()  # last: ships the shutdown lines above


def create_app() -> FastAPI:
    # No request spans from FastAPI's own tracing (on by default since 0.162): a turn's invoke_agent
    # (or a call's pipecat `conversation`) must be the trace's root for Langfuse, which takes the
    # trace's name, input and output from it. Request latency and 5xx are the ALB's metrics in Grafana.
    app = FastAPI(title="Communitie Assistant", lifespan=lifespan, telemetry={"tracing": False})

    # CORS — none in dev/prod (D2): the native app isn't subject to it, and with no origins allowed a
    # browser page can't call /chat cross-origin. Only a local browser test page (e.g.
    # scripts/voice_test.html) sets cors.allow-origins, and then gets exactly the app's headers.
    # No credentials: the access token travels in Authorization, not a cookie. correlation_id is
    # internal-only — generated server-side, forwarded to the backend, logged; never sent or read by
    # the client (not in allow_headers/expose_headers).
    if settings.cors_allow_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_allow_origins),
            allow_methods=["GET", "POST", "PATCH", "OPTIONS"],  # PATCH: WebRTC ICE candidate trickling (/voice/offer)
            allow_headers=["Content-Type", "Authorization", *FORWARDED_APP_HEADERS],
            allow_credentials=False,
        )
    # Outermost: every request (incl. preflight) gets a correlation id and is logged with it.
    app.add_middleware(CorrelationIdMiddleware)

    install_auth_error_handler(app)  # AuthError from require_caller → {error_code, message}

    app.include_router(health.router)
    app.include_router(chat.router)
    app.include_router(voice.router)
    if settings.auth_mode == "demo":
        app.include_router(demo_page.router)
    return app


app = create_app()
