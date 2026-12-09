# Communitie Agentic Service — Claude Code Instructions

## Project Overview
The Communitie in-app assistant: an agentic conversational booking assistant — text chat over SSE **and** a
real-time voice call over WebRTC. It orchestrates the existing Communitie backend
(`/api/v1/customers/**`) — it does **not** own data, money, or notifications. **Mobile-app only,
signed-in only** (`auth.mode=supabase`) — design + wire contract: [docs/MOBILE_AGENT_DESIGN.md](docs/MOBILE_AGENT_DESIGN.md).
**Demo mode** (the default: `auth.mode=demo`, `backend.api-url=demo`) serves the backend in-process from the evals'
made-up catalogue and a chat page at `/` (`src/agentic/demo/`), so the service runs with only a Sarvam key.

**Python:** 3.12 | **LLM:** via Sarvam: `deepseekv4.1-flash-1017` (chat, `/v2`) / `sarvam-105b-conversations` (voice, `/v1`) via the
OpenAI-compatible chat completions API | **Voice:** Pipecat 1.14 + Sarvam `saaras:v4` / `bulbul:v4-flash`
| **Store:** Redis (or in-process) | **Deploy:** Docker → GHCR → Render (GitHub Actions)
Layout + run: [README.md](README.md). Design docs: [docs/](docs/).

> **One model provider.** Every model call goes through `core/llm.py` (`AsyncOpenAI` pointed at
> `https://api.sarvam.ai/v1`). Nothing in this repo calls Anthropic, OpenAI, or any other provider.

**Structure:** src-layout package `agentic` (under `src/`), split into a reusable engine
(`agentic.core`) and per-agent code (`agentic.agents.<name>`) — the in-app assistant is
`agentic.agents.assistant`. Role-specific code (tools, executor, presenters) lives under
`agentic.agents.assistant.roles.<role>` — `customer` today; `host` (hosts use the same assistant) later.
New agents drop in as `agentic/agents/<name>/` reusing `agentic.core`. All imports are absolute and
package-qualified (`from agentic.core.config import settings`). Runtime config (`config/*.properties`)
and the prompts (`prompts/identity.md` + `prompts/roles/<role>.md`) live at the repo root, OUTSIDE the
import path, resolved via `agentic.core.PROJECT_ROOT`.

