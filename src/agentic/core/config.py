"""
Application configuration — Spring-style layered config, mirroring the Java backend.

Resolution order (lowest precedence first; later wins), matching Spring's property sources:
  1. application.properties                  base / profile=local defaults
  2. application-<profile>.properties        APP_PROFILE=prod overrides base
  3. ${VAR} / ${VAR:default} in those files  resolved from process env
  4. process env (relaxed binding)           sarvam.api-key  <->  SARVAM_API_KEY -> highest

Secrets (the Sarvam key, Langfuse keys, ...) come only from the environment: a .env file locally, the
host's secret store when deployed. Nothing secret is ever in config/.

Fail fast (raise) if a required value is missing, so the service never boots half-configured.
Local dev: a .env file (python-dotenv) feeds process env, so SARVAM_API_KEY etc. keep working
without any properties edits.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from agentic.core import PROJECT_ROOT

logger = logging.getLogger(__name__)

# Non-secret runtime config lives in <repo>/config, outside the import path (see core.PROJECT_ROOT).
_CONFIG_DIR = PROJECT_ROOT / "config"
_PROFILE_KEY = "APP_PROFILE"
_DEFAULT_PROFILE = "local"

# ${VAR} or ${VAR:default} — Spring placeholder syntax.
_PLACEHOLDER = re.compile(r"\$\{([^:}]+)(?::([^}]*))?\}")


def _relaxed_env_key(key: str) -> str:
    """Spring relaxed binding: anthropic.api-key -> ANTHROPIC_API_KEY."""
    return key.upper().replace(".", "_").replace("-", "_")


def _resolve_placeholders(value: str) -> str:
    """Replace ${VAR} / ${VAR:default} with process-env values."""

    def repl(m: re.Match[str]) -> str:
        name, default = m.group(1), m.group(2)
        return os.environ.get(name, default if default is not None else "")

    return _PLACEHOLDER.sub(repl, value)


def _parse_properties(path: Path) -> dict[str, str]:
    """Minimal .properties reader: `key=value` lines; `#`/`!` comments and blanks skipped."""
    props: dict[str, str] = {}
    if not path.exists():
        return props
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line[0] in "#!" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        props[key.strip()] = _resolve_placeholders(value.strip())
    return props


def _load_properties(profile: str) -> dict[str, str]:
    """Base file, then the profile file layered on top (profile overrides base)."""
    props = _parse_properties(_CONFIG_DIR / "application.properties")
    if profile and profile != _DEFAULT_PROFILE:
        props.update(_parse_properties(_CONFIG_DIR / f"application-{profile}.properties"))
    return props


class _Config:
    """Layered lookup with Spring-like precedence: env > properties > default."""

    def __init__(self, props: dict[str, str]) -> None:
        self._props = props

    def get(self, key: str, default: str | None = None) -> str | None:
        snake = _relaxed_env_key(key)
        # 1. process env (relaxed binding); empty string is treated as unset. Highest.
        env_val = os.environ.get(snake)
        if env_val not in (None, ""):
            return env_val
        # 2. resolved properties.
        prop_val = self._props.get(key)
        if prop_val not in (None, ""):
            return prop_val
        return default

    def require(self, key: str) -> str:
        value = self.get(key)
        if value is None or not value.strip():
            raise RuntimeError(
                f"Required configuration '{key}' is missing "
                f"(set {_relaxed_env_key(key)} in env/.env or a .properties file)"
            )
        return value.strip()

    def source(self, key: str) -> str:
        """Which layer `get(key)` reads: "env", "properties" or "default"."""
        snake = _relaxed_env_key(key)
        if os.environ.get(snake) not in (None, ""):
            return "env"
        return "properties" if self._props.get(key) not in (None, "") else "default"

    def get_bool(self, key: str, default: bool) -> bool:
        v = self.get(key)
        return default if v is None else v.strip().lower() == "true"

    def get_int(self, key: str, default: int) -> int:
        v = self.get(key)
        return default if v is None or not v.strip() else int(v.strip())

    def get_float(self, key: str, default: float) -> float:
        v = self.get(key)
        return default if v is None or not v.strip() else float(v.strip())


_CHAT_ENDPOINTS = ("v1", "v2")
_AUTH_MODES = ("demo", "supabase")
# backend.api-url value that serves the backend in-process from the made-up catalogue (agentic/demo).
DEMO_BACKEND = "demo"


def _auth_mode(raw: str | None) -> str:
    """auth.mode, checked at boot: "supabase" verifies real app tokens, "demo" lets the demo page in."""
    mode = (raw or "demo").strip().lower()
    if mode not in _AUTH_MODES:
        raise ValueError(f"auth.mode must be one of {_AUTH_MODES}, not {raw!r}")
    return mode


def _chat_endpoint(raw: str | None) -> str:
    """chat.endpoint, checked at boot: a typo would otherwise fail every chat turn with a 404."""
    endpoint = (raw or "v1").strip().lower()
    if endpoint not in _CHAT_ENDPOINTS:
        raise ValueError(f"chat.endpoint must be one of {_CHAT_ENDPOINTS}, not {raw!r}")
    return endpoint


def parse_model_prices(raw: str | None) -> dict[str, tuple[float, float, float]]:
    """`model:input/cached/output, ...` in rupees per million tokens -> {model: (input, cached, output)}."""
    prices = {}
    for entry in (raw or "").split(","):
        if not entry.strip():
            continue
        model, _, rates = entry.strip().rpartition(":")
        values = [float(r) for r in rates.split("/")]
        if not model or len(values) != 3:
            raise RuntimeError(f"pricing.inr-per-million entry {entry.strip()!r} is not model:input/cached/output")
        prices[model] = (values[0], values[1], values[2])
    return prices


@dataclass(frozen=True)
class Settings:
    # Sarvam — chat completions model (agent loop) + voice STT/TTS share one api key
    model: str
    # Sarvam's endpoint for `model`: "v1" for Sarvam's own models, "v2" for the open-weight ones it hosts
    # (deepseekv4.1-flash-1017, gemma4, glm5.3-flash answer only there; core/llm.py).
    chat_endpoint: str
    max_tokens: int
    # None = thinking disabled (the default; serialized as JSON null, which is how Sarvam turns
    # it off). "low" | "medium" | "high" re-enable it — costs latency and completion tokens.
    reasoning_effort: str | None
    # Longest wait for the model to connect or send its next chunk. The SDK's default is 600 s,
    # which left a turn hanging for ten minutes when Sarvam stalled (2026-11-04 eval).
    chat_timeout_seconds: float
    # Rupees per million tokens, (input, cached input, output), by model. A model missing here gets
    # no cost on its trace spans rather than a guessed one.
    model_prices: dict[str, tuple[float, float, float]]

    # Persona — the assistant's name, substituted into prompts/identity.md and user-facing messages.
    persona_name: str

    # Backend integration (single source of truth; includes /api/v1 context path). "demo" = the made-up
    # catalogue served in-process (agentic/demo), so the service runs with no backend at all.
    backend_api_url: str
    # Per-call timeouts. A read timeout is never retried (tools/backend._is_transient), so this is the
    # longest one backend call can hold a turn.
    backend_connect_timeout_seconds: float
    backend_read_timeout_seconds: float

    # "supabase": the mobile app's signed-in users only (core/auth.py). "demo": no sign-in, for the demo page;
    # each browser is its own user (X-Installation-Id), and demo.* below caps the spend.
    auth_mode: str
    # Customer auth — same Supabase JWKS + issuer the backend's SupabaseJwtConfig verifies against.
    # Required only with auth.mode=supabase.
    supabase_jwks_uri: str
    supabase_issuer_uri: str
    # Mobile-app-only: X-App-Platform values accepted on /chat and /voice/offer. The JWT is the real
    # gate; this keeps browsers/scripts with a stolen token off the surface (spoofable, see design doc).
    allowed_platforms: tuple[str, ...]
    # Tokens with less life left are refused (401 token_expired) so the app refreshes + replays first.
    auth_min_token_remaining_seconds: int

    # Redis session store. "" = an in-process store (core/session/kv.py): one instance only, lost on restart.
    redis_url: str
    session_ttl_seconds: int

    # Guardrails / scaling
    rate_limit_per_minute: int
    keep_tool_results: int
    search_max_size: int

    # Feature flags (core/features.py): how long one user's answer from the backend is used as is, how long it
    # still serves while the backend can't answer, and the longest wait for that answer.
    features_cache_seconds: int
    features_stale_seconds: int
    features_timeout_seconds: float

    # Demo mode only: a code the demo page must send (X-Demo-Code; "" = open to anyone with the link), and
    # one per-minute cap on turns across every demo user, since anyone can mint a new browser id.
    demo_access_code: str
    demo_global_per_minute: int

    # CORS — browser origins allowed to call /chat. Empty in dev/prod (the app is native, needs no
    # CORS); set only for local browser test pages.
    cors_allow_origins: tuple[str, ...]

    # Ops
    log_level: str
    profile: str
    # Grafana Cloud Loki (core/loki.py): the push URL (or the stack's base URL), the numeric Loki user and a
    # token that can write logs. "" = logs only to stdout.
    loki_url: str
    loki_username: str
    loki_password: str

    # Observability (docs/ANALYTICS_DESIGN.md) — each layer is off while its endpoint/key is blank.
    otel_exporter_endpoint: str  # OTLP/HTTP base URL; "" = tracing off
    otel_exporter_headers: str  # "k=v,k2=v2" (auth); a secret
    otel_service_name: str
    otel_sample_ratio: float
    otel_capture_content: bool  # record masked message text on spans
    otel_capture_content_source: str  # the config layer that set it (env/properties/default)
    posthog_api_key: str  # "" = product events off
    posthog_host: str

    # Langfuse: the eval runs (python -m evals, docs/MODEL_BENCHMARK_PLAN.md §10) and the service's traces, one
    # Langfuse project per env. The Slack webhook: evals only. All from the environment (.env locally).
    langfuse_public_key: str  # "" = neither eval runs nor the service's traces go to Langfuse
    langfuse_secret_key: str
    langfuse_base_url: str
    evals_slack_webhook_url: str  # "" = no message when a run finishes
    # Evals only: the OpenAI models that judge Mitra's replies and can play the customer (evals/graders/judge.py,
    # evals/models.py). Eval conversations only, never a customer's: "" = no judge, no OpenAI customer.
    openai_api_key: str

    # Voice (Sarvam STT/TTS) — see docs/VOICE_BOT_DESIGN.md.
    voice_enabled: bool
    sarvam_api_key: str
    # Voice turns use their own chat model: sarvam-105b-conversations is post-trained for dialogue
    # and measured ~10x faster to first token than sarvam-105b (0.13s vs 1.52s, 2026-10-28 probe).
    voice_llm_model: str
    voice_language: str | None  # None = auto-detect (Sarvam "unknown")
    voice_stt_model: str
    voice_stt_mode: str  # transcribe | codemix | translit | translate (saaras:v4)
    voice_tts_model: str
    voice_tts_speaker: str
    voice_tts_pace: float
    voice_tts_codec: str
    voice_sample_rate: int
    voice_max_call_seconds: int
    voice_auth_wait_seconds: float
    voice_vad_high_sensitivity: bool
    voice_interrupt_min_speech_frames: int  # frames of speech before a barge-in counts (guards echo false-triggers)

    @staticmethod
    def load() -> Settings:
        load_dotenv()  # local dev convenience; no-op when the file is absent
        profile = (os.environ.get(_PROFILE_KEY) or _DEFAULT_PROFILE).strip() or _DEFAULT_PROFILE
        props = _load_properties(profile)

        cfg = _Config(props)
        auth_mode = _auth_mode(cfg.get("auth.mode", "demo"))
        # Supabase settings matter only when real app tokens are verified.
        supabase = cfg.require if auth_mode == "supabase" else (lambda key: (cfg.get(key, "") or "").strip())
        voice_enabled = cfg.get_bool("voice.enabled", False)
        return Settings(
            model=cfg.get("chat.model", "sarvam-105b"),
            chat_endpoint=_chat_endpoint(cfg.get("chat.endpoint", "v1")),
            max_tokens=cfg.get_int("chat.max-tokens", 1024),
            # Unset/blank -> None -> JSON null -> thinking off. Sarvam's own default is "low",
            # which spends reasoning tokens (billed as completion) on every turn.
            reasoning_effort=(cfg.get("chat.reasoning-effort") or "").strip().lower() or None,
            # Sarvam's first chunk comes in about 2 s; a 15 s silence is a stall, and the agent loop
            # retries a stalled round once (2026-11-04: two 30 s stalls in one 40-conversation run).
            chat_timeout_seconds=cfg.get_float("chat.timeout-seconds", 15.0),
            model_prices=parse_model_prices(cfg.get("pricing.inr-per-million")),
            persona_name=(cfg.get("persona.name", "Mitra") or "Mitra").strip(),
            backend_api_url=(cfg.get("backend.api-url", DEMO_BACKEND) or DEMO_BACKEND).strip().rstrip("/"),
            backend_connect_timeout_seconds=cfg.get_float("backend.connect-timeout-seconds", 2.0),
            backend_read_timeout_seconds=cfg.get_float("backend.read-timeout-seconds", 8.0),
            auth_mode=auth_mode,
            supabase_jwks_uri=supabase("supabase.jwks-uri"),
            supabase_issuer_uri=supabase("supabase.issuer-uri"),
            allowed_platforms=tuple(
                p.strip().lower()
                for p in (cfg.get("app.allowed-platforms", "ios,android") or "").split(",")
                if p.strip()
            ),
            auth_min_token_remaining_seconds=cfg.get_int("auth.min-token-remaining-seconds", 120),
            redis_url=(cfg.get("redis.url", "") or "").strip(),
            session_ttl_seconds=cfg.get_int("session.ttl-seconds", 1800),
            rate_limit_per_minute=cfg.get_int("rate-limit.per-minute", 30),
            # One booking turn can take search + event + tiers + cart. At 3, the event was stubbed out
            # before the tiers call and the model retyped its slot id from memory, wrongly (2026-11-04).
            keep_tool_results=cfg.get_int("keep.tool-results", 8),
            search_max_size=cfg.get_int("search.max-size", 10),
            features_cache_seconds=cfg.get_int("features.cache-seconds", 60),
            features_stale_seconds=cfg.get_int("features.stale-seconds", 600),
            features_timeout_seconds=cfg.get_float("features.timeout-seconds", 3.0),
            demo_access_code=(cfg.get("demo.access-code", "") or "").strip(),
            demo_global_per_minute=cfg.get_int("demo.global-per-minute", 20),
            cors_allow_origins=tuple(
                o.strip()
                for o in (cfg.get("cors.allow-origins", "") or "").split(",")
                if o.strip()
            ),
            log_level=(cfg.get("log.level", "INFO") or "INFO").strip().upper(),
            loki_url=(cfg.get("loki.url", "") or "").strip(),
            loki_username=(cfg.get("loki.username", "") or "").strip(),
            loki_password=(cfg.get("loki.password", "") or "").strip(),
            profile=profile,
            otel_exporter_endpoint=(cfg.get("otel.exporter.endpoint", "") or "").strip().rstrip("/"),
            otel_exporter_headers=(cfg.get("otel.exporter.headers", "") or "").strip(),
            otel_service_name=(cfg.get("otel.service-name", "agentic-service") or "agentic-service").strip(),
            otel_sample_ratio=min(1.0, max(0.0, cfg.get_float("otel.sample-ratio", 1.0))),
            otel_capture_content=cfg.get_bool("otel.capture-content", False),
            otel_capture_content_source=cfg.source("otel.capture-content"),
            posthog_api_key=(cfg.get("posthog.api-key", "") or "").strip(),
            posthog_host=(cfg.get("posthog.host", "https://eu.i.posthog.com") or "").strip().rstrip("/"),
            langfuse_public_key=(cfg.get("langfuse.public-key", "") or "").strip(),
            langfuse_secret_key=(cfg.get("langfuse.secret-key", "") or "").strip(),
            langfuse_base_url=(cfg.get("langfuse.base-url", "https://cloud.langfuse.com")
                               or "https://cloud.langfuse.com").strip().rstrip("/"),
            evals_slack_webhook_url=(cfg.get("evals.slack-webhook-url", "") or "").strip(),
            openai_api_key=(cfg.get("openai.api-key", "") or "").strip(),
            # Voice (Sarvam) — sarvam.api-key also drives the chat agent loop now, so it's always required.
            voice_enabled=voice_enabled,
            sarvam_api_key=cfg.require("sarvam.api-key"),
            voice_llm_model=cfg.get("voice.llm-model", "sarvam-105b-conversations"),
            # Blank or "unknown" -> None -> Sarvam auto-detects the spoken language.
            voice_language=(
                None if (cfg.get("voice.language") or "unknown").strip().lower() in ("", "unknown")
                else cfg.get("voice.language")
            ),
            voice_stt_model=cfg.get("voice.stt-model", "saaras:v4"),
            voice_stt_mode=cfg.get("voice.stt-mode", "codemix"),
            # bulbul:v4-flash speakers are voice_language_style ids — the v3 names (priya, shubh…)
            # 400 on v4. Defaults must stay v4-valid even though properties normally override them.
            voice_tts_model=cfg.get("voice.tts-model", "bulbul:v4-flash"),
            voice_tts_speaker=cfg.get("voice.tts-speaker", "sunny_en_social"),
            voice_tts_pace=cfg.get_float("voice.tts-pace", 0.9),
            voice_tts_codec=cfg.get("voice.tts-codec", "mp3"),
            voice_sample_rate=cfg.get_int("voice.sample-rate", 16000),
            voice_max_call_seconds=cfg.get_int("voice.max-call-seconds", 300),
            voice_auth_wait_seconds=cfg.get_float("voice.auth-wait-seconds", 3.0),
            voice_vad_high_sensitivity=cfg.get_bool("voice.vad-high-sensitivity", True),
            voice_interrupt_min_speech_frames=cfg.get_int("voice.interrupt-min-speech-frames", 4),
        )


# Loaded once at import; fail-fast at process start.
settings = Settings.load()
