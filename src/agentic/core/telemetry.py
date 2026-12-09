"""
LLM observability: OpenTelemetry traces with the GenAI semantic conventions (docs/ANALYTICS_DESIGN.md).

One trace per turn — `invoke_agent` → `chat <model>` per model round → `execute_tool <name>` per tool —
exported over OTLP/HTTP. A voice call is one trace: pipecat's own `conversation` → `turn` → `stt` / `tts`
spans, with each turn's `invoke_agent` nested under its `turn`.

The backend is Langfuse (docs/ANALYTICS_DESIGN.md §2): with `langfuse.public-key` + `langfuse.secret-key`
set, spans go to its OTLP endpoint, and the attributes below are the ones it reads (`session.id`,
`user.id`, `langfuse.observation.type/input/output`, `gen_ai.usage.*`). `otel.exporter.endpoint` sends
them to any other OTLP backend instead. Grafana keeps the logs and metrics, not traces.

Off unless one of those is set: the OpenTelemetry API is then a no-op, so every span call below costs
nothing and the agent runs exactly as before. Telemetry must never fail or slow a turn:
spans are batched and exported on a background thread, and setup errors are logged, not raised.

Message text is NOT recorded unless `otel.capture-content=true`, and then only after mask_text().
That includes pipecat's spans, which record the transcript and spoken text unconditionally:
ContentFilterExporter drops (or masks) those attributes before export.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult

from agentic.core.config import settings
from agentic.core.utils import clip

logger = logging.getLogger(__name__)

_TRACER_NAME = "agentic"
_provider = None  # the SDK TracerProvider when export is on; None = API no-op

# GenAI semantic-convention values for this service.
GEN_AI_PROVIDER = "sarvam"
GEN_AI_AGENT_NAME = "communitie-assistant"
CONTENT_MAX_CHARS = 2000  # per captured text attribute

# Masking for captured text: the user types phone numbers, emails and UPI ids into chat.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_UPI_RE = re.compile(r"\b[\w.-]{2,}@[a-z]{2,}\b", re.IGNORECASE)
_PHONE_RE = re.compile(r"(?<!\d)\+?\d(?:[\s-]?\d){9,12}(?!\d)")
_CARD_RE = re.compile(r"(?<!\d)\d(?:[\s-]?\d){12,18}(?!\d)")

# Text attributes pipecat's STT/TTS/LLM tracing sets whatever our capture setting says (utils/tracing/
# service_attributes.py): the user's transcript, the spoken reply, LLM input/output.
_PIPECAT_SCOPE = "pipecat"
_PIPECAT_CONTENT_KEYS = frozenset({"transcript", "text", "input", "output", "text_output",
                                   "gen_ai.system_instructions"})


# Text that Langfuse shows as an observation's input / output: the GenAI message attributes aren't
# among the names it reads.
_LANGFUSE_IO = {"gen_ai.input.messages": "langfuse.observation.input",
                "gen_ai.output.messages": "langfuse.observation.output"}


def exporter_target() -> tuple[str, dict[str, str]] | None:
    """Where spans go: (OTLP base endpoint, headers), or None = tracing off.

    An explicit `otel.exporter.endpoint` wins; otherwise the Langfuse keys (the ones the evals use)
    point the exporter at Langfuse's OTLP endpoint with Basic auth.
    """
    if settings.otel_exporter_endpoint:
        return settings.otel_exporter_endpoint, _parse_headers(settings.otel_exporter_headers)
    if settings.langfuse_public_key and settings.langfuse_secret_key:
        token = base64.b64encode(f"{settings.langfuse_public_key}:{settings.langfuse_secret_key}".encode()).decode()
        return f"{settings.langfuse_base_url}/api/public/otel", {
            "Authorization": f"Basic {token}", "x-langfuse-ingestion-version": "4"}
    return None


def init_tracing() -> None:
    """Install the SDK provider + OTLP exporter when configured. Idempotent; never raises."""
    global _provider
    target = exporter_target()
    if _provider is not None or target is None:
        return
    endpoint, headers = target
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

        resource = Resource.create({
            "service.name": settings.otel_service_name,
            "deployment.environment.name": settings.profile,
        })
        provider = TracerProvider(resource=resource,
                                  sampler=ParentBased(TraceIdRatioBased(settings.otel_sample_ratio)))
        exporter = OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces", headers=headers, timeout=5)
        provider.add_span_processor(BatchSpanProcessor(ContentFilterExporter(exporter)))
        trace.set_tracer_provider(provider)
        _provider = provider
        logger.info("tracing on: exporting to %s (sample=%s, content=%s from %s)", endpoint,
                    settings.otel_sample_ratio, settings.otel_capture_content, settings.otel_capture_content_source)
    except Exception:  # observability must not take the service down
        logger.exception("tracing setup failed — continuing without traces")


def shutdown_tracing() -> None:
    """Flush pending spans on shutdown (bounded by the exporter timeout)."""
    global _provider
    if _provider is not None:
        try:
            _provider.shutdown()
        except Exception:
            logger.exception("tracing shutdown failed")
        _provider = None


def enabled() -> bool:
    """Whether spans are exported — callers with their own tracing switch (pipecat) follow this."""
    return _provider is not None


def tracer() -> trace.Tracer:
    return trace.get_tracer(_TRACER_NAME)


class ContentFilterExporter(SpanExporter):
    """Applies the content rule to pipecat's spans on the export thread, then hands them on.

    Capture off: the text attributes are dropped. Capture on (dev): they are masked like ours.
    Our own spans pass through untouched — set_content()/set_message() already applied the rule.
    """

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    def export(self, spans) -> SpanExportResult:
        return self._inner.export([scrub_span(s) for s in spans])

    def shutdown(self) -> None:
        self._inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._inner.force_flush(timeout_millis)


def scrub_span(span: ReadableSpan) -> ReadableSpan:
    scope = span.instrumentation_scope.name if span.instrumentation_scope else ""
    attrs = span.attributes or {}
    if not scope.startswith(_PIPECAT_SCOPE) or not _PIPECAT_CONTENT_KEYS.intersection(attrs):
        return span
    cleaned = {}
    for key, value in attrs.items():
        if key not in _PIPECAT_CONTENT_KEYS:
            cleaned[key] = value
        elif settings.otel_capture_content and isinstance(value, str) and value:
            cleaned[key] = mask_text(value)
    return ReadableSpan(
        name=span.name, context=span.context, parent=span.parent, resource=span.resource,
        attributes=cleaned, events=span.events, links=span.links, kind=span.kind, status=span.status,
        start_time=span.start_time, end_time=span.end_time, instrumentation_scope=span.instrumentation_scope,
    )


def _parse_headers(raw: str | None) -> dict[str, str]:
    """`k=v,k2=v2` (the OTEL_EXPORTER_OTLP_HEADERS format) → dict. Values may contain `=`."""
    out: dict[str, str] = {}
    for part in (raw or "").split(","):
        key, sep, value = part.partition("=")
        if sep and key.strip():
            out[key.strip()] = value.strip()
    return out


def prompt_version(text: str) -> str:
    """Short stable hash of the system prompt, so a prompt edit is visible as a new version."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def mask_text(text: str | None) -> str:
    """Strip emails, UPI ids, card and phone numbers from free text, then clip it."""
    if not text:
        return ""
    text = _EMAIL_RE.sub("[email]", text)
    text = _UPI_RE.sub("[upi]", text)
    text = _CARD_RE.sub("[number]", text)
    text = _PHONE_RE.sub("[phone]", text)
    return clip(text, CONTENT_MAX_CHARS)


