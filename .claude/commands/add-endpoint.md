# /add-endpoint

Add a new FastAPI endpoint (HTTP or WebSocket) to the Communitie agent service.

**Usage:** `/add-endpoint <METHOD> <path> <description>`
**Examples:**
- `/add-endpoint POST /feedback Capture post-chat feedback`
- `/add-endpoint GET /session/{id} Return session summary`

---

## Steps to perform

Given `$ARGUMENTS` (method, path, description):

### 1. Pick the router
Endpoints live in `src/agentic/agents/assistant/api/`. Add to the closest existing router
(`chat.py`, `voice.py`, `health.py`) or create a new `api/<name>.py` with `router = APIRouter(tags=["<name>"])`.
If new, register it in `main.py::create_app` with `app.include_router(<name>.router)`.

### 2. Define request/response models
Add Pydantic models to `api/schemas.py` (mirror `ChatRequest`/`ContactRequest`): field constraints via
`Field(min_length=..., max_length=...)`. Reuse `sse(obj)` for any Server-Sent Events frame.

### 3. Write the handler
```python
@router.post("/feedback")
async def feedback(req: FeedbackRequest, x_guest_id: str = Header(default="")):
    safe_info(logger, "--Inside feedback method--")
    if not is_valid_uuid(x_guest_id):
        return JSONResponse({"error_code": "guest_id_required", "message": "X-Guest-Id must be a UUID."}, status_code=400)
    guest_id = x_guest_id.strip()
    ...
```
- First line logs entry: `safe_info(logger, "--Inside <name> method--")`.
- Validate `X-Guest-Id` with `is_valid_uuid` (it's a UUID; not a cookie). Rate-limit with `ratelimit.check(guest_id)` if the endpoint hits the model/backend.
- Wrap session load/save in try/except → on Redis failure return `503 {"error_code": "service_unavailable", ...}`.
- Errors return the `{error_code, message}` envelope. Never leak internals — generic message to the user, full detail to logs via `safe_error`.

### 4. Streaming (SSE) endpoints
Return `StreamingResponse(gen(), media_type="text/event-stream")`; emit frames with `sse({...})`.
Reuse `agent.run_turn` for any agent loop — do not re-implement it.

### 5. WebSocket endpoints
Mirror `api/voice.py`: identity via query params (browsers can't set WS headers), validate + rate-limit
before `ws.accept()`, bind the correlation id with `bind_request_context(str(uuid.uuid4()), guest_id)`.

### 6. CORS / load balancer
If the browser calls it cross-origin, confirm method + headers are covered by the `CORSMiddleware` config
in `main.py`. If a proxy or load balancer sits in front (see `docs/DEPLOY.md`), SSE needs its idle timeout ≥ 120s.

### 7. Write a test (`tests/`)
Use `httpx.AsyncClient` with `ASGITransport(app=app)`; monkeypatch `session_store`/`ratelimit`/the Anthropic
client. Cover: happy path, bad/missing `X-Guest-Id` (400), rate-limited (429), Redis-down (503).

## Rules
- No business logic that belongs in `agent`/`tools`/`executor` — routers are I/O shells.
- Never log PII/secrets in the clear; use `safe_*` and the maskers.
- Always validate `X-Guest-Id`; never trust model- or client-supplied identity.