**Naming: product and role, never persona.** The persona name (currently "Mitra") may change, so it
lives only in the `persona.name` setting (filled into the prompt's `{{persona_name}}` token), the TTS
speaker choice and app copy — never in code, paths or infra. Infra is named for the service, which
hosts every agent and role (`agentic-service`, the OTel service name). Redis keys stay `chat:session:*` /
`chat:ratelimit:*` / `chat:flags:*` until the host role lands (then role-scoped: `chat:session:{role}:*`).

---

## Architecture Rules (never break)
Short form here; full text and the reasoning behind each rule: [docs/ARCHITECTURE_RULES.md](docs/ARCHITECTURE_RULES.md).
Read the matching section there before changing what a rule governs. Add a rule here only if it applies to
code not yet written, in one or two sentences.

1. **No direct DB access.** All data via the backend HTTP API (`roles/<role>/tools/backend.py`). The backend is the single source of truth.
2. **Tools run in-process**, not as MCP stdio subprocesses — so the executor injects the caller per call and it never appears in a tool schema.
3. **Auth = the app's Supabase token.** `core/auth.py` verifies it (JWKS/ES256/issuer, like the backend) and every backend call forwards it (`Caller.backend_headers()`: Bearer + `X-Active-Persona: CUSTOMER` + `X-App-*`). The token is request-scoped — never in Redis, a tool schema, or a log. `cartId`, caller and location are injected by the executor — **the model never supplies them**.
4. **The assistant never takes payment.** `start_checkout` (gated: confirmation *this turn* + a session cart for the selected event, built before this turn) emits a `ui` `action` that opens the app's own checkout screen; the app does free-checkout / Razorpay / verify / receipt.
5. **Payment verification and notifications are the backend's job.** The bot never verifies a Razorpay signature and never sends SMS/email/WhatsApp.
6. **The model never sees raw amounts it could misquote** — the UI gets backend DTOs (cards show money); the model's cart view is pre-formatted `grandTotal` only (`ui.present_cart`). Chat text states no amounts at all.
7. The **executor is the real guard**, not the system prompt. Add safety logic in the role's executor (`roles/customer/tools/executor.py`).
8. **One agent loop.** `agent.run_turn()` is shared by SSE `/chat` and the voice pipeline — voice is an I/O shell around it. Never fork a second loop for voice.
9. **UI comes from tool results, never model text.** Every tool returns `ToolResult(text_for_model, ui_events)` built from the same rows (`roles/customer/ui.py`); `ui` payloads keep backend field names so the app reuses its parsers. The model sees exactly the rows the user sees.
10. **The card contract is Pydantic DTOs in `contracts.py` and only grows** — add a card or field, never rename, remove or re-mean one (old app builds). `model_views.py` changes freely.
11. **Backend data is tolerated, our output is exact.** `Projection` (backend rows): strict types, a bad field dropped + its NAME logged, unknown enum values pass. `AgentPayload` (action, highlight): closed, raises.
12. **Every `error_code` comes from `core/error_codes.py`, never a raw string.** `ApiErrorCode` is app-facing (add only); `ToolErrorCode` is model-facing and named in `prompts/roles/customer.md` (pinned by `tests/test_error_codes.py`).
13. **Backend calls retry once, only when safe and transient** — `retry=True` on idempotent calls only; 502/503/504 or a connection that never reached the backend, after a jittered pause. Never a 4xx, a 500, or a read/write timeout.
14. **A client-supplied id is kept only in a format that can carry nothing else** — `correlation_id` must parse as a UUID, else a fresh one (same as the backend).
15. **Who may use the assistant is the backend's call.** Any route that runs the agent returns `access.refusal(caller)` when it isn't None (the backend's `assistant_chat` flag via `core/features.py`), after auth and the rate limit and before the session loads: off → 403 `assistant_disabled`, unknown → 503. Never decide access in the agent.

---

## File Map
```
src/agentic/
  core/                  # REUSABLE ENGINE — every agent imports this
    __init__.py          # PROJECT_ROOT (repo root, for config/ + prompts/ resolution)
    config.py            # Settings: layered properties -> env, fail-fast; auth.mode / demo.* / optional redis.url
    logging.py           # setup_logging() + SafeLog-style safe_info/warn/error + PII redact/mask (mirrors backend utils/SafeLog)
    llm.py               # shared AsyncOpenAI client pointed at Sarvam (module singleton)
    auth.py              # Supabase JWT verification -> Caller (user_id, token, app headers); mobile-only gate
    features.py          # the backend's per-customer flags (GET /users/me `features`), cached per user in Redis
                         #   (chat:flags:*, 60 s; last answer serves 10 min while the backend can't answer)
    telemetry.py         # OpenTelemetry GenAI traces (turn/model/tool spans; voice adds pipecat call/turn/stt/tts) + masking; to Langfuse once langfuse.* keys are set (or otel.exporter.endpoint), else off
    analytics.py         # PostHog server events, personless, keyed by installation id; off until posthog.api-key
    utils.py             # shared by every agent and role: phone/uuid/SLUG_RE; untrusted values (is_number,
                         #   is_int, clean_text, clip, json_object); backend JSON (dicts, pick, unwrap);
                         #   results (compact_json, error_body, tool_error)
    error_codes.py       # every error_code sent (backend ErrorCodeMapping, the Python way): ApiErrorCode
                         #   (app-facing, ADD ONLY) + ToolErrorCode (model-facing; prompt names them). Never a raw string
    session/
      store.py           # Redis session load/save (TTL 1800s), owner-checked by user_id
      ratelimit.py       # per-user fixed-window limiter (Redis)
      audit.py           # one PII-redacted record per tool call
    tools/
      registry.py        # @tool decorator + registry (schema + handler + status co-located, no drift)
    api/
      auth.py            # CurrentCaller Depends (verified Caller) + AuthError -> 401/403 handler
      errors.py          # error_response(): the {error_code, message} HTTP envelope (same as tool errors)
      health.py          # /healthz, /readyz
      middleware.py      # CorrelationIdMiddleware (pure-ASGI MDC binder)
    voice/               # placeholder package — STT/TTS/VAD come from pipecat.services.sarvam
  agents/assistant/      # THE IN-APP ASSISTANT (chat + voice) — uvicorn agentic.agents.assistant.main:app
    main.py              # composition root — create_app(), lifespan, CORS, routers
    agent.py             # system prompt assembly (identity + role, persona filled once), SYSTEM_MESSAGE (soul),
                         #   context_message (+ reply rules), BOOKING_TOOLS, pruning, run_turn
    roles/
      customer/          # the customer role (the only one today; roles/host/ comes later)
        contracts.py     # the app card contract: a pydantic DTO per card (backend DTO projection;
                         #   declared fields = the allowlist), Projection/AgentPayload bases, project(),
                         #   json_schema(). Add a card field HERE. ADD ONLY: never rename/remove (old builds)
        model_views.py   # what the MODEL reads per tool: a pydantic view per tool result (same base).
                         #   Prompt tuning, not a contract: add or change a model-visible field HERE
        enums.py         # CardComponent, ActionScreen (ours, strict) + copies of backend Java enums: read
                         #   from responses (tolerant) or sent in requests (strict: tool schema enums)
        ui.py            # builds both: backend row -> app `ui` card (contracts) + model view
                         #   (model_views); slot caps, format_inr, highlight_event (the reply's pick)
        tools/
          backend.py     # the customer tools: async httpx wrappers over /customers/** returning ToolResult
          executor.py    # gates (start_checkout), open_in_app, injection, dispatch, session facts
    api/
      access.py          # the `assistant_chat` gate (rule 15): 403 assistant_disabled when off, 503 when unknown
      chat.py            # POST /chat (SSE)
      voice.py           # POST/PATCH /voice/offer — WebRTC signaling (auth in requestData); per-call pipeline
      schemas.py         # ChatRequest (+ client_context) + sse() wire helper
    voice/
      agent_processor.py # AgentProcessor: a pipecat FrameProcessor wrapping run_turn
config/                # application*.properties (non-secret runtime config, incl. persona.name)
prompts/               # the frozen "soul": identity + role joined, {{persona_name}} filled, loaded once,
                       #   cached prefix head
  identity.md          # shared persona, tone, display + voice rules, generic hard rules
  roles/customer.md    # customer tasks, booking, tickets, error handling
docs/                  # ARCHITECTURE_RULES (rules in full + why) + design docs (MOBILE_AGENT_DESIGN,
                       #   AGENT_ACTIONS_DESIGN, VOICE_BOT_DESIGN, ANALYTICS_DESIGN, DEPLOY)
tests/                 # pytest suite (tests/evals/ = the eval graders' unit tests)
evals/                 # conversation evals through the real agent + model (python -m evals run);
                       #   datasets/, environment/, graders/, runner.py. Not shipped, not pytest.
pyproject.toml         # package metadata, deps, ruff/mypy/pytest config
```

### Routes
| Route | What |
|---|---|
| `POST /chat` | SSE; every frame has `type`: `session`, `text_delta`, `status`, `ui`, `done`, `error` (contract: design doc §4) |
| `POST /voice/offer` | WebRTC SDP offer to answer |
| `PATCH /voice/offer` | ICE candidate trickling |
| `GET /healthz`, `GET /readyz` | liveness / readiness |

---

## Conventions (follow these)

### Prompt-cache prefix contract (read before touching `agent.py` or tool order)
The request is `[tools] + [SYSTEM_MESSAGE] + [transcript] + [context_message]`. Caching is a
**prefix** match, so everything before the last element must be byte-stable across turns:
- `SYSTEM_MESSAGE` is a module constant. **Never** concatenate anything volatile onto the soul —
  per-turn state goes in `context_message()`, which sits LAST and is deliberately not stored in
  `session["messages"]`.
- Prompt edits go in `prompts/identity.md` (persona, tone, display + voice rules, generic hard rules)
  or `prompts/roles/<role>.md` (that role's tasks). Keep them byte-stable — they're prompt-cached.
  Write the persona name as `{{persona_name}}`, never literally; an unfilled `{{...}}` fails at startup.
- `BOOKING_TOOLS` is built once at import from `tool_schemas()`, in registry-insertion order.
  **Append new tools at the END of `roles/customer/tools/backend.py`** — inserting one mid-file shifts every later
  tool, breaks the prefix, and silently costs money on every turn of every live session.
  `tests/test_tool_registry.py` pins the expected sequence; update `EXPECTED_ORDER` by appending.
- `session["messages"]` is append-only. The one accepted exception is `trim_old_tool_results()`,
  which stubs an aged tool result mid-history (see its docstring).

### Adding a tool — one place, no drift
Decorate an async handler at the END of `roles/customer/tools/backend.py`. The decorator registers schema,
implementation **and** the user-facing running status together:
```python
@tool("get_widget", "Fetch a widget by id.",
      {"type": "object", "properties": {"widgetId": {"type": "string"}}, "required": ["widgetId"]},
      status="Loading widget…")
async def get_widget(caller: Caller, widgetId: str) -> ToolResult:
    body, err = await _call("GET", f"/customers/widgets/{widgetId}", caller, retry=True)
    return ToolResult(err) if err else ui.present_widget(body)
```
- `status` is a **required** keyword (on `@tool` and `register_special`) — it is streamed to the chat
  UI and to TTS while the tool runs. It used to live in a parallel `TOOL_STATUS` dict in `agent.py`
  and had drifted; omitting it now fails at import instead of silently showing "Working…".
- Schema must **omit** any injected field (caller / token / cart id / lat-lng) — enforced by a test.
- Return a `ToolResult` via a presenter in `roles/customer/ui.py`: model view (no images/long text/raw money) + `ui` events (backend field names). A new card or card field is declared in `roles/customer/contracts.py` first (add only — never rename or remove a card field; installed app builds read it). A field the model should see goes in `roles/customer/model_views.py`. Errors use `core.utils.tool_error`; backend lists go through `core.utils.dicts`.
- Reads (and idempotent PUTs) pass `retry=True`; non-idempotent writes never retry.
- Backend errors are normalized by `_call` into `{error_code, message, backend_code?}` — don't raise.
- Need a gate or session write? Mark `requires_confirmation=True`, or use `register_special` +
  handle it in `executor.execute_tool`.
- Then: append the name to `EXPECTED_ORDER` in `tests/test_tool_registry.py`.

### Logging — use `core.logging`, mirror the backend
- Method entry: `safe_info(logger, "--Inside <method> method--")`.
- **Never log PII or secrets in the clear.** Use `safe_*` (strips CR/LF — log-injection safe) and `redact()` / `mask_email` / `mask_phone` for any user value. Tool inputs/results go through `audit.redact*` before logging.
- Get a logger per module: `logger = logging.getLogger(__name__)`.

### Secrets + config — environment only
- Secrets come only from the environment (`.env` locally, the host's secret store when deployed; `.env.example` lists them). Never hardcode secrets, never put one in `config/`.
- Required: `SARVAM_API_KEY`. With `auth.mode=supabase` also `SUPABASE_JWKS_URI` + `SUPABASE_ISSUER_URI` (same Supabase project as the app). `redis.url` blank = the in-process store (`core/session/kv.py`, one instance only).
- Config is `config/application*.properties` + relaxed binding (`chat.model` maps to `CHAT_MODEL`).
  Notable keys: `chat.model`, `chat.max-tokens`, `chat.reasoning-effort`, `keep.tool-results`,
  `session.ttl-seconds`, `rate-limit.per-minute`, `search.max-size` (= cards shown = rows the model
  sees), `app.allowed-platforms`, `cors.allow-origins` (empty in dev/prod), `voice.enabled`,
  `voice.llm-model` and the other `voice.*` keys, `persona.name`, `features.cache-seconds` /
  `features.stale-seconds` / `features.timeout-seconds`.
- `chat.reasoning-effort` is **unset on purpose**. Sarvam defaults thinking to "low" and bills
  reasoning as completion tokens — pure latency + cost on a voice turn. An explicit `None` (the
  OpenAI client serializes it as JSON `null`) disables it. Set `low|medium|high` only if
  tool-selection quality regresses.

### Errors
- Tools return an `{"error_code", "message"}` envelope (`core.utils.tool_error` with a `ToolErrorCode`); the model relays it. The `/chat` handler never leaks internals — generic message to the user, full detail to logs.

### Python style (detail + rationale: [docs/ARCHITECTURE_RULES.md](docs/ARCHITECTURE_RULES.md) Part 2)
- PEP 8 names: `UPPER_SNAKE` constants, leading `_` for module-private (`_PERSONA_TOKEN`, `_call`). Public only when another module imports it.
- A constant lives next to its use; if shared, in the module that owns the concept; a closed set → an enum; tuned per env → config. **No `constants.py`.** Mutable module state is lower-case.
- Functions in modules first; `@dataclass`/Pydantic for data; a class only for state or a resource. No `Manager`/`Helper` classes. Split a long function into named helpers.
- Enum values are `StrEnum` members (`roles/customer/enums.py`), never string literals: ours strict, backend-response copies tolerant, request values strict (they are the tool schema `enum`).
- Log a bad value's NAME, never the value.

---

## Run
```bash
pip install -e ".[dev]"
cp .env.example .env            # fill SARVAM_API_KEY (demo mode needs nothing else)
uvicorn agentic.agents.assistant.main:app --reload --port 8000   # demo page: http://localhost:8000
SARVAM_API_KEY=x pytest         # pyproject sets pythonpath=src
```

## Deploy
`.github/workflows/ci-cd.yml`: ruff + pytest on every push/PR; on main, the image goes to GHCR and Render deploys it
(render.yaml, deploy hook). Any proxy in front must allow long-lived SSE responses. See [docs/DEPLOY.md](docs/DEPLOY.md).

**Voice is not deployable on the hosted demo.** WebRTC media needs a UDP path (a TURN server); a plain HTTP host has
none, so the prod profile sets `voice.enabled=false`. Verify voice locally. See
[docs/VOICE_BOT_DESIGN.md](docs/VOICE_BOT_DESIGN.md) and the module docstring in `api/voice.py`.
