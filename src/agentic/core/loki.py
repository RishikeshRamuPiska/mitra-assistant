"""
Ships the service's log lines to Grafana Cloud Loki, as the backend's Loki4j appender and communitie-web's
lib/lokiShipper.ts do, so the assistant's logs sit next to theirs in Grafana.

stdout (the host's log stream) stays the durable copy; this is a second, lossy leg. Nothing ever waits on Loki:
emit() only appends to a bounded queue (a full queue drops the line), a background thread pushes batches, and a
failed push drops its batch. Failures are reported to stdout at most once a minute, never through logging, so a
Loki outage can't feed itself.

The same shape as the backend's Loki4j appender (logback-spring.xml): labels are only service, env and level (low
cardinality, with Logback's level names INFO / WARN / ERROR), and each line is the backend's JsonLayout JSON
(core/logging.log_fields: @timestamp, level, logger_name, thread_name, message, stack_trace, correlation_id, id), so
`{env="dev"} | json | correlation_id="..."` follows one request through the backend and the assistant. A bearer
token or JWT still in a line is masked before it leaves (a last resort, like the backend's CredentialLeakFilter,
not a reason to log one).

Off unless loki.url is set (the agentic-<env> secret: loki.url, loki.username = the stack's numeric Loki user,
loki.password = a token that can write logs). Started and stopped by the app's lifespan, like tracing.
"""
from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from collections import deque
from datetime import UTC, datetime

import httpx

from agentic.core.config import settings
from agentic.core.logging import SERVICE_NAME, MdcFilter, level_name, log_fields

PUSH_PATH = "/loki/api/v1/push"
_CREDENTIALS = (re.compile(r"Bearer\s+[\w.~+/-]+=*", re.IGNORECASE), re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"))
_DIAGNOSTIC_INTERVAL_S = 60.0

_handler: LokiHandler | None = None


def push_url(url: str) -> str:
    """The stack's base URL or the full push URL (the backend's secret holds the latter) -> the push URL."""
    base = url.strip().rstrip("/")
    return base if base.endswith(PUSH_PATH) else f"{base}{PUSH_PATH}"


def mask_credentials(line: str) -> str:
    for pattern in _CREDENTIALS:
        line = pattern.sub("[REDACTED]", line)
    return line


class LokiHandler(logging.Handler):
    """Queues each record as a JSON line; a daemon thread pushes them in batches. Never blocks, never raises.
    Sizes as the backend's: batches of up to 1,000 lines, 5-second push timeout, a queue of 8,192."""

    def __init__(self, url: str, username: str, password: str, env: str, *, max_queue: int = 8192,
                 max_batch: int = 1000, interval_s: float = 1.0, timeout_s: float = 5.0,
                 client: httpx.Client | None = None) -> None:
        super().__init__()
        self.url, self.env = push_url(url), env
        self.max_queue, self.max_batch, self.interval_s = max_queue, max_batch, interval_s
        auth = (username, password) if username or password else None
        self.client = client or httpx.Client(timeout=timeout_s, auth=auth)
        self.queue: deque[tuple[int, str, str]] = deque()  # (unix ns, level label, line)
        self.dropped = 0
        self._queue_lock = threading.Lock()
        self._push_lock = threading.Lock()  # one drain at a time: the thread's and close()'s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_diagnostic = float("-inf")

    def emit(self, record: logging.LogRecord) -> None:
        # Each push is an httpx request, which httpx logs at INFO: shipping that line would make the next push.
        if record.name.startswith(("httpx", "httpcore")) and record.levelno < logging.WARNING:
            return
        try:
            line = json.dumps(log_fields(record), ensure_ascii=False, default=str)
            with self._queue_lock:
                if len(self.queue) >= self.max_queue:
                    self.dropped += 1
                    return
                self.queue.append((int(record.created * 1e9), level_name(record), line))
        except Exception:  # noqa: BLE001 -- a log line must never break the caller
            self.handleError(record)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="loki-shipper", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            self.flush()

    def flush(self) -> None:
        """Pushes everything queued, in batches. Never raises."""
        with self._push_lock:
            self._report_drops()
            while True:
                with self._queue_lock:
                    batch = [self.queue.popleft() for _ in range(min(self.max_batch, len(self.queue)))]
                if not batch:
                    return
                self._push(batch)

    def close(self) -> None:
        """Stops the thread and pushes what's queued, best effort."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_s + 1)
            self._thread = None
        self.flush()
        self.client.close()
        super().close()

    def body(self, batch: list[tuple[int, str, str]]) -> dict:
        """One stream per level: labels stay service/env/level, never anything per request."""
        streams: dict[str, dict] = {}
        for ns, level, line in batch:
            stream = streams.setdefault(level, {"stream": {"service": SERVICE_NAME, "env": self.env, "level": level},
                                                "values": []})
            stream["values"].append([str(ns), mask_credentials(line)])
        return {"streams": list(streams.values())}

    def _push(self, batch: list[tuple[int, str, str]]) -> None:
        try:
            response = self.client.post(self.url, json=self.body(batch))
            if response.status_code >= 300:
                self._diagnose(f"Loki push rejected ({response.status_code}), {len(batch)} lines dropped: "
                               f"{response.text[:200]}")
        except httpx.HTTPError as e:
            self._diagnose(f"Loki push failed ({type(e).__name__}), {len(batch)} lines dropped")

    def _report_drops(self) -> None:
        if self.dropped and self._diagnose(f"Loki queue full, {self.dropped} lines dropped"):
            self.dropped = 0

    def _diagnose(self, message: str) -> bool:
        """To stdout (the host's logs), at most once a minute; never through logging, which would come back here."""
        now = time.monotonic()
        if now - self._last_diagnostic < _DIAGNOSTIC_INTERVAL_S:
            return False
        self._last_diagnostic = now
        try:
            sys.stdout.write(f"{datetime.now(UTC).isoformat(timespec='seconds')} WARN [loki] {message}\n")
            sys.stdout.flush()
        except Exception:  # noqa: BLE001, S110 -- a broken stdout must not break the push loop either
            pass
        return True


def init_logging() -> bool:
    """Adds the Loki handler to the root logger when loki.url is set. Returns whether it's on."""
    global _handler
    if _handler is not None or not settings.loki_url:
        return _handler is not None
    _handler = LokiHandler(settings.loki_url, settings.loki_username, settings.loki_password, settings.profile)
    _handler.addFilter(MdcFilter())  # correlation_id and id, as on the stdout line
    logging.getLogger().addHandler(_handler)
    _handler.start()
    logging.getLogger(__name__).info("logs to Loki on: %s (env=%s)", _handler.url, settings.profile)
    return True


def shutdown_logging() -> None:
    """Flushes and removes the handler (bounded by the push timeout)."""
    global _handler
    if _handler is not None:
        logging.getLogger().removeHandler(_handler)
        _handler.close()
        _handler = None
