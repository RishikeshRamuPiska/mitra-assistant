# /new-feature

Scaffold a complete new capability for the Communitie in-app assistant: the tool(s) the model calls,
any gates, the optional HTTP/WS surface, and tests.

**Usage:** `/new-feature <name> <what it should let the assistant do>`
**Example:** `/new-feature reviews Let the assistant fetch and summarize event reviews`

---

## What to create

Given `$ARGUMENTS`, infer the backend endpoints involved, then build:

### 1. Tools (`src/agentic/agents/assistant/roles/customer/tools/backend.py`)
One `@tool` per backend action the feature needs (read/write), appended at the END of the file
(tool order is the prompt-cache prefix). Follow `/add-tool`:
- schema omits injected fields (`guest_id`, contact, `cartId`)
- reads + idempotent PUTs `retry=True`; non-idempotent writes `retry=False`
- return a JSON string; project large payloads to LLM-relevant fields
- session-only / UI-signal actions → `register_special` + a branch in `executor.execute_tool`

### 2. Gates (`src/agentic/agents/assistant/roles/customer/tools/executor.py`)
If any tool mutates money/bookings or needs confirmation, enforce it here (mirror the
`create_payment_order` block): `requires_confirmation`, contact-on-file, server-derived ids. The
executor is the real guard — never rely on the prompt.

### 3. Status + prompt
- Give each `@tool` its `status=` (required) and append each name to `EXPECTED_ORDER` in
  `tests/test_tool_registry.py`.
- Only if the model needs usage rules, add concise guidance: edit `prompts/roles/<role>.md` (that role's tasks, e.g. `prompts/roles/customer.md`), or `prompts/identity.md` only for a shared persona/display/voice/hard rule. Keep it byte-stable (it's prompt-cached), and write the persona name as `{{persona_name}}`, never literally.

### 4. Optional HTTP/WS surface (`src/agentic/agents/assistant/api/`)
If the widget needs a direct endpoint (not via chat), add a router per `/add-endpoint` and
`include_router` it in `main.py::create_app`.

### 5. Tests (`tests/`)
- Tool handlers: mock `backend._call`, assert shaping.
- Executor: assert gates block/inject correctly.
- Any endpoint: `httpx.AsyncClient` + `ASGITransport`, monkeypatched deps.

### 6. Summary
Print a table: each file touched + what changed, and any follow-ups (backend endpoint missing? proxy rule? prompt edit?).

## Rules (from CLAUDE.md — never break)
- No direct DB access; backend HTTP API is the single source of truth.
- Tools run in-process; injected fields never appear in a schema.
- Bot never verifies payments, never sends notifications, never invents amounts.
- Absolute, package-qualified imports (`from agentic.… import …`).
- PII-safe logging only (`safe_*`, maskers); secrets via environment variables.
