"""
Logging + PII-safe helpers, modeled on the Java backend's `utils/SafeLog`.

Conventions carried over from the backend:
- Sanitize user-controlled values before logging to prevent log injection (strip CR/LF).
- Lazy formatting — never build strings the active log level would discard.
- Never log PII (name/email/phone) or secrets in the clear; use `redact()` / `mask_*`.

Python's stdlib logging already defers `%`-formatting until a record is emitted, so passing
args (`safe_info(logger, "x=%s", value)`) gives the same lazy behavior as SLF4J's builder.
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from datetime import UTC, datetime
from typing import Any

_configured = False

# ---- MDC (request context) -----------------------------------------------------------------
# Python equivalent of SLF4J's MDC. The Java backend logs `[%X{correlation_id}] [%X{id}]`; we
# carry the same two fields per request via contextvars (isolated per asyncio task) and stamp
# them onto every log record. `id` is the agent's user identity = the Supabase auth user id (JWT
# `sub`), bound by the route once core.auth has verified the caller; "-" until then.

# Header name matches the backend (CommunitieConstants.CORRELATION_ID) so the id flows across
# services unchanged. MDC keys also match the backend: "correlation_id" and "id".
CORRELATION_ID_HEADER = "correlation_id"
_MDC_ABSENT = "-"

correlation_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "correlation_id", default=_MDC_ABSENT
)
user_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("id", default=_MDC_ABSENT)


def _scrub(value: str | None) -> str:
    """Strip CR/LF from MDC values before they reach a log line (log-injection guard)."""
    if not value:
        return _MDC_ABSENT
    return value.replace("\n", "_").replace("\r", "_")


def bind_request_context(correlation_id: str | None, user_id: str | None = None) -> str:
    """Bind correlation id + user id for the current request/task. Returns the bound correlation id."""
    cid = _scrub(correlation_id)
    correlation_id_var.set(cid)
    user_id_var.set(_scrub(user_id))
    return cid


def set_user_id(user_id: str | None) -> None:
    """Refine the user id once known (after core.auth verifies the caller's access token)."""
    user_id_var.set(_scrub(user_id))


def get_correlation_id() -> str:
    """Current correlation id (for forwarding to downstream services)."""
    return correlation_id_var.get()


class MdcFilter(logging.Filter):
    """Stamps correlation_id + id onto every record, mirroring logback's %X{correlation_id}/%X{id}.
    On every handler that writes them: stdout here, Loki in core/loki.py."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = correlation_id_var.get()
        record.id = user_id_var.get()
        return True


# Health/readiness probes (ALB hits /healthz every few seconds) would flood uvicorn.access.
HEALTHCHECK_PATHS = ("/healthz", "/readyz")


class _HealthCheckAccessFilter(logging.Filter):
    """Drops uvicorn access-log lines for health-check paths; keeps all other request logs.

    uvicorn.access logs as `'%s - "%s %s HTTP/%s" %s'` with args
    (client_addr, method, path, http_version, status), so the path is args[2].
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            if args[2] in HEALTHCHECK_PATHS:
                return False
        return True


# ---- Log lines as the backend writes them ---------------------------------------------------
# The Java backend (Backend-Service logback-spring.xml) writes JSON on dev/prod stdout (LogstashEncoder) and to
# Loki (Loki4j JsonLayout) with these field names, so one LogQL or Logs Insights query reads every service.
SERVICE_NAME = "agentic-service"
_LEVEL_NAMES = {"WARNING": "WARN", "CRITICAL": "ERROR"}  # Logback's names, also the Loki `level` label
_exception_formatter = logging.Formatter()


def level_name(record: logging.LogRecord) -> str:
    return _LEVEL_NAMES.get(record.levelname, record.levelname)


def log_fields(record: logging.LogRecord) -> dict[str, Any]:
    """One record's JSON fields, named as the backend's: @timestamp, level, logger_name, thread_name, message,
    stack_trace (only with an exception), and the MDC keys correlation_id and id (only when bound)."""
    fields: dict[str, Any] = {
        "@timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
        "level": level_name(record),
        "logger_name": record.name,
        "thread_name": record.threadName,
        "message": record.getMessage(),
    }
    for key in ("correlation_id", "id"):
        value = getattr(record, key, _MDC_ABSENT)
        if value != _MDC_ABSENT:
            fields[key] = value
    if record.exc_info:
        fields["stack_trace"] = _exception_formatter.formatException(record.exc_info)
    return fields


class JsonFormatter(logging.Formatter):
    """stdout on dev/prod: the backend's LogstashEncoder line, with service and env as its customFields."""

    def __init__(self, env: str) -> None:
        super().__init__()
        self.env = env

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps({**log_fields(record), "service": SERVICE_NAME, "env": self.env},
                          ensure_ascii=False, default=str)


def setup_logging(level: str | None = None, profile: str | None = None) -> None:
    """Configure root logging once. Level from the arg (settings.log_level), else LOG_LEVEL env, else INFO.
    On dev and prod each stdout line is JSON, as the backend's are; elsewhere (a laptop, tests) readable text."""
    global _configured
    if _configured:
        return
    level = (level or os.getenv("LOG_LEVEL", "INFO")).upper()
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(MdcFilter())  # supply correlation_id + id to every record
    if profile in ("dev", "prod"):
        handler.setFormatter(JsonFormatter(profile))
    else:
        # Same field order as the backend's local TEXT_PATTERN.
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s %(levelname)s [%(correlation_id)s] [%(id)s] [%(name)s] %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S%z",
            )
        )
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    # Quiet noisy libraries.
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    # uvicorn sets up its own handlers before importing the app, and its access log doesn't propagate: its lines
    # would stay plain text and never reach Loki. Hand them to the root logger, the one format for every line.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    # Drop load-balancer health-check noise from the access log (/healthz, /readyz).
    logging.getLogger("uvicorn.access").addFilter(_HealthCheckAccessFilter())
    _configured = True


