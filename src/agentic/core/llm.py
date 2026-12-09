"""Shared Sarvam clients — module-level singletons built from settings at import.

Sarvam exposes an OpenAI-compatible chat completions endpoint; we drive it with the OpenAI
SDK's async client pointed at Sarvam's base URL (same pattern pipecat.services.sarvam.llm
uses for the voice pipeline's LLM slot). Sarvam serves its own models (sarvam-105b,
sarvam-105b-conversations) on /v1 and the open-weight ones it hosts (deepseekv4.1-flash-1017,
gemma4, glm5.3-flash) only on /v2 (docs/MODEL_BENCHMARK_PLAN.md, step 0). Chat calls
`chat.model` on `chat.endpoint`; voice calls `voice.llm-model`, a Sarvam model, on /v1. When
both are on /v1 they share one client. No other model provider is called anywhere in the agent loop.
"""
from __future__ import annotations

from openai import AsyncOpenAI

from agentic.core.config import settings

SARVAM_API_URL = "https://api.sarvam.ai"
SARVAM_BASE_URL = f"{SARVAM_API_URL}/v1"


def _client(endpoint: str) -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=settings.sarvam_api_key,
        base_url=f"{SARVAM_API_URL}/{endpoint}",
        default_headers={"api-subscription-key": settings.sarvam_api_key},
        timeout=settings.chat_timeout_seconds,
        max_retries=1,
    )


# Voice's model (sarvam-105b-conversations) answers on /v1.
sarvam_client = _client("v1")
# Chat's model, on its own endpoint: deepseekv4.1-flash-1017 answers only on /v2.
chat_client = sarvam_client if settings.chat_endpoint == "v1" else _client(settings.chat_endpoint)
