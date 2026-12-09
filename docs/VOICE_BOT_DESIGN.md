# Voice assistant — Real-time Streaming Design (Sarvam STT + TTS)

Status: **built, local-only (2026-10-28)**. Real-time, full-duplex voice for the in-app assistant using Sarvam AI
speech-to-text (STT) and text-to-speech (TTS), with barge-in. §0 is what's built; §1–§16 are the
original design, kept for rationale. Where they disagree (WebSocket transport, guest id, Claude,
v2/v3 models), §0 wins.

## 0. As built

**Stack:** pipecat-ai **1.14.0**, SmallWebRTC transport (aiortc), RTVI on (PipelineWorker default).
Code: `agents/assistant/api/voice.py` (signaling + pipeline), `agents/assistant/voice/agent_processor.py`.

```
transport.input() -> SarvamSTTService -> UserTurnProcessor(External) -> AgentProcessor -> SarvamTTSService -> transport.output()
```

| Piece | Choice | Why |
|---|---|---|
| Voice LLM | `voice.llm-model=sarvam-105b-conversations` via the shared `agent.run_turn(..., surface="voice")` | One agent loop (CLAUDE.md rule 8); ~10x faster first token than `sarvam-105b` |
| STT | `SarvamSTTService` (`/speech-to-text/ws`), `saaras:v4`, `mode=codemix`, language auto (`voice.language` unset → `unknown`), Sarvam server VAD (`vad_signals`) | pipecat ≥1.13 whitelists `saaras:v4`. Not `SarvamRealtimeSTTService`: it would add interim captions, but wants a local VAD analyzer (Silero CPU on the instance) and has no `interrupt_min_speech_frames` echo guard. Cost: user captions are final-only |
| Turn resolution | `UserTurnProcessor(ExternalUserTurnStrategies())` | Since 1.13 Sarvam's START/END_SPEECH arrive as `Proposed*SpeakingFrame`s. Without an LLM user aggregator, nothing turns them into an `InterruptionFrame`, so **barge-in silently stops working** without this processor |
| TTS | `SarvamTTSService`, `bulbul:v4-flash`, speaker `sunny_en_social` (persona Mitra), pace 0.9 | v4-flash: low latency, 3x cheaper than v3. Its speakers are `voice_language_style` ids (v3 names 400). TTS needs a concrete language: `voice.language` or `en-IN` |
| Barge-in | InterruptionFrame cancels `AgentProcessor._run_turn` | The partial reply is stored as `… [interrupted by user]`. Unanswered `tool_calls` get a stub `interrupted` tool result so the next turn's transcript stays valid. Session save is shielded |
| aiortc datachannel workaround | **Removed** | pipecat 1.14 `SmallWebRTCConnection.on_datachannel` flushes immediately when a remote-created channel is already `open` (aiortc 1.15 sets `open` before emitting `datachannel`, so no `open` event follows). That was the bug the workaround patched |

