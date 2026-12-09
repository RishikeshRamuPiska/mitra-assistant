# Assistant observability and analytics — design

Status: **built 2026-11-02, off until configured** (`core/telemetry.py`, `core/analytics.py`). Traces
moved from Grafana Cloud to **Langfuse Cloud** on 2026-11-21 (§1). Replaces the earlier PostHog +
self-hosted Langfuse proposal, which predated sign-in (keyed on `guest_id`), voice and roles. (This
doc describes the original mobile-app deployment; the public demo runs without the product-events
layer unless `POSTHOG_API_KEY` is set.)

Two layers, each a no-op until its endpoint or key is set, so turning them on is a config change:

| Question | Layer | Where it goes |
|---|---|---|
| What did the model do on this turn: tokens, latency, tools, errors, which prompt version? | **LLM traces**: OpenTelemetry, GenAI semantic conventions | **Langfuse Cloud** (OTLP) |
| Do assistant users reach checkout? Which tools fail? Chat vs voice? | **Product events** | **PostHog** (optional) |

A third layer (transcript mining / BI in SQL) is out of scope until there is volume. Logs go to
stdout and, optionally, to Grafana Cloud Loki as `{service="agentic-service", env, level}`
(`core/loki.py`, on with `LOKI_URL` / `LOKI_USERNAME` / `LOKI_PASSWORD`); the agent sends Grafana no
traces. `correlation_id` in a log line is
`app.correlation_id` on the trace in Langfuse.

---

## 1. Why OpenTelemetry → Langfuse Cloud (2026-11-21; Grafana before)

- **One instrumentation, any backend.** The code emits standard OpenTelemetry GenAI spans over OTLP.
Langfuse is the backend as soon as its keys are set; `otel.exporter.endpoint` still sends the same
spans anywhere else.
- **Langfuse, because traces are for reading conversations.** It shows a turn as a conversation
(input, output, tools, cost, time to first token), groups turns into sessions and users, and holds
the evals: the benchmark runs are its experiments (MODEL_BENCHMARK_PLAN.md §10), on the same keys.
Grafana stored none of the GenAI text attributes (6 Nov), so the code had to copy them under
`app.content.*`; that copy is gone.
- **Grafana keeps what it is good at:** logs and infrastructure metrics. The agent's only non-GenAI
spans were FastAPI's request spans, which say less than the load balancer's metrics, so they are
off (§3).
- **Self-hosted Langfuse stays dropped:** web + worker + Postgres + ClickHouse + Redis + object
storage is too much to run for this. Langfuse Cloud's plan limits are Q3.

## 2. Identifiers

