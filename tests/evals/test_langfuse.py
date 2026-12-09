"""Langfuse experiments (plan §10): the dataset and its items, one linked trace per conversation, checks as scores."""
import json
from types import SimpleNamespace

import httpx
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from evals import langfuse
from evals.datasets.scenarios import Scenario

_RUN = {"run_id": "20261121T090000Z-run-abc123", "suite": "scenarios",
        "git": {"commit": "0123456789abcdef", "branch": "feat/x", "dirty": False}, "catalogue": {"source": "dummy"}}
_CHECKOUT = Scenario("checkout", ["I want to book {paid}", "yes"], needs=("paid",), expect_card="action:checkout",
                     category="booking")
_ITEM = {"id": "mitra-evals-scenarios:checkout", "input": {"turns": ["I want to book {paid}", "yes"]},
         "expectedOutput": {"expect_card": "action:checkout"}, "metadata": {"category": "booking", "needs": ["paid"]}}


def _api(sent: list, items: list | None = None, replies: dict | None = None) -> langfuse.API:
    """A fake Langfuse: no dataset yet, `items` already in it; `replies` overrides a (method, path)'s answers."""
    queue = {k: list(v) for k, v in (replies or {}).items()}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        sent.append((request.method, request.url.path, body))
        if queue.get((request.method, request.url.path)):
            return queue[(request.method, request.url.path)].pop(0)
        if request.url.path == "/api/public/dataset-items" and request.method == "GET":
            return httpx.Response(200, json={"data": items or [], "meta": {"page": 1, "totalPages": 1}})
        if request.method == "GET":
            return httpx.Response(404)
        if request.url.path == "/api/public/scores":
            return httpx.Response(202, json={"message": "Accepted"})
        return httpx.Response(200, json={"id": "ds-1"})

    client = httpx.Client(base_url="https://lf.example", transport=httpx.MockTransport(handler))
    waits: list[float] = []
    api = langfuse.API(langfuse.Config("https://lf.example", "pk", "sk"), client, sleep=waits.append)
    api.waits = waits
    return api


def test_each_conversation_is_one_trace_linked_to_its_experiment_and_scored() -> None:
    sent, spans = [], InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(langfuse._Stamp())  # what attach() adds, minus the OTLP export
    provider.add_span_processor(SimpleSpanProcessor(spans))
    experiments = langfuse.Experiments(_api(sent), provider, _RUN, [_CHECKOUT])
    assert [(m, p) for m, p, _ in sent] == [
        ("GET", "/api/public/v2/datasets/mitra-evals-scenarios"), ("POST", "/api/public/v2/datasets"),
        ("GET", "/api/public/dataset-items"), ("POST", "/api/public/dataset-items")]
    assert sent[3][2] == {"datasetName": "mitra-evals-scenarios", **{k: v for k, v in _ITEM.items()}}
    assert experiments.items_written == 1

    with experiments.conversation(_CHECKOUT, "sarvam-105b", 2) as graded:
        with provider.get_tracer("agent").start_as_current_span("chat sarvam-105b"):  # the agent's own span
            pass
        graded({"passed": False, "success": False, "fails": ["NO-CARD:action:checkout"],
                "critical": ["NO-CARD:action:checkout"], "calls": [{"cost_inr": 0.05}, {"cost_inr": 0.07}],
                "checks": [{"name": "expect_card", "passed": False, "failures": ["NO-CARD:action:checkout"]}],
                "turns": [{"user": "yes", "reply": "Done", "tools": [], "cards": [], "fails": []}]})
    chat, root = spans.get_finished_spans()
    span_id = format(root.context.span_id, "016x")
    assert root.parent is None and chat.parent.span_id == root.context.span_id  # one trace, the agent under it
    for span in (root, chat):
        assert span.attributes["langfuse.experiment.name"] == "sarvam-105b #2 · 20261121T090000Z-run-abc123"
        assert span.attributes["langfuse.experiment.dataset.id"] == "ds-1"
        assert span.attributes["langfuse.experiment.item.id"] == "mitra-evals-scenarios:checkout"
        assert span.attributes["langfuse.experiment.metadata.commit"] == "0123456789ab"
        assert span.attributes["langfuse.environment"] == "eval"
    assert chat.attributes["langfuse.experiment.item.root_observation_id"] == span_id
    assert root.attributes["langfuse.experiment.item.root_observation_id"] == span_id
    assert json.loads(root.attributes["langfuse.observation.output"])["fails"] == ["NO-CARD:action:checkout"]

    assert experiments.traces == 1
    sent.clear()
    assert experiments.close() == (2, 0)
    [(method, path, batch)] = sent  # every score in one call, as a list
    assert (method, path) == ("POST", "/api/public/scores")
    scores = {body["name"]: body for body in batch}
    # No score per check and none for cost: each is a billable unit, and `passed` already names the failed checks.
    assert set(scores) == {"passed", "success"}
    trace_id = format(root.context.trace_id, "032x")
    assert all(s["traceId"] == trace_id and s["observationId"] == span_id for s in scores.values())
    assert scores["passed"]["value"] == 0 and scores["passed"]["dataType"] == "BOOLEAN"
    assert scores["passed"]["comment"] == "NO-CARD:action:checkout"
    assert scores["passed"]["id"] == f"{trace_id}-passed"  # sent again, it replaces itself


