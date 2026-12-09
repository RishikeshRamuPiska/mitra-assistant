# /add-tool

Add a new tool to the Communitie in-app assistant (`agentic.agents.assistant`), for a role (`customer`
today). Tools are how the model acts on the backend.

**Usage:** `/add-tool <tool_name> <what it does>`
**Examples:**
- `/add-tool get_event_reviews Fetch reviews for an event by eventId`
- `/add-tool apply_coupon Validate and apply a coupon to the current cart`

---

## Architecture rules (never break — see CLAUDE.md)
- **No direct DB access.** Tools call the backend HTTP API only (`/customers/**`) via `_call`.
- Schemas **omit** any injected field — `guest_id`, `name`, `email`, `phone`, `cartId` are injected by `roles/customer/tools/executor.py` from session/headers. The model never supplies them.
- The **executor is the real guard**, not the prompt. Put gates in `roles/customer/tools/executor.py`.

## Steps to perform

Given `$ARGUMENTS` (tool name + description):

### 1. Decide the tool type
- **Read or idempotent write** → a normal backend tool (`@tool`), pass `retry=True`.
- **Non-idempotent write** (creates/charges) → `@tool` with `retry=False`; if it needs user confirmation + contact, set `requires_confirmation=True`.
- **No backend call** (session-only, e.g. contact capture, UI signal) → `register_special(...)` and handle it in `executor.execute_tool`.

### 2. Add the handler at the END of `src/agentic/agents/assistant/roles/customer/tools/backend.py`
Append it after the last tool — tool order is the prompt-cache prefix (see CLAUDE.md). Decorate an
async handler. Schema, implementation and status are co-located (no drift):
```python
@tool("get_event_reviews", "Fetch reviews for a LIVE event by id.",
      {"type": "object", "properties": {"eventId": {"type": "string"}}, "required": ["eventId"]},
      status="Loading reviews…")
async def get_event_reviews(guest_id: str, eventId: str) -> str:
    return await _call("GET", "/customers/events/reviews", guest_id,
                       params={"eventId": eventId}, retry=True)
```
- First positional param is always `guest_id` (injected) — keep it OUT of the schema.
- Return a JSON string. Do NOT raise — `_call` normalizes backend errors to a `{error_code, message}` envelope.
- Project large payloads to LLM-relevant fields (see `_slim_search` / `_slim_event`) to save tokens.

### 3. Wire gates / injection in `src/agentic/agents/assistant/roles/customer/tools/executor.py` (only if needed)
- `requires_confirmation=True` → the executor already enforces `user_confirmed` + name/email/phone + `cart_id` and injects them. Mirror the `create_payment_order` block if this tool needs server-derived values.
- A `register_special` tool → add an `if name == "<tool>":` branch in `execute_tool` (validate, write session, audit, return JSON).
- Every tool call is already audit-logged with PII redacted — no extra work.

### 4. Friendly status + registry order
`status=` on `@tool` is required (it is streamed to the chat UI and to TTS while the tool runs), e.g.
`status="Loading reviews…"`. Then append the name to `EXPECTED_ORDER` in `tests/test_tool_registry.py`.

### 5. Mention it in the soul prompt if the model needs guidance
Only if the tool needs usage rules — edit `prompts/roles/<role>.md` (that role's tasks, e.g. `prompts/roles/customer.md`), or `prompts/identity.md` only for a shared persona/display/voice/hard rule. Keep it byte-stable (it's prompt-cached), and write the persona name as `{{persona_name}}`, never literally.

### 6. Write a test (`tests/`)
Mock `backend._call` (or the httpx client) and assert the handler shapes the result correctly; if it has a gate, test the executor blocks/injects as expected.

## Rules
- Never put a secret, guest id, or PII in a tool schema.
- Reads + idempotent PUTs: `retry=True`. Non-idempotent writes: `retry=False`.
- The bot never invents amounts — echo backend values verbatim.
- Payment verification + notifications are the backend's job; the bot never does them.