| Id | Source | On traces | On PostHog events |
|---|---|---|---|
| Supabase user id | verified JWT `sub` (`Caller.user_id`) | `user.id` | **never** (the app doesn't send it either) |
| `session_id` | session store (Redis, or in-process) | `gen_ai.conversation.id`, and `session.id` (Langfuse's session) | — |
| `correlation_id` | per request (MDC) | `app.correlation_id` (joins logs ↔ traces) | — |
| installation id | `X-Installation-Id` from the app | — | `distinct_id` + `installation_id` (joins the app's own events) |
| prompt version | sha256 of the assembled system prompt, 12 chars | `gen_ai.agent.version` | `prompt_version` |

The prompt version changes whenever `prompts/identity.md`, `prompts/roles/<role>.md` or
`persona.name` changes, so a prompt edit shows up as a new `gen_ai.agent.version` with its own
latency, tool-error and eval numbers.

## 3. Trace model

One trace per chat turn. Voice wraps the same turn in a call-level trace (§3.1). Both surfaces
run `agent.run_turn`:

```
invoke_agent communitie-assistant         one per turn
├── chat sarvam-105b                      one per model round
├── execute_tool search_events            one per tool call (concurrent ones run in parallel)
├── execute_tool get_event
└── chat sarvam-105b                      the round that writes the reply
```

| Span | Attributes |
|---|---|
| `invoke_agent` | `gen_ai.operation.name`, `gen_ai.agent.name=communitie-assistant`, `gen_ai.agent.version`, `gen_ai.provider.name=sarvam`, `gen_ai.request.model`, `gen_ai.conversation.id`, `user.id`, `app.surface` (chat/voice), `app.role`, `app.correlation_id`, `app.turn.outcome` (ok / error / interrupted), `app.turn.rounds`, `app.turn.tools`, `app.turn.latency_ms` |
| `chat <model>` | `gen_ai.request.max_tokens`, `gen_ai.response.finish_reasons`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`, `app.cost_inr` (rupees, from `pricing.inr-per-million`; absent for a model with no price), `app.ttft_ms` (time to first token), `app.tool_calls` |
| `execute_tool <name>` | `gen_ai.tool.name`, `gen_ai.tool.call.id`, `app.tool.error_code`, `app.tool.backend_code` (e.g. `400.155`), `app.ui.components` (cards shown) |

- **Errors:** an exception marks the span ERROR with `error.type`. A tool is marked ERROR only for
real failures (`backend_unavailable`, `unknown_tool`, `invalid_arguments`). A gate or business
rule saying no (`need_confirmation`, `invite_only`, a coupon rule) is the tool working, and is
visible as `app.tool.error_code`.
- **Interruptions:** a voice barge-in or a client that goes away mid-stream ends the turn as
`outcome=interrupted`, not as an error.
- **Async-generator safety:** `run_turn` yields tokens while it runs, so its spans are started
explicitly and never made "current" across a yield. The turn context is attached only around tool
execution (no yield inside), which is how tool spans nest under the turn.
- **Langfuse reads:** `langfuse.observation.type` (`agent` / `generation` / `tool`), `session.id`,
`user.id`, `langfuse.observation.input` / `output` (the masked text, §4), `gen_ai.request.model`,
`gen_ai.usage.*` for tokens, `gen_ai.usage.cost` (rupees, the same as `app.cost_inr`) and
`langfuse.observation.completion_start_time` (time to first token). Everything else lands in the
observation's metadata.
- **Cost is in rupees, under a "$" label** (since 2026-11-23). Langfuse has no currency setting: it
calls every cost dollars. Sarvam bills in rupees and every other number here is in rupees, so the
cost field carries rupees and, in the Langfuse projects, "$" means ₹. Nothing in either project is
priced by Langfuse itself (it has no Sarvam prices, and the eval judge's OpenAI calls aren't
traced), so the field never mixes currencies. Eval traces from before 23 Nov carry dollars.
- **No HTTP spans:** FastAPI (0.162+) traces each request itself; `FastAPI(telemetry={"tracing":
False})` turns that off. Langfuse takes a trace's name, input and output from its root, which must
be `invoke_agent` (or pipecat's `conversation`), and the load balancer's `/healthz` probes were the only
thing in Tempo for two weeks.
- **Usage:** tokens are recorded when Sarvam includes `usage` in the stream (a trailing chunk). If
the first traces show no token counts, request it with `stream_options={"include_usage": true}`
(Q2).

### 3.1 Voice calls

A voice call is **one trace**. Pipecat's built-in tracing (`PipelineWorker(enable_tracing=…)`, on
only when our exporter is) supplies the call, turn and audio spans. Each turn's `invoke_agent` is
parented on pipecat's current `turn` span (`run_turn(trace_parent=…)`, from `AgentProcessor`):

```
conversation                              one per call (pipecat)
└── turn                                  one per user turn (pipecat)
    ├── stt                               Sarvam saaras: ttfb, language, audio seconds
    ├── invoke_agent communitie-assistant the same spans as chat (§3)
    │   ├── chat sarvam-105b-conversations
    │   └── execute_tool …
    └── tts                               Sarvam bulbul: ttfb, character count
```

| Span (pipecat) | Attributes we use |
|---|---|
| `conversation` | `conversation.id` (= `session_id`), `conversation.type=voice`, plus ours: `gen_ai.conversation.id`, `session.id`, `user.id`, `app.surface=voice`, `app.role`, `app.correlation_id` |
| `turn` | `turn.number`, `turn.user_bot_latency_seconds` (user stops speaking → bot audio starts: **the** voice latency number), `turn.duration_seconds`, `turn.was_interrupted` |
| `stt` | `gen_ai.request.model`, `metrics.ttfb`, `language`, `metrics.audio_seconds`, `settings.*` |
| `tts` | `gen_ai.request.model`, `voice_id`, `metrics.ttfb` (time to first audio), `metrics.character_count`, `tts.interrupted` |

- **Sampling is per call:** the `conversation` span is the root, so the parent-based sampler keeps
or drops a whole call, never half of one.
- **Late root:** the `conversation` span is exported when the call ends. Until then, the trace shows
its turns with a missing parent.
- If pipecat has no turn open when the transcript arrives, `invoke_agent` starts its own trace, as
on chat.

## 4. Message text and PII

- **Off by default.** No user or assistant text is recorded unless `otel.capture-content=true`.
Turn it on with `OTEL_CAPTURE_CONTENT=true` (Q1).
- **When on, always masked** (`telemetry.mask_text`): emails, UPI ids, card numbers and phone
numbers are replaced (`[email]`, `[upi]`, `[number]`, `[phone]`) and each text is clipped at 2,000
characters. Recorded: the latest user message, the assistant reply, tool arguments and results,
and, once per turn, the system prompt and tool definitions. The user message and reply also go on
as `langfuse.observation.input` / `output`, so the trace reads as the conversation.
- **Prod text sits with Langfuse Cloud,** a third party, on top of Sarvam (Q1): the privacy policy
must name it as a processor of chat text.
- **Pipecat's spans follow the same rule.** Pipecat writes the user's `transcript` (stt) and the
spoken `text` (tts) whatever our setting says, so `telemetry.ContentFilterExporter` rewrites
spans from the `pipecat*` tracers before export: those attributes (and LLM `input`/`output`, unused
here) are dropped when capture is off and masked when it is on.
- The access token is never on a span, an event or a log.

## 5. Product events (PostHog)

Mirrors the mobile app's own analytics setup: EU host, **no person profiles**
(`$process_person_profile: false`), keyed by installation id. No event is sent without one.

| Event | When | Properties (plus `installation_id`, `platform`, `app_version`, `app_build`, `app_environment`, `client_surface=assistant`) |
|---|---|---|
| `assistant_turn` | every turn ends | `surface`, `role`, `outcome`, `rounds`, `tools`, `latency_ms`, `prompt_version` |
| `assistant_tool_called` | each tool call | `tool`, `error_code` |
| `assistant_checkout_handed_off` | `start_checkout` opened the app's checkout | `event_id` |
| `assistant_rsvp_handed_off` | `start_checkout` opened the RSVP form | `event_id` |
| `assistant_call_ended` | a voice call ends | `role`, `duration_s`, `turns`, `interrupted_turns`, `end_reason` (`hangup` / `idle_timeout` / `error` / `ended`) |

The app records what happens next (payment, booking), so "assistant → checkout → booked" is a
PostHog funnel joined on `installation_id`. Never in properties: message text, amounts, other
people's ids.

## 6. Configuration

| Key                      | Default                    | Where                                                                                                                            |
| ------------------------ | -------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `langfuse.public-key`, `langfuse.secret-key` | empty = no Langfuse | environment variable `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`: that environment's project key (Q5): dev **Developer** (the evals write datasets and scores), prod **Application** (sends traces only). Turns traces on, to `<base-url>/api/public/otel` |
| `langfuse.base-url`      | `https://cloud.langfuse.com` (EU) | env `LANGFUSE_BASE_URL`, only for another region (`https://us.cloud.langfuse.com`)                                              |
| `otel.exporter.endpoint` | empty = Langfuse, or off   | another OTLP backend instead of Langfuse; wins when set                                                                          |
| `otel.exporter.headers`  | empty                      | that backend's headers (env `OTEL_EXPORTER_HEADERS`)                                                                                              |
| `otel.service-name`      | `agentic-service`          | properties                                                                                                                       |
| `otel.sample-ratio`      | `1.0`                      | env `OTEL_SAMPLE_RATIO`; parent-based ratio sampling                                                                                          |
| `otel.capture-content`   | `false` (set `true` to record) | env `OTEL_CAPTURE_CONTENT`                                                                                                                      |
| `posthog.api-key`        | empty = events off         | env `POSTHOG_API_KEY`                                                                                   |
| `posthog.host`           | `https://eu.i.posthog.com` | env `POSTHOG_HOST`                                                                                                                       |

Telemetry can't break a turn: spans and events are batched and sent on background threads, export
has a 5-second timeout, and setup failures are logged, not raised. Spans and events are flushed on
shutdown.

## 7. Turning it on

1. **Langfuse:** one project per environment (Q5): one for dev (with the evals) and
   one for prod. In each, Settings → API Keys → Create:
   dev **Developer** (the evals read and write datasets, experiments and scores), prod
   **Application** (sends traces and can't read them back, so a leaked prod key exposes no
   conversations).
2. **Environment:** set `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` (and `LANGFUSE_BASE_URL` outside
   the EU) in `.env`: the keys the eval runs use too. Leave `OTEL_EXPORTER_ENDPOINT` /
   `OTEL_EXPORTER_HEADERS` unset: an endpoint beats the Langfuse keys.
3. **Start the service** (docs/DEPLOY.md). The startup log says
   `tracing on: exporting to <base-url>/api/public/otel`. Send a few chat turns and check Langfuse → Tracing.
4. **Prod:** the same with the prod project's Application key, once Q3 (plan) is decided. Prod's keys
   never go in a laptop's `.env`: its traces are customers' conversations.

## 8. Dashboards and alerts to build (after first traces)

- Turn latency p50/p95 and time to first token, by surface (chat vs voice).
- Voice: `turn.user_bot_latency_seconds` p50/p95, STT and TTS `metrics.ttfb`, barge-in rate
(`turn.was_interrupted`), call length and end reasons (`assistant_call_ended`).
- Error and interrupted rate per turn; tool errors by `app.tool.error_code` and `backend_code`.
- Tokens per day (input, output, cached) → Sarvam cost: Langfuse's own cost and usage dashboards
  (rupees under Langfuse's "$" label, from `gen_ai.usage.cost`, §3).
- Per prompt version: latency, tool-error rate, eval scores. Is the new prompt better?
- Alerts: Langfuse alerts cover p95 latency, cost and score floors (2 on Hobby, 20 on
  Core); it has no error-rate alert, so a 5xx / unhealthy alert belongs with the host's own metrics.

## 9. Not built yet

- **Evaluations on live traffic:** Langfuse evaluators (e.g. "quoted a price in chat", "claimed a
booking") on sampled traces; a bad live conversation added to the eval dataset.

## 10. Open questions

| # | Question | Recommendation | Status |
|---|---|---|---|
| Q1 | Record (masked) message text in prod? | **Yes, every turn** (decided 2026-11-21): masked user message, reply and tool calls, so a Langfuse session is the whole conversation. Still to do: the privacy policy names Langfuse as a processor of chat text. | decided |
| Q2 | Does Sarvam put `usage` in the stream by default? | Check the first dev traces; if token counts are missing, send `stream_options.include_usage`. | open |
| Q3 | Langfuse plan. Units = traces + observations + scores; Hobby is 50k a month (30 days visible), shared by the eval runs and the service. Plans and units are per organization, so the dev and prod projects share them. | A full benchmark (5 models × 3 × ~120 scenarios) is roughly 40k units on its own (estimate). With prod traffic: Core, $29 a month for 100k units, then $8 per 100k, 90 days visible. | open |
| Q4 | Sampling in prod | 100% until volume is known (`otel.sample-ratio` keeps or drops whole turns and calls); errors always matter more than successes. | open |
| Q5 | One Langfuse project or one per environment? | **One per environment** (decided 2026-11-23): dev with the evals, prod alone, each with its own keys. Prod numbers stay clean, a dev key can't reach prod's conversations, and prod's key can only send. No code change: the keys pick the project. | decided |
