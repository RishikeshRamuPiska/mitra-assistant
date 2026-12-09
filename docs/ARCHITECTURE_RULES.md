# Architecture Rules & Convention Rationale

`CLAUDE.md` carries each rule in short form: the statement and the names it depends on. This file
carries the full statement **and the reasoning behind it**: what breaks when the rule is ignored, which
incident produced it, and what a sanctioned exception looks like. Same split as the backend's architecture rules.

**Read the matching section before changing anything a rule governs.** A rule's full text and
amendments are updated here; `CLAUDE.md` changes only when the short form itself changes. A rule whose
reasoning is gone gets reverted by the next person who finds it inconvenient.

| Part | Covers |
|---|---|
| Part 1 | The numbered architecture rules, in full |
| Part 2 | Python conventions: naming, where a constant lives, functions vs classes, enums, error handling, logging, testing |

---

# Part 1 — Architecture Rules (full text)

1. **No direct DB access.** All data comes through the backend HTTP API
   (`roles/<role>/tools/backend.py`). The backend owns validation, money, owner-gating and
   notifications; a second writer would bypass all of it.

2. **Tools run in-process, not as MCP stdio subprocesses.** The executor injects the request's
   `Caller` (and the app's client context) into each call, so neither ever appears in a tool schema
   the model could fill in.

3. **Auth is the app's own Supabase token.** `core/auth.py` verifies it the way the backend does
   (JWKS, ES256, issuer), and every backend call forwards it (`Caller.backend_headers()`: Bearer +
   `X-Active-Persona: CUSTOMER` + `X-App-*`). The backend therefore owner-gates carts and bookings
   itself; the assistant has no service account and cannot see anyone else's data. The token is
   request-scoped: never in Redis, a tool schema or a log. `cartId`, caller and location are injected
   by the executor; **the model never supplies them**.

4. **The assistant never takes payment.** `start_checkout` is gated (confirmation this turn + a session
   cart for the selected event) and only emits an `action` card that opens the app's own checkout
   screen. Free checkout, Razorpay, verification and the receipt stay in the app and backend.

5. **Payment verification and notifications are the backend's job.** The assistant never verifies a
   Razorpay signature and never sends SMS, email or WhatsApp.

6. **The model never sees raw amounts it could misquote.** Cards carry the backend's money fields; the
   model's cart view is the pre-formatted `grandTotal` only. In a 2026-10-28 live eval, given
   `unitPrice x quantity`, the model quoted the pre-GST base (Rs 900) as "the total" instead of
   Rs 1,109.20. Chat text states no amounts at all.

7. **The executor is the real guard, not the system prompt.** A prompt rule is a request; the model can
   be talked out of it. Safety logic (confirmation gates, invite-only and contest-only refusals, id
   checks) lives in `roles/customer/tools/executor.py`, where it cannot be argued with.

8. **One agent loop.** `agent.run_turn()` serves SSE `/chat` and the voice pipeline; voice is an I/O
   shell around it. A second loop drifts: gates, telemetry and pruning would have to be fixed twice.

9. **UI comes from tool results, never model text.** Every tool returns `ToolResult(text, ui)` built
   from the same backend rows (`roles/customer/ui.py`), so the model sees exactly the rows the user
   sees. Card payloads keep backend field names so the app reuses its own parsers.

10. **The card contract is Pydantic DTOs in `contracts.py`, and it only grows.** Each card is a model;
    its declared fields are the allowlist (nothing else reaches the app: no audit fields, no customer
    PII). App builds months old are still installed, so a card or field is **added, never renamed,
    removed or given a new meaning** (a new meaning gets a new name). `model_views.py` (what the model
    reads) has no such rule: only this deploy reads it, so it changes freely.

11. **Backend data is tolerated; our own output is exact.** Two bases in `contracts.py`:
    - `Projection` (everything copied from a backend row): strict types, no coercion (`True` is not
      `1`, `"9"` is not `9`), but a field with an unexpected type is **dropped and its name logged**,
      a bad list item is omitted, empty values are dropped, and backend enum fields accept values we
      don't list yet. The backend changes independently; one odd field must not hide the whole card.
    - `AgentPayload` (cards we author: `action`, `highlight`): `extra="forbid"`, enum values must be
      listed. A wrong value here is our bug and must fail loudly (in tests).

12. **Every `error_code` comes from `core/error_codes.py`; never a raw string.** `ApiErrorCode` is what
    the app receives (HTTP envelope, stream `error` frame): add only. `ToolErrorCode` is what the model
    reads: `prompts/roles/customer.md` tells it what to do per code, and
    `tests/test_error_codes.py` fails if the prompt names a code that doesn't exist or a call site
    passes a string.

13. **Backend calls retry once, and only what is safe and transient** (`tools/backend._call`). Only
    idempotent calls opt in (`retry=True`: reads, search, the full-replace cart `PUT`). One retry, after
    a jittered 100–300 ms pause, and only for 502/503/504 or a connection that never reached a healthy
    backend (refused, dropped keep-alive). **Never** a 4xx (it is the answer), a 500 (the backend's own
    failure repeats), or a read/write timeout (the backend is slow: a retry doubles an 8 s wait to
    16 s in a voice turn and adds load to a struggling backend).

14. **A client-supplied id is accepted only in a format that cannot carry anything else.** The
    `correlation_id` header is kept only when it parses as a UUID, else a fresh one is generated
    (`core/api/middleware.resolve_correlation_id`, same rule as the backend's
    `RequestHeaderInterceptor`). The value lands in every log line; a free string allows forged log
    lines, and a non-UUID would also be swapped by the backend, splitting one turn's logs across two
    ids.

15. **Who may use the assistant is the backend's call; the agent only enforces it.** The backend's
    `assistant_chat` flag (see the backend's feature-flag design) decides: the closed beta's
    testers, the rollout percentage, the kill switch. `core/features.py` reads it from `GET /users/me`
    with the caller's own token and caches the answer per user (`chat:flags:<user_id>`, 60 s fresh;
    the last answer serves up to 10 min while the backend can't answer). Every route that runs the
    agent returns `access.refusal(caller)` when it isn't None, after auth and the rate limit and
    before the session loads, so a refused caller costs no model call and a flood can't become
    backend reads. Off → `403 assistant_disabled` (the app shows its notice and stops sending).
    Unknown → `503 service_unavailable`: it still fails closed, but an outage must not read as "you
    lost access", which would also make the app stop sending. A second copy of the rules in the agent
    would drift from the Dashboard; the backend is the single source, as for data (rule 1).

---

# Part 2 — Python conventions (and the industry practice behind them)

## Naming — PEP 8

| Kind | Form | Example |
|---|---|---|
| Module constant | `UPPER_SNAKE` | `SYSTEM_PROMPT`, `MODEL_TEXT_MAX` |
| Module-private name (not imported elsewhere) | leading `_` | `_PERSONA_TOKEN`, `_call`, `_Round` |
| Function, variable | `lower_snake` | `build_messages` |
| Class, enum | `PascalCase` | `ToolResult`, `ActionScreen` |
| Enum member | `UPPER_SNAKE` | `ActionScreen.CHECKOUT` |

A leading underscore says "internal to this module": not part of its API, not exported by
`from x import *`. Make a name public only when another module imports it. Backend DTO field names
stay camelCase in the Pydantic models (`minimumBasePrice`): they are the wire format, and matching it
avoids an alias layer.

## Where a constant lives — next to its use, never a `constants.py`

| Kind of value | Lives in | Example |
|---|---|---|
| Used by one module | that module, `_UPPER_SNAKE` | `_MAX_QUANTITY`, `_STUB`, `_RETRY_STATUSES` |
| Shared by several modules | the module that **owns the concept**; the others import it | `SLUG_RE` (`core/utils`), `CORRELATION_ID_HEADER` (`core/logging`), `Surface` (`agent`) |
| A closed set of values | an enum module | `enums.py`, `core/error_codes.py` |
| Tuned per environment | config: `config/application.properties` / environment variables → `settings` | `search.max-size`, `backend.read-timeout-seconds` |

No project-wide `constants.py`. It becomes a junk drawer every module imports: unrelated code gets
coupled, a constant loses the context that explains it (`_MAX_QUANTITY = 50` next to the cart code
explains itself), and every value becomes public API. A value repeated as a string literal in two
modules is the signal to give it an owner (an enum or an importable name), not to move it to a
shared file. Mutable module state is not a constant and is lower-case (`_client`, `_configured`).

## Functions first, classes for state

Modern Python (and the major agent libraries: OpenAI Agents SDK, pydantic-ai) is modules + functions,
with classes where they earn their place:

| Kind of code | Use |
|---|---|
| Data (DTOs, results, config) | `@dataclass` or Pydantic model |
| Behaviour without state | a function in a module (the module is the namespace) |
| Behaviour that owns state or a resource | a class (clients, a pipecat processor, a session) |
| Interchangeable implementations | `typing.Protocol` + classes |

Avoid a class whose methods never use `self`, `Manager`/`Helper`/`Service` classes wrapping pure
functions, and inheritance for behaviour. Long functions are split into named helpers
(`run_turn` → `_stream_round`, `_run_tools`, `_start_chat_span`; `_call` → `_is_transient`,
`_rejection`, `_describe`), each testable alone.

## Enums — three kinds (`roles/customer/enums.py`)

`StrEnum`, so a member equals its string, serialises as it, and `"X" in Enum` works on raw JSON.

| Kind | Example | Rule |
|---|---|---|
| Ours (the app switches on it) | `CardComponent`, `ActionScreen` | Strict: an unlisted value raises |
| The backend's, read from responses | `BookingStatus`, `HomeSection` | Tolerant: fields are `Enum \| str`, an unlisted value passes through |
| The backend's, sent in requests | `SearchSort`, `Vibe`, `BookingFilter` | Strict: they are the tool schema `enum`; a made-up value is dropped before the call |

Each backend copy names its Java enum in a comment. When the Java enum changes, update the copy;
nothing breaks in between. No raw string literal for an enum value in code: compare and build with
members.

## Error handling

- Tools never raise for an expected failure: they return the `{error_code, message, backend_code?}`
  envelope (`core.utils.tool_error`) and the model turns it into one friendly sentence. The backend's
  own code (`400.156`) passes through as `backend_code`; the agent does not branch on it.
- HTTP errors use the same envelope (`core.api.errors.error_response`).
- The user never sees internals: a failed turn is a generic message; detail goes to the logs.

## Logging untrusted values

- `safe_*` helpers (CR/LF stripped) and the `redact`/`mask_*` helpers for user values.
- When a backend or client value is wrong, log its **name**, never its value
  (`Projection` logs dropped field names; `_describe` logs a status or exception type, never the
  exception text, which can carry the URL).

## Testing

- A contract gets a test that pins it: tool order (`test_tool_registry.py`, prompt-cache prefix),
  card fields and PII (`test_contracts.py`), error codes vs the prompt (`test_error_codes.py`).
- Backend HTTP behaviour is tested through real httpx with `httpx.MockTransport`, not by mocking
  `_call`.