def test_the_judges_verdicts_are_scores_beside_the_checks() -> None:
    record = {"passed": True, "success": True, "fails": [], "critical": [], "calls": [], "checks": [],
              "judge": {"verdicts": {"answered": {"reason": "Answers the date question.", "verdict": "pass"},
                                     "fit": {"reason": "Nothing suggested.", "verdict": "n/a"},
                                     "grounded": {"reason": "Says parking is free; no result says so.",
                                                  "verdict": "fail"},
                                     "tone": {"reason": "Short and warm.", "verdict": "pass"}},
                        "passed": False, "failed": ["grounded"], "cost_inr": 0.4, "error": None}}
    scores = {s["name"]: s for s in langfuse._scores(record, "t" * 32, "s" * 16)}
    assert scores["judge.passed"]["value"] == 0
    assert scores["judge.passed"]["comment"] == "grounded: Says parking is free; no result says so."
    assert scores["judge.grounded"]["value"] == 0 and scores["judge.answered"]["value"] == 1
    assert "judge.fit" not in scores  # n/a: nothing to score
    unjudged = {**record, "judge": {**record["judge"], "verdicts": None, "error": "APITimeoutError"}}
    assert not {n for n in (s["name"] for s in langfuse._scores(unjudged, "t" * 32, "s" * 16)) if "judge" in n}


def test_an_unchanged_item_isnt_written_again() -> None:
    # The first benchmark upserted ~120 items back to back and Langfuse answered 429 (2026-11-21).
    sent = []
    experiments = langfuse.Experiments(_api(sent, items=[{**_ITEM, "status": "ACTIVE"}]), TracerProvider(), _RUN,
                                       [_CHECKOUT])
    assert experiments.items_written == 0 and ("POST", "/api/public/dataset-items") not in {(m, p) for m, p, _ in sent}


def test_a_429_waits_its_retry_after_and_tries_again() -> None:
    sent = []
    api = _api(sent, replies={("POST", "/api/public/dataset-items"): [
        httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(429), httpx.Response(200, json={})]})
    api.item("mitra-evals-scenarios", "x", {}, {}, {})
    assert len(sent) == 3 and api.waits == [7.0, 4.0]  # its Retry-After, then backing off


def test_scores_go_in_lists_and_a_207_counts_the_rejected() -> None:
    sent = []
    partial = httpx.Response(207, json={"accepted": 499, "rejected": 1, "errors": [{"message": "trace not found"}]})
    api = _api(sent, replies={("POST", "/api/public/scores"): [partial]})
    assert api.scores([{"name": f"s{i}"} for i in range(1200)]) == (499 + 500 + 200, 1)
    assert [len(body) for _, _, body in sent] == [500, 500, 200] and api.rejected == ["trace not found"]


def test_only_conversation_spans_go_to_langfuse() -> None:
    kept = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(langfuse._Stamp())
    provider.add_span_processor(langfuse._OnlyConversations(SimpleSpanProcessor(kept)))
    with provider.get_tracer("agent").start_as_current_span("chat warm-up"):  # outside any conversation
        pass
    assert kept.get_finished_spans() == ()


def test_the_keys_come_through_the_agents_config() -> None:
    def settings(**kw):
        return SimpleNamespace(**{"langfuse_public_key": "", "langfuse_secret_key": "", "langfuse_base_url": "",
                                  **kw})
    assert langfuse.config(settings()) is None
    cfg = langfuse.config(settings(langfuse_public_key="pk-lf-1", langfuse_secret_key="sk-lf-2"))
    assert cfg.base_url == "https://cloud.langfuse.com" and cfg.basic == "cGstbGYtMTpzay1sZi0y"  # pk-lf-1:sk-lf-2
    us = langfuse.config(settings(langfuse_public_key="a", langfuse_secret_key="b",
                                  langfuse_base_url="https://us.cloud.langfuse.com/"))
    assert us.base_url == "https://us.cloud.langfuse.com"
