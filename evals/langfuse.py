"""
Every eval run as Langfuse experiments (MODEL_BENCHMARK_PLAN.md §10): the versioned history, compared run against
run and case by case, with each conversation's whole agent trace. The repo copy (evals/record.py) stays the record.

How a run maps:
    dataset     mitra-evals-scenarios / mitra-evals-tasks; one item per scenario or task (upserted on a stable id)
    experiment  one per model and repeat of a run: "<model> #<repeat> · <run_id>", with the git commit, branch,
                catalogue and run id as its metadata
    trace       one per conversation: a root span with no parent, and under it the agent's own spans (each model
                call with tokens and cost, each tool call), sent over OTLP from the evals' tracer provider
    scores      on that root: passed (its comment names every failed check), success, and the judge's verdicts.
                Not each check, nor the cost: those are in the run's record, and the cost is already on the
                trace's model calls. A conversation is ~18 Langfuse units this way (it was ~22 with them, and the
                23 Nov benchmark alone used 48k of the plan's 50k a month); --publish-repeats (default 1) keeps a
                benchmark's later repeats out of Langfuse altogether

Linking a trace to its experiment uses Langfuse's OpenTelemetry experiment attributes
(langfuse.com/integrations/native/opentelemetry/experiments), so the evals keep their own loop and need no SDK.
Langfuse copies those attributes to child spans through Baggage; here a span processor copies them instead,
because Baggage also goes out in request headers, to Sarvam among others.

Needs a project's API keys, langfuse.public-key and langfuse.secret-key, and langfuse.base-url for its region
(default EU, https://cloud.langfuse.com; US https://us.cloud.langfuse.com), read like every other setting
(core/config.py): from the agentic-<env> secret on AWS, or LANGFUSE_* in .env on a laptop.
"""
from __future__ import annotations

import base64
import contextvars
import dataclasses
import json
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, fields

import httpx
from opentelemetry import context as otel_context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from agentic.agents.assistant import agent
from agentic.core import telemetry
from agentic.core.config import settings
from evals.datasets.scenarios import Scenario
from evals.datasets.tasks import Task

ENVIRONMENT = "eval"
_ITEM = "langfuse.experiment.item.id"
_TEXT_MAX = 20_000  # characters of one attribute's JSON (a transcript, a goal)
_RETRIES = 6
_WRITE_GAP_S = 0.7  # between item writes: at most ~85 a minute, under Hobby's 100
_SCORE_BATCH = 500  # scores per call: a few hundred bytes each, far under the 5 MB request limit
_experiment: contextvars.ContextVar[dict | None] = contextvars.ContextVar("langfuse_experiment", default=None)


@dataclass(frozen=True)
class Config:
    base_url: str
    public_key: str
    secret_key: str

    @property
    def basic(self) -> str:
        return base64.b64encode(f"{self.public_key}:{self.secret_key}".encode()).decode()


def config(s: object = None) -> Config | None:
    """The keys through the agent's own config (core/config.py), so they come from wherever its other settings do:
    the agentic-<env> secret on AWS, or .env on a laptop."""
    s = s or settings
    public, secret = (s.langfuse_public_key or "").strip(), (s.langfuse_secret_key or "").strip()
    base = (s.langfuse_base_url or "https://cloud.langfuse.com").strip().rstrip("/")
    return Config(base, public, secret) if public and secret else None


class _Stamp(SpanProcessor):
    """Puts the experiment's and the item's attributes on every span started inside a conversation."""

    def on_start(self, span: Span, parent_context: otel_context.Context | None = None) -> None:
        if attrs := _experiment.get():
            span.set_attributes(attrs)


class _OnlyConversations(SpanProcessor):
    """Sends a span to Langfuse only when it belongs to a conversation (the warm-up turn stays local)."""

    def __init__(self, inner: SpanProcessor) -> None:
        self.inner = inner

    def on_end(self, span: ReadableSpan) -> None:
        if span.attributes and _ITEM in span.attributes:
            self.inner.on_end(span)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self.inner.force_flush(timeout_millis)


def attach(provider: TracerProvider, cfg: Config) -> None:
    """The evals' tracer provider (evals/metrics.py) also exports conversation spans to Langfuse."""
    provider.add_span_processor(_Stamp())
    exporter = OTLPSpanExporter(endpoint=f"{cfg.base_url}/api/public/otel/v1/traces",
                                headers={"Authorization": f"Basic {cfg.basic}", "x-langfuse-ingestion-version": "4"})
    provider.add_span_processor(_OnlyConversations(BatchSpanProcessor(exporter)))
    # Each model call's messages on its span (masked, as in dev), so a trace shows what the model saw and said.
    agent.settings = dataclasses.replace(agent.settings, otel_capture_content=True,
                                         otel_capture_content_source="evals")
    telemetry.settings = dataclasses.replace(telemetry.settings, otel_capture_content=True,
                                             otel_capture_content_source="evals")