def _sanitize(value: Any) -> Any:
    """Strip CR/LF from string-like values to prevent log forging (Sonar S5145)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value.replace("\n", "_").replace("\r", "_")
    return value


def _emit(logger: logging.Logger, level: int, message: str, args: tuple[Any, ...]) -> None:
    if not logger.isEnabledFor(level):
        return
    # Trailing Exception becomes exc_info, like SafeLog's trailing-Throwable handling.
    exc = None
    if args and isinstance(args[-1], BaseException):
        exc = args[-1]
        args = args[:-1]
    logger.log(level, message, *(_sanitize(a) for a in args), exc_info=exc)


def safe_info(logger: logging.Logger, message: str, *args: Any) -> None:
    _emit(logger, logging.INFO, message, args)


def safe_warn(logger: logging.Logger, message: str, *args: Any) -> None:
    _emit(logger, logging.WARNING, message, args)


def safe_error(logger: logging.Logger, message: str, *args: Any) -> None:
    _emit(logger, logging.ERROR, message, args)


def safe_debug(logger: logging.Logger, message: str, *args: Any) -> None:
    _emit(logger, logging.DEBUG, message, args)


# ---- PII masking ---------------------------------------------------------------------------

def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return "***"
    local, _, domain = email.partition("@")
    head = local[0] if local else ""
    return f"{head}***@{domain}"


def mask_phone(phone: str | None) -> str:
    if not phone:
        return "***"
    digits = "".join(c for c in phone if c.isdigit())
    return f"***{digits[-4:]}" if len(digits) >= 4 else "***"


_PII_KEYS = {"name", "email", "phone", "customerName", "customerEmail", "customerPhone"}


def redact(value: Any) -> Any:
    """Recursively mask PII fields for audit/debug logging. Tool results are passed through here."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k in _PII_KEYS and isinstance(v, str):
                if "mail" in k.lower() or "@" in v:
                    out[k] = mask_email(v)
                elif k.lower().endswith("phone"):
                    out[k] = mask_phone(v)
                else:
                    out[k] = f"{v[:1]}***"
            else:
                out[k] = redact(v)
        return out
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + f"…(+{len(value) - 500} chars)"
    return value
