"""Shipping logs to Grafana Cloud Loki (core/loki.py): labels, masking, never blocking, and on only when configured."""
import dataclasses
import json
import logging
import sys

import httpx

from agentic.core import loki
from agentic.core.logging import JsonFormatter, MdcFilter, bind_request_context


def _handler(sent: list, status: int = 204, **kwargs) -> loki.LokiHandler:
    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(status, text="rejected" if status >= 300 else "")

    client = httpx.Client(transport=httpx.MockTransport(respond), auth=("1766725", "glc_token"))
    handler = loki.LokiHandler("https://logs.example.test", "1766725", "glc_token", "dev", client=client, **kwargs)
    handler.addFilter(MdcFilter())
    return handler


def _log(handler: logging.Handler, level: int, message: str, *args, name: str = "agentic.test", exc_info=None):
    logger = logging.getLogger(name)
    record = logger.makeRecord(name, level, __file__, 1, message, args, exc_info)
    handler.handle(record)


def test_the_push_url_takes_a_base_url_or_the_full_push_url() -> None:
    for url in ("https://logs.example.test", "https://logs.example.test/",
                "https://logs.example.test/loki/api/v1/push"):
        assert loki.push_url(url) == "https://logs.example.test/loki/api/v1/push"


def test_lines_go_one_stream_per_level_with_only_service_env_and_level_as_labels() -> None:
    sent: list = []
    handler = _handler(sent)
    bind_request_context("corr-1", "user-9")
    _log(handler, logging.INFO, "turn done in %d ms", 812)
    _log(handler, logging.WARNING, "backend slow")
    _log(handler, logging.INFO, "second")
    handler.flush()
    [request] = sent
    assert str(request.url) == "https://logs.example.test/loki/api/v1/push"
    assert request.headers["authorization"].startswith("Basic ")
    streams = {s["stream"]["level"]: s for s in json.loads(request.content)["streams"]}
    assert set(streams) == {"INFO", "WARN"}  # WARNING is labelled WARN, as the Java and Node services do
    assert streams["INFO"]["stream"] == {"service": "agentic-service", "env": "dev", "level": "INFO"}
    first = json.loads(streams["INFO"]["values"][0][1])
    assert first["message"] == "turn done in 812 ms" and first["correlation_id"] == "corr-1" and first["id"] == "user-9"
    assert len(streams["INFO"]["values"]) == 2 and streams["INFO"]["values"][0][0].isdigit()  # unix ns


def test_a_token_still_in_a_line_is_masked_before_it_leaves() -> None:
    sent: list = []
    handler = _handler(sent)
    _log(handler, logging.ERROR, "auth header was Bearer abc.def-ghi and jwt eyJhbGciOiJI.eyJzdWIiOiIx.c2lnbmF0dXJl")
    handler.flush()
    line = json.loads(sent[0].content)["streams"][0]["values"][0][1]
    assert "abc.def-ghi" not in line and "eyJhbGciOiJI" not in line and line.count("[REDACTED]") == 2


def test_exceptions_travel_as_a_field() -> None:
    sent: list = []
    handler = _handler(sent)
    try:
        raise ValueError("boom")
    except ValueError:
        _log(handler, logging.ERROR, "turn failed", exc_info=sys.exc_info())
    handler.flush()
    line = json.loads(json.loads(sent[0].content)["streams"][0]["values"][0][1])
    assert "ValueError: boom" in line["stack_trace"]  # the backend's field name


def test_lines_carry_the_backends_field_names_on_loki_and_on_stdout() -> None:
    """The same names as Backend-Service logback-spring.xml (Loki4j JsonLayout, LogstashEncoder), so one LogQL
    query reads both services."""
    sent: list = []
    handler = _handler(sent)
    bind_request_context("corr-7", None)  # no user yet: id is left out, as the backend leaves an unset MDC key out
    _log(handler, logging.WARNING, "slow backend: %s ms", 2100, name="agentic.tools")
    handler.flush()
    line = json.loads(json.loads(sent[0].content)["streams"][0]["values"][0][1])
    assert set(line) == {"@timestamp", "level", "logger_name", "thread_name", "message", "correlation_id"}
    assert line["level"] == "WARN" and line["logger_name"] == "agentic.tools"
    assert line["message"] == "slow backend: 2100 ms"

    record = logging.getLogger("agentic.tools").makeRecord("agentic.tools", logging.INFO, __file__, 1, "hi", (), None)
    MdcFilter().filter(record)
    stdout = json.loads(JsonFormatter("prod").format(record))
    assert stdout["service"] == "agentic-service" and stdout["env"] == "prod"  # LogstashEncoder's customFields
    assert stdout["level"] == "INFO" and stdout["correlation_id"] == "corr-7" and "@timestamp" in stdout


def test_a_full_queue_drops_and_a_failed_push_is_swallowed(capsys) -> None:
    sent: list = []
    handler = _handler(sent, status=500, max_queue=2)
    for n in range(5):
        _log(handler, logging.INFO, "line %d", n)
    assert len(handler.queue) == 2 and handler.dropped == 3
    handler.flush()  # rejected by Loki: dropped, reported to stdout, nothing raised
    assert len(sent) == 1 and not handler.queue
    assert "[loki] Loki queue full, 3 lines dropped" in capsys.readouterr().out


def test_httpx_request_lines_are_never_shipped() -> None:
    # Each push is an httpx request that httpx logs at INFO: shipping it would make another push, forever.
    sent: list = []
    handler = _handler(sent)
    _log(handler, logging.INFO, "HTTP Request: POST https://logs.example.test", name="httpx")
    _log(handler, logging.WARNING, "connection pool full", name="httpcore.connection")
    assert len(handler.queue) == 1  # only the warning


def test_off_without_a_url_and_on_with_one(monkeypatch) -> None:
    monkeypatch.setattr(loki, "settings", dataclasses.replace(loki.settings, loki_url=""))
    assert loki.init_logging() is False and loki._handler is None
    monkeypatch.setattr(loki, "settings", dataclasses.replace(loki.settings, loki_url="https://logs.example.test",
                                                              loki_username="1", loki_password="t"))
    monkeypatch.setattr(loki.LokiHandler, "start", lambda self: None)  # no thread, no network in a test
    monkeypatch.setattr(loki.LokiHandler, "flush", lambda self: None)
    try:
        assert loki.init_logging() is True
        assert loki._handler in logging.getLogger().handlers
    finally:
        loki.shutdown_logging()
    assert loki._handler is None