def set_content(span: trace.Span, key: str, text: str | None) -> None:
    """Record text on a span — only when content capture is on, and always masked.

    Langfuse reads `gen_ai.tool.call.arguments` / `.result` as a tool's input / output.
    """
    if settings.otel_capture_content and text:
        span.set_attribute(key, mask_text(text))


def set_message(span: trace.Span, key: str, role: str, text: str | None) -> None:
    """`gen_ai.input.messages` / `gen_ai.output.messages` for one message — masked, opt-in.

    The same masked text goes on as the observation's Langfuse input / output, so a trace reads as
    the conversation. Masks before JSON-encoding so clipping never produces broken JSON.
    """
    if settings.otel_capture_content and text:
        masked = mask_text(text)
        parts = [{"type": "text", "content": masked}]
        span.set_attribute(key, json.dumps([{"role": role, "parts": parts}], ensure_ascii=False))
        span.set_attribute(_LANGFUSE_IO[key], masked)


def completion_start(span: trace.Span, ttft_s: float | None) -> str | None:
    """When the first token arrived, as the ISO time Langfuse wants (its time-to-first-token)."""
    start_ns = getattr(span, "start_time", None)
    if ttft_s is None or not isinstance(start_ns, int):
        return None
    return datetime.fromtimestamp(start_ns / 1e9 + ttft_s, tz=UTC).isoformat()


def set_attrs(span: trace.Span, attrs: dict[str, Any]) -> None:
    """Set the non-None attributes (OpenTelemetry rejects None values)."""
    for key, value in attrs.items():
        if value is not None:
            span.set_attribute(key, value)