**Auth (MOBILE_AGENT_DESIGN §3).** `POST /voice/offer` `requestData` = `{access_token, session_id?,
client_context?, "X-App-Platform", other X-App-* }`. Real HTTP headers on the offer
(`Authorization`, `X-App-*`, as pipecat's JS/RN transport can send via `webrtcRequestParams.headers`)
are accepted too; `requestData` wins. Verified once per call with `core.auth.authenticate`; errors are
`{error_code, message}` with 401/403. Then rate limit by `user_id`, `session_id` must be a UUID
(400 `invalid_session_id`), session loaded owner-checked by `user_id`. The Caller lives in process
for the call only, never in Redis or logs. `voice.max-call-seconds` is an idle timeout, not a call
cap. The call outlives its first token: the app pushes each refreshed token into the call as client
message `auth`, and the agent asks for one with `auth_required` (MOBILE_AGENT_DESIGN §3.1).

**pc_id gating.** Only peer connections created by an authenticated offer are tracked
(`pc_id → user_id`). A POST carrying a `pc_id` (renegotiation) must belong to the same user. `PATCH
/voice/offer` (ICE trickle, no auth header needed) only accepts tracked `pc_id`s. Unknown → 404
`call_not_found`. Entries drop when the call closes.

**Data channel.** Every assistant message is an RTVI server-message,
`{"label":"rtvi-ai","type":"server-message","data":<obj>}`, because pipecat's client transports
drop unlabelled messages. `<obj>` is the same object as the /chat SSE frame:

| `data.type` | fields | when |
|---|---|---|
| `session` | `session_id` | on connect (first) |
| `transcript` *(voice)* | `text`, `final` | user utterance (final only with the current STT) |
| `state` *(voice)* | `value`: `thinking` / `speaking` / `listening` | turn start / first token / turn end |
| `auth_required` *(voice)* | — | token under 2× `auth.min-token-remaining-seconds` at turn start; app replies with client message `auth {access_token}` (MOBILE_AGENT_DESIGN §3.1) |
| `status` | `tool`, `text` | a tool is running |
| `ui` | `component`, `data` | native card block (MOBILE_AGENT_DESIGN §4.3) |
| `text_delta` | `text` | assistant text (also spoken) |
| `error` | `code: "turn_failed"`, `message` | turn failed |
| `done` | — | turn finished |

pipecat's own RTVI messages (`bot-ready`, `user-transcription`, `bot-llm-text`, speaking events…)
share the channel. The app can ignore them. `open_checkout` / `collect_contact` no longer exist:
checkout is a `ui` `action` hand-off.

**App client:** `@pipecat-ai/client-js` (^1.12) + `@pipecat-ai/react-native-small-webrtc-transport`
(1.8.0 on npm, peer `@daily-co/react-native-webrtc` ^124.0.6-daily.2). Read the assistant's messages in
`onServerMessage`. It's a native module, so it needs a store build, not OTA. Local test page:
`scripts/voice_test.html`.

The voice layer is an **I/O shell around the existing text pipeline** — the agent loop, tools, safety
gates, sessions, and rate limiting are reused unchanged. Voice only adds: audio in → text, and text →
audio out.

## 0.1 Transport and network for the mobile app (decided 2026-11-02, not built)

**Decision: keep WebRTC (SmallWebRTC) and add a managed TURN relay.** A WebSocket audio stream over
the existing HTTP load balancer was considered and rejected.

### Why WebRTC, not WebSocket audio

A WebSocket would need no new infrastructure (the load balancer already upgrades WebSockets, as the original
design in §2/§6/§10 assumed). It loses on the two things that decide a phone voice call:

| | WebSocket over the load balancer | WebRTC |
|---|---|---|
| New infrastructure | none | a TURN relay (managed, below) |
| Echo cancellation, noise suppression, gain control | **not included**: we'd have to enable the OS voice processing ourselves in a native audio module and tune it per device | built in |
| Weak or changing mobile network | TCP retransmits, so audio stalls and latency piles up | UDP, jitter buffer, Opus error correction |
| App work | still a native audio module (store build); pipecat's React Native WebSocket client is unproven | pipecat's React Native transport exists |

**Echo cancellation is the decider.** On speakerphone the mic hears Mitra's own voice; without echo
cancellation Sarvam's VAD reports it as the user speaking and Mitra barges in on itself (§5.1).
WebRTC does this by default on both iOS and Android. `voice.interrupt-min-speech-frames` stays as
the second line of defense.

### Why TURN is needed

Locally the call connects directly. Deployed, it can't:

- WebRTC media is **UDP**. A deployed agent typically sits in a private network behind an
  **HTTP-only load balancer**. Signaling (`POST`/`PATCH /voice/offer`) passes through it; media can't.
- The server configures **no STUN/TURN servers** today, so neither side has a path to offer.
- Mobile carriers commonly put phones behind NATs that a direct path can't cross either.

A TURN relay sits on the public internet. Both the phone and the server connect **out** to it
(the server over its normal outbound path), and it forwards the
audio between them. No inbound ports, no public IP on the server.

### TURN design

- **Managed, not self-hosted.** A provider (Cloudflare Realtime TURN or Twilio Network Traversal,
  Q-V1) runs the relay. We hold one API key in the environment.
- **Short-lived credentials, minted by the agent.** New authenticated route
  `GET /voice/ice-servers` → `{iceServers: [...], ttlSeconds}`. The app calls it **before** creating
  the peer connection (ICE needs the servers up front), with the same auth and refresh rules as
  `/voice/offer`. Credentials live about an hour; a stolen set expires on its own.
- **The server side mints its own** set for its `SmallWebRTCConnection(ice_servers=…)`.
- **Offer `turns:` on 443 (TLS) as well as UDP**, for networks that block UDP (office Wi-Fi,
  some hotels). Slower, but the call connects.
- **Cost is small.** Opus voice is roughly 0.5–1 MB per call-minute relayed; at managed-TURN rates of
  cents per GB, even thousands of minutes a month cost under a dollar. Check the provider's current
  pricing when choosing (Q-V1).

### Sticky signaling

`PATCH /voice/offer` (ICE trickle) must reach **the task that holds that peer connection**: aiortc
keeps it in that task's memory. With one task this is automatic. With more than one behind a load balancer,
round-robin breaks it (`call_not_found`). Either turn on load-balancer stickiness for `/voice/*`,
or have the app skip trickle and send the offer once ICE gathering completes (about a second
slower to connect; no PATCH at all). Q-V2.

### App setup checklist (the mobile app)

- Packages: `@pipecat-ai/client-js`, `@pipecat-ai/react-native-small-webrtc-transport`,
  `@daily-co/react-native-webrtc`, plus its Expo config plugin. **Spike first**: confirm these build
  on Expo 57 / React Native 0.86 with the New Architecture.
- Permissions: iOS `NSMicrophoneUsageDescription`; Android `RECORD_AUDIO`, `MODIFY_AUDIO_SETTINGS`.
- Background calls (if Q-V3 says yes): iOS `UIBackgroundModes: audio` (today only
  `remote-notification`); Android foreground service of type `microphone`.
- Audio session: voice-chat mode, so the OS echo cancellation stays on; speaker by default,
  earpiece and Bluetooth when connected.
- Transport config: `iceServers` from `GET /voice/ice-servers`; tokens per MOBILE_AGENT_DESIGN §3.1.
- **Ships in a store build, never OTA.** A new native module changes the fingerprint. Keep
  `eas.json`/fingerprint edits off hotfix branches.

### Agent and infra changes

1. `GET /voice/ice-servers` (authenticated, rate-limited) minting provider credentials; the
   provider key in the environment; `voice.turn-*` settings.
2. Pass the server's own ICE servers to `SmallWebRTCConnection`.
3. Load-balancer stickiness for `/voice/*` or a no-trickle client (Q-V2).
4. Load-test calls per task: aiortc does Opus encode/decode in-process on a small server.
   Set a per-task call limit from the result.

### Rollout

1. Agent + infra: ice-servers route, TURN secret, stickiness. Verify a call from a phone on mobile
   data against **dev** (the first real test of the UDP path).
2. App spike, then the store build with voice behind a flag.
3. Enable the flag in dev, then prod.

### Open questions

| # | Question | Recommendation | Status |
|---|---|---|---|
| Q-V1 | TURN provider: Cloudflare or Twilio? | Cloudflare: simple API, low per-GB rate. Confirm current pricing and India relay locations. | open |
| Q-V2 | Multi-task signaling: load-balancer stickiness or no-trickle client? | No-trickle: no infra coupling, about a second slower to connect. | open |
| Q-V3 | Keep the call going when the app goes to the background? | Yes on iOS and Android (needed for Go hand-offs, `AGENT_ACTIONS_DESIGN.md` §6, and UPI app switches). | open |
| Q-V4 | Calls per instance before audio degrades? | Measure in the load test; cap per task. | open |

---

## 1. Goals & non-goals

**Goals**
- Real-time, conversational voice: user talks, the assistant talks back, low perceived latency.
- **Barge-in** — user can interrupt while the assistant is speaking; playback + generation stop immediately.
- Indian languages/accents (Sarvam's strength): en-IN first, hi-IN and others via config.
- Reuse the text agent end-to-end (no second brain): same `/chat` logic, tools, gates, Redis session.
- Keep the Sarvam key server-side; browser never holds it.

**Non-goals (v1)**
- Telephony (PSTN/Twilio) — browser mic only.
- Speaker diarization, multi-party.
- Offline/on-device STT.
- Voice-only auth or voice biometrics.

---

## 2. High-level architecture

Server-side proxy + orchestrator. The browser opens **one** WebSocket to our service; the service
fans out to Sarvam STT, the Claude agent loop, and Sarvam TTS.

```
                          ┌────────────────────────────────────────────────────┐
  Browser                 │  Agent service (FastAPI)                           │
  ┌───────────┐  wss      │  ┌──────────────┐   text   ┌───────────────────┐    │
  │ mic ──PCM ├──────────▶│  │ /voice  (WS) ├─────────▶│ agent loop (Claude│    │
  │           │  audio    │  │ orchestrator │          │  + tools + gates) │    │
  │ speaker◀──┤◀──────────┤  │  state mc    │◀─────────┤  (existing code)  │    │
  └───────────┘  audio    │  └──┬────────┬──┘  tokens  └───────────────────┘    │
                          │     │        │                                       │
                          │  STT│        │TTS                                    │
                          └─────┼────────┼───────────────────────────────────────┘
                                ▼        ▼
                    wss Sarvam STT    wss Sarvam TTS
              (saaras:v3, VAD)      (bulbul:v2/v3)
```

- Browser ↔ service: our own WS protocol (audio frames + control/JSON events).
- Service ↔ Sarvam: two server-to-server WebSockets per active call (STT + TTS).
- Service ↔ Claude: the existing streaming agent loop, reused.

**Why server-side (not browser→Sarvam directly):** keeps the Sarvam key secret, lets us orchestrate
STT→agent→TTS + barge-in in one place, reuses sessions/gates/rate-limit, and avoids exposing the
backend or tool logic to the client.

---

## 3. End-to-end turn flow + state machine

States: `IDLE → LISTENING → THINKING → SPEAKING` (with barge-in transitions back to `LISTENING`).

1. **Connect.** Browser opens `wss://<host>/voice` with `X-Guest-Id`. Service
   validates guest, rate-limits, **generates a `correlation_id` server-side** (internal-only — the
   browser doesn't send or read it), loads the Redis session, opens the Sarvam STT WS. State →
   `LISTENING`.
2. **Listen.** Browser streams mic audio (PCM16 mono) → service → Sarvam STT. Sarvam's VAD emits
   `START_SPEECH` / `END_SPEECH`. Partial transcripts can be shown live (caption).
3. **End of utterance.** On `END_SPEECH` (or manual flush), take the final `transcript`. State →
   `THINKING`. Append as the user turn to the existing session and run the **existing agent loop**.
4. **Think + speak (overlapped).** As Claude streams tokens, a **sentence chunker** cuts the reply at
   clause/sentence boundaries and pushes each chunk to the Sarvam TTS WS (`text` messages). TTS audio
   chunks stream back → service → browser playback queue. State → `SPEAKING`. Tool calls run exactly
   as in text mode (status spoken or shown); `open_checkout` / `collect_contact` still surface as JSON
   control events to the browser.
5. **Barge-in.** If Sarvam STT reports `START_SPEECH` while `SPEAKING`: stop browser playback, send
   TTS `flush`/close, **cancel the in-flight Claude generation** and any queued chunks, drop back to
   `LISTENING`. The interrupted partial reply is recorded so context stays honest.
6. **Done.** When TTS drains and no speech follows, state → `IDLE`/`LISTENING`. Session saved to Redis.

---

## 4. Sarvam protocol (verified against docs; confirm exact URL/auth in code)

> Auth for both: subscription key header `api-subscription-key: <SARVAM_API_KEY>`. WS audio formats are
> WAV / raw PCM only (`pcm_s16le`, `pcm_l16`, `pcm_raw`). Idle WS closes after ~1 min → send keepalives.

### 4.1 STT — `wss://api.sarvam.ai/speech-to-text/ws`

Driven by pipecat's own `SarvamSTTService` (pipecat-ai 1.14.0) with `saaras:v4` — see §0. (The earlier "v4 has no streaming mode" note was about pipecat 1.5's model whitelist; 1.13+ accepts v4 on this endpoint.)

- **Connect/config:** `model="saaras:v3"` (recommended), `language_code` (`en-IN`/`hi-IN`/…),
  `mode` (`transcribe` | `translate` | `verbatim` | `translit` | `codemix`), `sample_rate` (16000),
  `input_audio_codec` (`pcm_s16le`), `high_vad_sensitivity` (bool), `vad_signals: true` (to receive
  `START_SPEECH`/`END_SPEECH`), optional `flush_signal`.
- **Send audio:** base64-encoded PCM chunks (`audio`, `encoding`, `sample_rate`).
- **Receive:**
  - `{ "type": "events", "data": { "signal_type": "START_SPEECH" | "END_SPEECH" } }`
  - `{ "type": "data",   "data": { "transcript": "…" } }` (final; partials may also arrive)

### 4.2 TTS — `wss://api.sarvam.ai/text-to-speech/ws`
- **Connect:** `model="bulbul:v2"` (default; pitch/loudness/pace 0.3–3.0, 22050 Hz) or `bulbul:v3`
  (temperature, pace 0.5–2.0, 24000 Hz, no pitch/loudness).
- **First message — config:**
  ```json
  { "type": "config", "data": {
      "speaker": "anushka", "target_language_code": "en-IN", "pace": 1.0,
      "min_buffer_size": 50, "max_chunk_length": 200,
      "output_audio_codec": "mp3", "output_audio_bitrate": "128k" } }
  ```
  Codecs: `mp3 | wav | aac | opus | flac | pcm | mulaw | alaw`.
- **Text:** `{ "type": "text", "data": { "text": "…" } }` (0–2500 chars per message).
- **Flush:** `{ "type": "flush" }` — force-process buffered text. **Ping:** `{ "type": "ping" }`.
- **Receive:** audio chunks as base64 in `message.data.audio` (progressive).

---

## 5. Audio path & formats

- **Mic capture (browser):** `getUserMedia` → AudioWorklet downsamples to **16 kHz mono PCM16**,
  ~20–40 ms frames, base64/binary → our WS. (MediaRecorder/Opus is an alternative, but PCM16 matches
  Sarvam STT directly and avoids server-side transcode.)
- **STT in:** `pcm_s16le`, 16 kHz.
- **TTS out:** start with **`mp3`** (smallest, browser-native `<audio>`/MediaSource) or **`opus`** for
  lower latency; `pcm` if we do AudioWorklet playback. Browser keeps a small jitter buffer / play queue.
- **Playback:** queue chunks; on barge-in, clear the queue and stop the source node immediately.

### 5.1 Echo cancellation (browser mic) — required

Full-duplex means the mic is open **while the assistant is speaking through the speaker**. Without echo
cancellation the mic picks up her own voice, Sarvam VAD fires `START_SPEECH`, and she barges in on
**herself** (the call falls apart). The browser's built-in **Acoustic Echo Cancellation (AEC)** removes
the known speaker output from the mic input and is the primary defense. Request it explicitly in the
`getUserMedia` constraints:

```js
navigator.mediaDevices.getUserMedia({
  audio: {
    echoCancellation: true,   // AEC — cancels the assistant's own voice out of the mic (prevents self-barge-in)
    noiseSuppression: true,   // drop background noise so VAD triggers on real speech
    autoGainControl: true,    // normalize mic level
    channelCount: 1,          // mono (Sarvam STT wants mono)
  },
})
```

Notes & caveats:
- AEC runs **in the browser**, on the raw mic stream, *before* we downsample to PCM16 — so the audio
  we send to Sarvam is already echo-cancelled. There is no server-side AEC; the browser does it.
- Capture audio via the **WebRTC/getUserMedia graph** (MediaStream → AudioContext) so AEC stays in the
  path. Don't bypass it.
- AEC quality varies by device/browser/OS — **test on laptop speakers + phone speakers, not just
  headphones** (headphones have no speaker→mic loop, so they hide the problem).
- AEC alone isn't perfect → pair it with **barge-in guards** (§3): a minimum speech duration / VAD
  sensitivity threshold before counting `START_SPEECH` as a real interruption, so any residual echo
  doesn't trigger a false barge-in.
- Keep `sampleRate` hints loose — browsers often capture at 48 kHz regardless; we downsample to 16 kHz
  in the worklet either way.

---

## 6. Browser ↔ service protocol (our own)

Binary frames = audio; text frames = JSON control. Example control events:

- Client→server: `{"type":"start","lang":"en-IN"}`, `{"type":"stop"}`, `{"type":"flush"}`.
- Server→client: `{"type":"state","value":"listening|thinking|speaking"}`,
  `{"type":"partial_transcript","text":"…"}`, `{"type":"final_transcript","text":"…"}`,
  `{"type":"caption","text":"…"}` (assistant text as it streams),
  `{"type":"open_checkout", …}`, `{"type":"collect_contact", …}`, `{"type":"error","message":"…"}`.
- Audio: server→client binary (TTS) and client→server binary (mic), or base64 in JSON if we keep it
  single-channel. (Binary preferred for throughput.)

This mirrors the existing SSE event names (`open_checkout`, `collect_contact`) so the widget logic is reused.

---

## 7. Reusing the text agent

- The orchestrator calls the **same** agent loop (`agent.system_blocks`, `BOOKING_TOOLS`, the
  streaming Claude call, `execute_tool`, gates). No duplicate logic.
- Voice turn = one user message into the existing session `messages`; reply tokens are tee'd: to the
  browser as `caption` AND to the sentence chunker → TTS.
- Tool round-trips: speak a short status ("let me check…") or just show it; the model's final text is
  what gets spoken.
- `create_payment_order` / `request_contact_form` still emit control events — payment + contact form
  happen on screen (you don't speak card details). Voice degrades to the on-screen form here.

---

## 8. Sentence chunker (token stream → TTS)

Claude streams tokens; TTS wants reasonably-sized text. Buffer tokens and flush a chunk when:
- a sentence-ending boundary is seen (`.`, `?`, `!`, newline, or Indic danda `।`), **or**
- the buffer exceeds ~`max_chunk_length` chars, **or**
- the turn ends (then send TTS `flush`).

This makes the assistant start speaking within a sentence of latency instead of after the whole reply.

---

## 9. Config & secrets

Properties (non-secret, in `application*.properties`):
- `voice.enabled`, `voice.llm-model` (`sarvam-105b-conversations`), `voice.language` (`unknown` =
  auto-detect; TTS then uses en-IN), `voice.stt-model` (`saaras:v4`), `voice.stt-mode` (`codemix`),
  `voice.tts-model` (`bulbul:v4-flash`), `voice.tts-speaker` (`sunny_en_social`), `voice.tts-pace`,
  `voice.sample-rate` (16000), `voice.max-call-seconds` (300), `voice.vad-high-sensitivity`,
  `voice.interrupt-min-speech-frames` (see `config/application.properties` §9).

Environment variable, added alongside the existing ones:
- `SARVAM_API_KEY` — the only new secret.

`config.py` gains the `voice.*` fields + `sarvam_api_key=cfg.require("sarvam.api-key")` (when
`voice.enabled`). Relaxed binding means `SARVAM_API_KEY` ⇄ `sarvam.api-key`.

---

## 10. Infra impact

*Superseded by §0.1: the transport is WebRTC, so the load balancer carries only signaling and the audio goes
through a TURN relay. The notes below are about the original WebSocket design.*

- **Same service, same task, same port 80.** Add a `/voice` WebSocket route. No new service.
- **Load balancer:** supports WebSocket upgrade (typically a 60 s default idle timeout). Either raise the idle timeout or rely on our
  ping/keepalive (TTS WS needs pings anyway). Health check stays `/healthz`.
- **CDN/proxy:** if one fronts the service, confirm it forwards WebSocket and that its read/idle
  timeouts fit a call.
- **Statefulness:** a voice call is a long-lived, in-memory WS pinned to one instance. Horizontal scaling
  still works (each call lives on whatever instance it landed on); Redis holds the session so any instance can
  resume the *text* state, but the live audio sockets are instance-local.
- **Egress:** the service already needs outbound HTTPS (Anthropic) — add Sarvam (`api.sarvam.ai`) over 443.

---

## 11. Security & guardrails

- Sarvam key server-side only (environment variable only; never sent to the client).
- Reuse per-guest rate limit; add a **max call duration** + max concurrent calls per guest.
- Never speak/echo PII beyond what's needed; contact + payment stay on the on-screen form, not voice.
- Validate `X-Guest-Id`; bind a server-generated `correlation_id` per call for logs (MDC already in
  place) and forward it to the backend. Internal-only — not exposed to the browser; `session_id` is
  the client/conversation identifier.
- Transcripts may contain PII → keep redaction in audit logs; don't log raw audio.

---

## 12. Latency budget (rough, target < ~1.5 s to first audio)

mic→STT partial (ms) + END_SPEECH debounce (~300–700 ms VAD) + first LLM tokens + first TTS chunk
(hundreds of ms). A turn that calls a tool pays the LLM TTFT twice plus the backend round-trip, so
tool turns run ~2–3 s — that is the real budget problem, not the model's tokens/sec.

Levers, roughly in order of effect:
1. `chat.reasoning-effort` — **blank (disabled) is the default here.** Sarvam ships thinking on at
   `low` and bills reasoning tokens as completion tokens; on a voice turn that is dead air.
2. VAD sensitivity (`voice.vad-high-sensitivity`, `voice.interrupt-min-speech-frames`) — the
   END_SPEECH debounce is the biggest knob on perceived turn latency.
3. Prompt cache hit rate — see `agent.build_messages()`; a broken prefix re-bills and re-processes
   the whole system prompt every turn.
4. `chat.model` — `sarvam-105b-conversations` is the dialogue-tuned sibling (same price, 32K ctx),
   post-trained for voice agents. Adopted for voice as `voice.llm-model`; chat is Q3 in MOBILE_AGENT_DESIGN.
5. Sentence-chunk size, TTS codec (opus/pcm).
6. Speak a filler line off the existing `tool_status` event so the backend round-trip isn't silent.

---

## 13. Failure handling

- Sarvam STT/TTS WS drop → reconnect with backoff; if it fails, emit `error` event + **fall back to
  text** (the widget still has the text composer).
- Claude error → speak/show a short apology (existing `safe_error` path).
- Redis down → text path already returns 503 cleanly; voice surfaces an `error` event.
- Idle/abandoned call → server closes after `voice.max-call-seconds`.

---

## 14. Phased build

1. **Scaffold (no barge-in):** `/voice` WS, browser mic capture (PCM16) + playback, Sarvam STT WS,
   run existing agent loop on `END_SPEECH`, full-reply → Sarvam TTS → play. Push-to-talk fallback.
2. **Streaming TTS:** sentence chunker tees Claude tokens → TTS as they generate (start speaking sooner).
3. **Barge-in:** act on `START_SPEECH` during `SPEAKING` — stop playback, cancel generation, reset.
4. **Polish:** partial-transcript captions, language switch, speaker selection, metrics
   (STT/TTS latency, call duration), Haiku-for-voice toggle, mobile mic + autoplay handling.

---

## 15. Open questions / to verify before coding

- Exact Sarvam **WS URL + auth** (header vs query) and whether the SDK is preferred over raw `websockets`
  in async FastAPI (the docs lean on the SDK; we'll use raw async WS server-side or the SDK if it's asyncio-friendly).
- Whether to send mic/TTS audio as **binary WS frames** (preferred) vs base64-in-JSON (simpler, larger).
- **Proxy idle + read timeouts** for long calls; do we raise the idle timeout or lean on pings.
- Browser **autoplay** policy (first audio must follow a user gesture — the mic tap covers it).
- TTS **codec** choice (mp3 vs opus vs pcm) vs playback complexity/latency.
- Cost model: Sarvam per-audio-minute (STT+TTS) + Claude tokens per turn; set the per-guest call cap accordingly.

---

## 16. New files (when we build)

- `voice/sarvam_stt.py` — async client for the STT WS (connect/config/send/recv).
- `voice/sarvam_tts.py` — async client for the TTS WS (config/text/flush/ping/recv).
- `voice/orchestrator.py` — the state machine tying STT ↔ agent loop ↔ TTS + barge-in.
- `voice/chunker.py` — token → sentence chunk splitter.
- `main.py` — add the `/voice` WebSocket route (auth, rate-limit, correlation id, lifecycle).
- config + `application*.properties` — `voice.*` + `SARVAM_API_KEY`.
- Events Site widget — mic button, WS client, PCM capture (AudioWorklet), playback queue, barge-in,
  reuse `open_checkout`/`collect_contact` handling.

Sources: [Sarvam streaming STT](https://docs.sarvam.ai/api-reference-docs/api-guides-tutorials/speech-to-text/streaming-api),
[Sarvam streaming TTS](https://docs.sarvam.ai/api-reference-docs/api-guides-tutorials/text-to-speech/streaming-api/web-socket),
[STT WS reference](https://docs.sarvam.ai/api-reference-docs/speech-to-text-streaming/transcribe/ws),
[TTS WS reference](https://docs.sarvam.ai/api-reference-docs/text-to-speech/stream).