class API:
    """The few public API calls the evals make: datasets, their items, scores (Basic auth: public:secret key).

    Langfuse Cloud limits them per minute (langfuse.com/faq/all/api-limits; Hobby: 100 for datasets and items,
    30 for other calls, scores among them). The first benchmark sent ~120 item upserts back to back, got 429, and
    went without Langfuse (2026-11-21). So a 429 waits its Retry-After and tries again, items are written only when
    new or changed, and scores go as lists, hundreds a call.
    """

    def __init__(self, cfg: Config, client: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.http = client or httpx.Client(base_url=cfg.base_url, auth=(cfg.public_key, cfg.secret_key), timeout=30)
        self.sleep = sleep
        self.rejected: list[str] = []  # why Langfuse turned scores down (a 207's errors)

    def _send(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        """One call, tried again after a 429 (waiting what its Retry-After says) or a 5xx."""
        for attempt in range(_RETRIES):
            response = self.http.request(method, path, **kwargs)
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt < _RETRIES - 1:
                wait = response.headers.get("Retry-After", "")
                self.sleep(min(60.0, float(wait)) if re.fullmatch(r"\d+(\.\d+)?", wait) else 2.0 ** (attempt + 1))
        return response

    def dataset(self, name: str, description: str) -> str:
        found = self._send("GET", f"/api/public/v2/datasets/{name}")
        if found.status_code == 404:
            found = self._send("POST", "/api/public/v2/datasets", json={"name": name, "description": description})
        found.raise_for_status()
        return found.json()["id"]

    def items(self, dataset: str) -> dict[str, dict]:
        """The dataset's items by id, every page."""
        found, page = {}, 1
        while True:
            response = self._send("GET", "/api/public/dataset-items",
                                  params={"datasetName": dataset, "page": page, "limit": 100})
            response.raise_for_status()
            body = response.json()
            found |= {item["id"]: item for item in body.get("data") or []}
            if page >= (body.get("meta") or {}).get("totalPages", 1):
                return found
            page += 1

    def item(self, dataset: str, item_id: str, input_: object, expected: object, metadata: dict) -> None:
        self._send("POST", "/api/public/dataset-items", json={  # upserted on its id
            "datasetName": dataset, "id": item_id, "input": input_, "expectedOutput": expected,
            "metadata": metadata}).raise_for_status()

    def scores(self, bodies: list[dict]) -> tuple[int, int]:
        """Sends scores as lists (POST /api/public/scores takes one); returns (accepted, rejected).
        202 = all of a list accepted; 207 = some turned down, with why (kept in `rejected`)."""
        accepted = rejected = 0
        for start in range(0, len(bodies), _SCORE_BATCH):
            batch = bodies[start:start + _SCORE_BATCH]
            response = self._send("POST", "/api/public/scores", json=batch)
            response.raise_for_status()
            if response.status_code == 207:
                result = response.json()
                accepted, rejected = accepted + result.get("accepted", 0), rejected + result.get("rejected", 0)
                self.rejected += [e.get("message", "") for e in result.get("errors") or []]
            else:
                accepted += len(batch)
        return accepted, rejected


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:_TEXT_MAX]


def _plain(value: object) -> object:
    """As it reads back from Langfuse's JSON (tuples are lists), to tell a changed item from an unchanged one."""
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def _input(item: Scenario | Task) -> dict:
    if isinstance(item, Task):
        return {"goal": item.goal, "language": item.language, "max_turns": item.max_turns}
    return {"turns": item.turns, **({"warmup": item.warmup} if item.warmup else {}),
            **({"options": item.options} if item.options else {})}


def _expected(item: Scenario | Task) -> dict:
    """The rules it's held to, as set (not left at their defaults): what a reviewer reads the transcript against.
    A task always says where it must end, None being "at neither checkout nor RSVP"."""
    skip = {"name", "turns", "warmup", "goal", "needs", "options", "category", "language", "max_turns"}

    def default(f: dataclasses.Field) -> object:
        if f.default is not dataclasses.MISSING:
            return f.default
        return f.default_factory() if f.default_factory is not dataclasses.MISSING else dataclasses.MISSING

    rules = {f.name: getattr(item, f.name) for f in fields(item)
             if f.name not in skip and getattr(item, f.name) != default(f)}
    return {"handoff": item.handoff, **rules} if isinstance(item, Task) else rules


class Experiments:
    """A run's experiments in Langfuse: one per model and repeat, one trace per conversation, checks as scores."""

    def __init__(self, api: API, provider: TracerProvider, run: dict, items: list[Scenario | Task]) -> None:
        self.api, self.provider, self.run = api, provider, run
        self.base_url = str(api.http.base_url).rstrip("/")
        self.suite = run["suite"]
        self.dataset = f"mitra-evals-{self.suite}"
        self.dataset_id = api.dataset(self.dataset, f"Mitra's eval {self.suite} (Agentic-Service evals/datasets/)")
        # Only what's new or changed since the last run is written: usually nothing, at most one a scenario.
        have, self.items_written = api.items(self.dataset), 0
        for item in items:
            body = {"input": _input(item), "expectedOutput": _expected(item),
                    "metadata": {"category": item.category, "needs": list(item.needs)}}
            known = have.get(self.item_id(item))
            if known and all(_plain(known.get(k)) == _plain(v) for k, v in body.items()):
                continue
            if self.items_written:
                api.sleep(_WRITE_GAP_S)
            api.item(self.dataset, self.item_id(item), body["input"], body["expectedOutput"], body["metadata"])
            self.items_written += 1
        self.pending: list[dict] = []
        self.names: set[str] = set()
        self.traces = 0  # conversations sent, each one trace
        self.tracer = provider.get_tracer("evals.langfuse")

    def item_id(self, item: Scenario | Task) -> str:
        return f"{self.dataset}:{_slug(item.name)}"

    def _experiment(self, model: str, run_no: int) -> dict:
        name = f"{model} #{run_no} · {self.run['run_id']}"
        self.names.add(name)
        meta = {"run_id": self.run["run_id"], "model": model, "repeat": run_no, "suite": self.suite,
                "commit": self.run["git"]["commit"][:12], "branch": self.run["git"]["branch"],
                "dirty": self.run["git"]["dirty"], "catalogue": self.run["catalogue"]["source"]}
        return {"langfuse.experiment.id": f"{self.run['run_id']}:{model}:{run_no}", "langfuse.experiment.name": name,
                "langfuse.experiment.dataset.id": self.dataset_id, "langfuse.environment": ENVIRONMENT,
                **{f"langfuse.experiment.metadata.{k}": v for k, v in meta.items()}}

    @contextmanager
    def conversation(self, item: Scenario | Task, model: str, run_no: int) -> Iterator[Callable[[dict], None]]:
        """Plays inside its own trace; call the yielded function with the conversation's record when graded."""
        attrs = {**self._experiment(model, run_no), _ITEM: self.item_id(item)}
        token = _experiment.set(attrs)
        self.traces += 1
        record: dict = {}
        try:
            # An empty context: no parent, so each conversation is its own trace.
            with self.tracer.start_as_current_span(f"eval {item.name}", context=otel_context.Context()) as root:
                span_id = format(root.get_span_context().span_id, "016x")
                trace_id = format(root.get_span_context().trace_id, "032x")
                item_attrs = {**attrs, "langfuse.experiment.item.root_observation_id": span_id}
                _experiment.set(item_attrs)
                root.set_attributes({"langfuse.experiment.item.root_observation_id": span_id,
                                     "langfuse.trace.name": f"{item.name} · {model}",
                                     "langfuse.observation.input": _json(_input(item)),
                                     "langfuse.experiment.item.expected_output": _json(_expected(item)),
                                     "langfuse.experiment.item.metadata.category": item.category,
                                     "langfuse.experiment.description": f"Mitra evals {self.suite}, "
                                                                        f"{self.run['catalogue']['source']} catalogue"})
                yield record.update
                root.set_attribute("langfuse.observation.output", _json(_output(record)))
        finally:
            _experiment.reset(token)
        if record:
            self.pending += _scores(record, trace_id, span_id)

    def close(self) -> tuple[int, int]:
        """Sends the conversations' spans, then their scores (a score names a trace that should exist by then).
        Returns (scores accepted, scores rejected)."""
        self.provider.force_flush()
        result = self.api.scores(self.pending)
        self.pending = []
        return result


def _output(record: dict) -> dict:
    turns = [{"user": t["user"], "reply": t["reply"], "tools": t["tools"], "cards": t["cards"], "fails": t["fails"]}
             for t in record.get("turns") or []]
    return {"passed": record.get("passed"), "fails": record.get("fails"), "turns": turns, "end": record.get("outcome")}


def _scores(record: dict, trace_id: str, span_id: str) -> list[dict]:
    """Each score once: its id is the trace and the name, so sending it again replaces it."""
    def score(name: str, value: float, data_type: str = "BOOLEAN", comment: str = "") -> dict:
        return {"id": f"{trace_id}-{_slug(name)}", "traceId": trace_id, "observationId": span_id, "name": name,
                "value": value, "dataType": data_type, "comment": comment or None, "environment": ENVIRONMENT,
                "metadata": {"discarded": bool(record.get("discarded"))}}
    # Each score is a billable Langfuse unit, so a check's own pass/fail and the cost aren't sent: `passed` names the
    # failed checks, the run's record (evals/record.py) has every check, and Langfuse sums cost from the model calls.
    out = [score("passed", 1 if record["passed"] else 0, comment=", ".join(record["fails"])),
           score("success", 1 if record["success"] else 0, comment=", ".join(record["critical"]))]
    if record.get("discarded"):
        out.append(score("discarded", 1, comment=", ".join(record.get("customer_errors") or [])))
    verdict = record.get("judge") or {}
    if verdict.get("verdicts"):  # the LLM judge (evals/graders/judge.py): beside the checks, not one of them
        reasons = "; ".join(f"{c}: {verdict['verdicts'][c]['reason']}" for c in verdict["failed"])
        out.append(score("judge.passed", 1 if verdict["passed"] else 0, comment=reasons))
        out += [score(f"judge.{c}", 1 if v["verdict"] == "pass" else 0, comment=v["reason"])
                for c, v in verdict["verdicts"].items() if v["verdict"] != "n/a"]
    return out
