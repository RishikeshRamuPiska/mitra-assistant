"""
Product events (PostHog, server-side) — the funnel half of docs/ANALYTICS_DESIGN.md.

Mirrors the app's own PostHog setup (communitie-app src/lib/analytics.ts) so the two join:
same EU project, **no person profiles**, keyed by the app's `installation_id` (X-Installation-Id).
The Supabase user id is never sent — the app doesn't send it either. Properties are counts,
names and codes only: never message text, ids of other people, or amounts.

Off unless `posthog.api-key` is set. The SDK queues and sends on its own thread, so capture() never
blocks a turn; any error is swallowed.
"""
from __future__ import annotations

import logging
from typing import Any

from agentic.core.auth import Caller
from agentic.core.config import settings

logger = logging.getLogger(__name__)

_client = None
_SCHEMA_VERSION = 1


def init_analytics() -> None:
    global _client
    if _client is not None or not settings.posthog_api_key:
        return
    try:
        from posthog import Posthog

        _client = Posthog(settings.posthog_api_key, host=settings.posthog_host, disable_geoip=True)
        logger.info("product events on: PostHog %s", settings.posthog_host)
    except Exception:
        logger.exception("PostHog setup failed — continuing without product events")


def shutdown_analytics() -> None:
    global _client
    if _client is not None:
        try:
            _client.shutdown()  # flushes the queue
        except Exception:
            logger.exception("PostHog shutdown failed")
        _client = None


def capture(event: str, caller: Caller, properties: dict[str, Any] | None = None) -> None:
    """One personless event for this caller's installation. No-op when off or without an installation id."""
    if _client is None:
        return
    headers = caller.app_headers
    installation_id = headers.get("X-Installation-Id")
    if not installation_id:
        return  # nothing to join on — the app always sends it
    props = {
        "$process_person_profile": False,
        "analytics_schema_version": _SCHEMA_VERSION,
        "client_surface": "assistant",
        "installation_id": installation_id,
        "platform": headers.get("X-App-Platform"),
        "app_version": headers.get("X-App-Version"),
        "app_build": headers.get("X-App-Build"),
        "app_environment": settings.profile,
        **(properties or {}),
    }
    try:
        _client.capture(event, distinct_id=installation_id,
                        properties={k: v for k, v in props.items() if v is not None})
    except Exception:
        logger.exception("PostHog capture failed: %s", event)
