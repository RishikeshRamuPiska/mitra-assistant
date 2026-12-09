# /review

Review changed files in the current branch against the Communitie agent's architecture (CLAUDE.md).

**Usage:** `/review` — no arguments; diffs against `main`.

---

## Steps

### 1. Get changed files
```bash
git diff --name-only main...HEAD
git status --short   # also catch unstaged/staged
```
List every changed file at the top of the report.

### 2. Read each changed file (+ tightly-coupled ones)
If a role's `roles/<role>/tools/backend.py` changed, read that role's `tools/executor.py` and
`core/tools/registry.py`; if a router changed, read `agent.py`.

### 3. Check against the checklist. Report every violation; skip satisfied items.

---

## Checklist

### Architecture invariants (never break)
- [ ] **No direct DB access** — data only via the backend HTTP API (`_call` / `/customers/**`).
- [ ] Tools run **in-process**; the schema **omits** injected fields (`guest_id`, `name`, `email`, `phone`, `cartId`).
- [ ] Injected values come from session/headers in `executor.py` — never from the model.
- [ ] `create_payment_order` (and any `requires_confirmation` tool) is gated on `user_confirmed` + name/email/phone + a session `cart_id`, with values injected by the executor.
- [ ] Payment verification + notifications are NOT done by the bot.
- [ ] The bot never invents amounts — echoes backend values verbatim.
- [ ] Safety logic lives in `executor.py`, not the prompt.

### Tools (`roles/<role>/tools/backend.py`, `core/tools/registry.py`)
- [ ] Schema + handler co-located via `@tool(...)` / `register_special(...)`; no duplicate registration.
- [ ] First handler param is `guest_id` and is not in the schema.
- [ ] Reads + idempotent PUTs `retry=True`; non-idempotent writes `retry=False`.
- [ ] Returns a JSON string; backend errors normalized via `_err`/`_call`, never raised.
- [ ] Large payloads projected to LLM-relevant fields (token discipline).
- [ ] New `requires_confirmation`/special tools have a matching branch/gate in `executor.py`.
- [ ] New tool has `status=` on its `@tool`, is appended at the END of its `backend.py` (cache prefix),
      and is appended to `EXPECTED_ORDER` in `tests/test_tool_registry.py`.
- [ ] Prompt edits are in `prompts/identity.md` or `prompts/roles/<role>.md`, byte-stable, and use
      `{{persona_name}}` instead of a literal persona name.

### API layer (`api/*.py`, `main.py`)
- [ ] Routers are I/O shells — no logic that belongs in `agent`/`tools`/`executor`.
- [ ] `X-Guest-Id` validated with `is_valid_uuid`; rate-limited where it hits model/backend.
- [ ] Session load/save wrapped → `503 service_unavailable` on Redis failure.
- [ ] Errors return the `{error_code, message}` envelope; internals never leaked to the client.
- [ ] New router is `include_router`-ed in `create_app`; SSE uses `sse(...)` + `text/event-stream`.
- [ ] Reuses `agent.run_turn` for the agent loop (not re-implemented).

### Logging / config / security
- [ ] First line of each handler/method: `safe_info(logger, "--Inside <name> method--")`.
- [ ] No PII/secrets logged in the clear — `safe_*` + `mask_email`/`mask_phone`/`redact`; tool I/O via `audit.redact*`.
- [ ] `logger = logging.getLogger(__name__)` per module.
- [ ] No hardcoded secrets — config via `core.config` / environment variables.

### General
- [ ] Absolute, package-qualified imports (`from agentic.… import …`) — no leftover flat imports.
- [ ] Runtime assets resolved via `core.PROJECT_ROOT` (not `Path(__file__)` guessing).
- [ ] New deps added to `pyproject.toml` (and `requirements.txt` for the Docker cache layer).
- [ ] Tests added/updated for changed behavior.

---

## Output
```
## Changed Files
- ...

## Violations
### path/to/file.py
- [TOOLS] get_x schema exposes guest_id — must be injected
- [API] /foo does not validate X-Guest-Id

## Summary
N violation(s) across M file(s).
```
Report only — do not auto-fix. End with the summary line even at zero: `No violations found.`
