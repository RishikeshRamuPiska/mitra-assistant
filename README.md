# Mitra: the Communitie booking assistant

Mitra is the AI assistant in the [Communitie](https://communitie.in) mobile app, where people in Indian cities find and
book experiences: workshops, treks, music nights, courses, club meetups. A customer types (or says) what they want,
and Mitra searches the catalogue, compares dates and tickets, builds the cart and hands off to the app's own
checkout. It replies in English, Hindi, Telugu, Hinglish and Tenglish.

**FastAPI + Sarvam AI** (OpenAI-compatible chat completions). Text chat streams over SSE; a real-time voice call runs
over WebRTC (Pipecat, Sarvam speech-to-text and text-to-speech). Mitra orchestrates the existing Communitie backend
API. It owns no data, money or notifications: the backend re-checks every request as the signed-in customer.

**Python** 3.12 · **Chat model** `deepseekv4.1-flash-1017` via Sarvam, picked by a 5-model benchmark · **Voice model**
`sarvam-105b-conversations` · **Store** Redis (or in-process) · **Tests** 460, plus a model-in-the-loop eval suite

## What's in here

- **A hand-rolled agent loop** ([agent.py](src/agentic/agents/assistant/agent.py)): streamed tool calling over 18 tools,
  message assembly that keeps the prompt-cache prefix stable, old tool results stubbed to bound the
  context, one shared `run_turn` for chat and voice.
- **The model can't put a wrong price on screen.** Tools return two views of every backend response
  ([ui.py](src/agentic/agents/assistant/roles/customer/ui.py)): a slim JSON view for the model, and the card data the
  app draws, copied from the backend unchanged. Prices, dates and availability on screen never pass through the model.
- **Gates in code, not just in the prompt** ([executor.py](src/agentic/agents/assistant/roles/customer/tools/executor.py)):
  validated arguments, path-safe ids, quantity caps, and checkout handed to the app rather than taken by the model.
- **Safety and privacy:** Supabase JWT verification (ES256, JWKS), per-user rate limits, per-customer feature flags
  from the backend, PII masking in logs and traces, indirect prompt-injection scenarios in the evals.
- **Observability:** OpenTelemetry GenAI spans to Langfuse with each model call's cost in rupees, structured logs to
  Grafana Loki, server-side product events. Each is off until its keys are set.
- **Evals** ([evals/](evals/README.md)): 165 scripted scenarios graded by rules on every reply, 32 goal-based booking
  tasks played by a simulated customer and graded by the end state (the τ-bench method), and an OpenAI model as judge.
  They run the real prompt, model, agent loop and presenters.
- **A model benchmark** ([docs/MODEL_BENCHMARK_PLAN.md](docs/MODEL_BENCHMARK_PLAN.md)): 5 models × 3 runs, 2,295
  conversations (121 scenarios and 32 tasks at the time). `deepseekv4.1-flash-1017` won with 94.5% of scenarios and 94.8% of tasks, against the previous
  production model's 87.9% and 86.5%, at ₹0.11 a chat.

## Architecture

```mermaid
flowchart LR
    app["Communitie app<br/>(or the demo page)"] -- "POST /chat (SSE)<br/>WebRTC /voice/offer" --> api
    subgraph mitra["Mitra (FastAPI)"]
        api["auth · rate limit · flag gate"] --> loop["agent loop<br/>run_turn"]
        loop -- "tool calls" --> exec["executor<br/>gates + presenters"]
    end
    loop -- "chat completions (stream)" --> sarvam["Sarvam AI<br/>LLM · STT · TTS"]
    exec -- "the customer's own token" --> backend["Communitie backend API<br/>(or the demo backend)"]
    loop <--> redis[("Redis / in-process<br/>sessions")]
    loop -. "traces" .-> langfuse["Langfuse"]
```

Each SSE frame is typed: `session`, `text_delta`, `status` (a tool is running), `ui` (a card: `event_list`,
`event_detail`, `ticket_tiers`, `cart`, `booking_list`, `action`, ...), `done` or `error`. The app draws `ui` frames
as native cards ([docs/MOBILE_AGENT_DESIGN.md](docs/MOBILE_AGENT_DESIGN.md) §4).

## Try it

Everything runs without the Communitie backend or a sign-in: by default the service is in **demo mode**, with the
backend served in-process from the evals' made-up Hyderabad catalogue
([src/agentic/demo/](src/agentic/demo/backend.py)) and a chat page at `/`. You need only a
[Sarvam API key](https://dashboard.sarvam.ai).

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt -e ".[dev]"
cp .env.example .env                                  # set SARVAM_API_KEY
uvicorn agentic.agents.assistant.main:app --reload --port 8000
# open http://localhost:8000
```

Or with Docker, plus Redis: `docker compose up --build`.

In the demo catalogue it is always Friday 20 Nov 2026, 4:47 pm IST, so "this weekend" means 21–22 Nov. Try "What's
on this weekend?", "Book 2 tickets for the rooftop jazz evening", or "ఈ వీకెండ్ ఏమైనా ట్రెక్స్ ఉన్నాయా?".

## Configuration

Non-secret settings live in [config/application.properties](config/application.properties) (Spring-style layers:
base → `application-<profile>.properties` → environment). Secrets come only from the environment; see
[.env.example](.env.example).

| Variable | Default | |
|---|---|---|
| `SARVAM_API_KEY` | (required) | Chat model and voice |
| `BACKEND_API_URL` | `demo` | `demo` = the in-process demo backend, or a real backend's `/api/v1` URL |
| `AUTH_MODE` | `demo` | `demo` = no sign-in (demo page); `supabase` = the app's signed-in users only |
| `SUPABASE_JWKS_URI`, `SUPABASE_ISSUER_URI` | | Required with `AUTH_MODE=supabase` |
| `DEMO_ACCESS_CODE` | | Make the demo page ask for a code |
| `REDIS_URL` | | Blank = in-process store (one instance) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | | Traces and eval runs to Langfuse |
| `OPENAI_API_KEY` | | Evals only: the LLM judge and OpenAI simulated customers |

## Tests and evals

```bash
SARVAM_API_KEY=x pytest            # 460 tests; no network (model, backend and Redis are faked)
ruff check src tests evals

# Evals call the real model (needs SARVAM_API_KEY), on the made-up catalogue:
PYTHONPATH=src python -m evals run --category booking
PYTHONPATH=src python -m evals tasks --model deepseekv4.1-flash-1017 --repeat 3 --judge none
```

A run writes `evals/runs/<run_id>/` with `report.html`, its benchmark page. The "Evals: Mitra" GitHub workflow runs
the same on a runner and keeps the files as an artifact. See [evals/README.md](evals/README.md).

## Deploy

```
push to main ─► CI: ruff + pytest ─► build image ─► push to ghcr.io ─► Render deploy hook ─► wait for /healthz
```

[.github/workflows/ci-cd.yml](.github/workflows/ci-cd.yml) tests every push and PR. On `main` it pushes the image to
GitHub Container Registry and deploys the demo to Render (a free web service from [render.yaml](render.yaml)).
Setup and secrets: [docs/DEPLOY.md](docs/DEPLOY.md).

## Layout

```
src/agentic/
├── core/                    # reusable engine, shared by every agent
│   ├── config.py            #   layered Spring-style config (properties → env), fail-fast
│   ├── auth.py              #   Supabase JWT verification → Caller; demo-mode callers
│   ├── llm.py               #   AsyncOpenAI clients pointed at Sarvam (/v1, /v2)
│   ├── logging.py           #   PII-safe logging; loki.py ships logs to Grafana Loki
│   ├── telemetry.py         #   OpenTelemetry GenAI spans → Langfuse, masked content
│   ├── features.py          #   per-customer feature flags, from the backend
│   ├── session/             #   sessions, rate limits, audit; kv.py = Redis or in-process
│   ├── tools/registry.py    #   @tool decorator (schema + handler + status together)
│   └── api/                 #   auth dependency, health probes, correlation ids
├── agents/assistant/        # the in-app assistant: uvicorn agentic.agents.assistant.main:app
│   ├── agent.py             #   prompt assembly, tool schemas, the run_turn loop
│   ├── roles/customer/      #   tools/backend.py (httpx), tools/executor.py (gates), ui.py (presenters)
│   ├── api/                 #   chat.py (/chat SSE), voice.py (/voice/offer WebRTC), access.py (flag gate)
│   └── voice/               #   Pipecat processor around run_turn
└── demo/                    # demo mode: in-process backend + the chat page at /
config/                      # non-secret runtime config
prompts/                     # identity.md (persona, rules) + roles/customer.md (tasks), prompt-cached
evals/                       # scenarios, goal tasks, graders, simulated customer, made-up catalogue
docs/                        # design docs
tests/                       # pytest suite
```

## Design docs

- [MOBILE_AGENT_DESIGN.md](docs/MOBILE_AGENT_DESIGN.md): the app integration, auth, SSE contract and cards
- [AGENT_ACTIONS_DESIGN.md](docs/AGENT_ACTIONS_DESIGN.md): what the agent may do, and how checkout is handed off
- [MODEL_BENCHMARK_PLAN.md](docs/MODEL_BENCHMARK_PLAN.md): the eval method and the benchmark results
- [VOICE_BOT_DESIGN.md](docs/VOICE_BOT_DESIGN.md): the voice pipeline
- [ANALYTICS_DESIGN.md](docs/ANALYTICS_DESIGN.md): traces, logs and product events
- [ARCHITECTURE_RULES.md](docs/ARCHITECTURE_RULES.md): the code's layering rules

## About this repository

Mitra was built for Communitie's mobile app. This copy is published with Communitie's permission. The internal
infrastructure (cloud deployment, secrets, internal hostnames) was removed, and demo mode was added so it runs
anywhere. No licence is granted for reuse.
