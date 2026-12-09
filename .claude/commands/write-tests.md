# /write-tests

Write pytest coverage for a module/function in the Communitie agent.

**Usage:** `/write-tests <module or symbol>`
**Examples:**
- `/write-tests roles/customer/tools/executor.py`
- `/write-tests api/chat.py`
- `/write-tests agentic.core.voice.chunker`

---

## Stack
- `pytest` + `pytest-asyncio` (`asyncio_mode = "auto"`, `pythonpath = ["src"]` are set in `pyproject.toml`).
- HTTP tests: `httpx.AsyncClient(transport=ASGITransport(app=app))`.
- No live Redis / Anthropic / backend / Sarvam — monkeypatch them.

## Steps to perform

### 1. Read the target
List every function/branch (success, validation failure, gate blocked, backend error envelope, Redis-down).

### 2. Check existing tests
If a test file exists, only add missing cases — don't duplicate.

### 3. Write `tests/test_<name>.py`

**Pure logic** (`core/utils`, `voice/chunker`, `tools/registry`, `agent` helpers like `is_confirmation`/`checkout_payload`) — import and assert directly; these need no env. See `tests/test_utils.py`, `tests/test_chunker.py`.

**Executor gates** (`roles/customer/tools/executor.py`) — the safety boundary, test it hard:
```python
import pytest
from agentic.agents.assistant.roles.customer.tools.executor import execute_tool

@pytest.mark.asyncio
async def test_create_order_blocked_without_confirmation():
    session = {"user_confirmed": False, "messages": []}
    out = await execute_tool("create_payment_order", {}, session, "guest-1")
    assert '"error_code": "need_confirmation"' in out
```
Cover: not-confirmed, missing name/email, missing phone, missing cart_id, and the happy path where session values are injected (monkeypatch `backend.create_payment_order`). Assert the model can never supply `cartId`.

**Tool handlers** (`roles/customer/tools/backend.py`) — monkeypatch `backend._call` to return canned JSON; assert projection/shaping (e.g. `_slim_event` drops images/tiers).

**Endpoints** (`api/*.py`) — `ASGITransport`; monkeypatch `session_store`, `ratelimit.check`, and the Anthropic client. Cover: happy path, bad/missing `X-Guest-Id` → 400, rate-limited → 429, Redis-down → 503. For SSE, read the streamed body and assert the `data:` frames.

### 4. Run
```bash
pytest -q tests/test_<name>.py
```
Report pass/fail with the relevant output.

## Rules
- Async tests need `@pytest.mark.asyncio` (or rely on auto mode).
- Never hit a real network/Redis/model — monkeypatch at the module boundary.
- Assert on the `{error_code, message}` envelope for failure paths.
- Use real UUIDs (`uuid.uuid4()`) for guest/session ids.
- No `time.sleep`.
