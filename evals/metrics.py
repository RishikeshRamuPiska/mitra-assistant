"""Per-call numbers for the benchmark, read from the agent's own trace spans (MODEL_BENCHMARK_PLAN.md §2).

The agent already puts tokens, cost, time to first token and retries on its spans; the evals keep them
in memory. Evals never call telemetry.init_tracing; with Langfuse set up, evals/langfuse.py adds its exporter
to this same provider, so the conversations' spans also go there.
"""
from __future__ import annotations

from collections.abc import Sequence

from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_exporter = InMemorySpanExporter()


def install() -> TracerProvider:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(_exporter))
    trace.set_tracer_provider(provider)  # once per process; the API refuses a second override
    return provider


def take() -> list[ReadableSpan]:
    """The spans finished since the last take (one conversation's, since they're played one at a time)."""
    spans = list(_exporter.get_finished_spans())
    _exporter.clear()
    return spans


def calls(spans: Sequence[ReadableSpan]) -> list[dict]:
    """One row per model call, failed ones included: a retry is a second call."""
    rows = []
    for span in spans:
        if not span.name.startswith("chat "):
            continue
        a = span.attributes or {}
        rows.append({
            "input": a.get("gen_ai.usage.input_tokens"), "cached": a.get("gen_ai.usage.cache_read.input_tokens"),
            "output": a.get("gen_ai.usage.output_tokens"), "cost_inr": a.get("app.cost_inr"),
            "ttft_ms": a.get("app.ttft_ms"), "ms": round(((span.end_time or 0) - (span.start_time or 0)) / 1e6),
            "error": a.get("error.type"), "retried": bool(a.get("app.retried")),
        })
    return rows


def tool_errors(spans: Sequence[ReadableSpan]) -> tuple[int, int]:
    """(tool calls the executor refused as invalid_arguments, all tool calls): the garbled-id class of bug."""
    tools = [s for s in spans if s.name.startswith("execute_tool ")]
    return sum((s.attributes or {}).get("app.tool.error_code") == "invalid_arguments" for s in tools), len(tools)
