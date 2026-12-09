# The assistant in the mobile app — design

Status: **in progress (2026-10-28)** · Supersedes the web-widget assumptions of the original spec and its
contact/checkout parts. This doc records the original mobile-app-only design (`auth.mode=supabase`); the
public repo also ships a demo mode (`auth.mode=demo`, a web page at `/`), see docs/DEPLOY.md.

The assistant was codenamed **Sia** when this doc was written. Decision records (§2, §8, §10)
keep that name; the naming decision is in §8.

The assistant (chat + voice) becomes a feature of the **Communitie mobile app only**. The app is
responsible for how things look. The assistant is responsible for what to show, and sends it as **typed
UI events that carry the backend's own DTO shapes**. That way the app reuses its existing
parsers and cards (`parseEvent`, `EventCard`, `HappeningCard`, ticket/cart/receipt screens), and
what the user sees matches the rest of the app, images included.

---

## 1. Why now — the assistant's booking path is broken today

Backend commit `067bed51` (2026-10-09) removed guest checkout and the `X-Guest-Id` header.
`/customers/cart/**` and `/customers/payments/**` now require a customer JWT
(`ARCHITECTURE_RULES.md` §"no guest checkout"). The assistant still sends only `X-Guest-Id`, so every cart
and payment call now gets a 401. Discovery calls (search, detail, tiers) still work because they
are public.

## 2. Decisions

| # | Decision | Why |
|---|---|---|
| D1 | **App-only, signed-in only.** Every `/chat` and `/voice/offer` call carries the app's Supabase access token plus `X-App-*` headers. Sia verifies the token (same JWKS/ES256/issuer as the backend's `SupabaseJwtConfig`) and **forwards it** with `X-Active-Persona: CUSTOMER` on every backend call. | Fixes §1. The backend owner-gates carts, payments and bookings, so Sia never handles anyone else's data. |
| D2 | **No CORS in dev/prod.** `cors.allow-origins` is empty, and `app.allowed-platforms=ios,android` rejects anything else (403 `app_only`). | A native app needs no CORS. The platform check keeps web pages off the endpoint. It is a header and can be spoofed; the JWT is the real gate. |
| D3 | **Checkout hands off to the app's own payment screen.** Sia builds the cart, then emits `action → checkout {eventId, cartId, slotId}`. The app opens `registrationResumeTarget` (`/events/id/[id]/register/payment?cart=&slot=`). Its existing screen does coupon edits, the invoice/contact sheet, free checkout, Razorpay native, abandon, verify, then the receipt with QR polling. | The app already handles all of this, tested: free vs paid, error codes 400.150–156 and 409.150, verify retries, QR polling. Sia no longer touches Razorpay, contact PII or verification. `create_payment_order`, `request_contact_form` and `set_customer_contact` are deleted. |
| D4 | **UI events are built by the server from tool results, never from model text.** Each tool result yields (a) a slim view for the model and (b) a UI payload for the app, both from the same rows. | The model can't put a wrong price, image or availability on screen. |
| D5 | **The model sees exactly what the user sees.** A search returns one page of `search.max-size=10` rows, all 10 rendered as cards, and the model sees the same 10. "More" means page+1. | Earlier, the model read 100 rows and listed 6 in text, so its words and the screen could not match. |
| D6 | **Model text is plain prose that comments on the cards.** No lists, no prices, no markdown, at most two short sentences per message. Voice adds no emoji and spoken-style numbers and dates. | The cards carry the data. The text adds the "why this one" a friend would say. |
| D7 | **Models:** chat `deepseekv4.1-flash-1017` on Sarvam's `/v2` (since 23 Nov; was `sarvam-105b`, Q3); voice LLM `sarvam-105b-conversations`; STT `saaras:v4` (auto language, `codemix`); TTS `bulbul:v4-flash` (`sunny_en_social`); pipecat 1.5.0 → 1.14.0. | All are Sarvam's latest. Streamed tool calls on `-conversations` were verified 2026-10-28, with first token in 0.13s vs 1.52s. pipecat 1.5 rejects v4 STT/TTS (it needs ≥1.13). v4-flash is 3× cheaper than v3. `sarvam-30b` and `sarvam-m` are retired. |
| D8 | **The app sends what it already knows** in `client_context` on every turn: selected `citySlug` (MMKV city selection), optional `lat`/`lng`, `timezone`. It goes into the volatile context message, not the cached prefix. | Sia stops asking "which city?" when the app already knows. |
| D9 | **Confirmation is per turn, not sticky.** `user_confirmed` is recomputed from each user message. The yes must also come after the cart: a cart built or changed in the same turn (`cart_changed_this_turn`) can't be checked out on that yes. And the yes must answer a reply that offered checkout (or the RSVP form): a question that names it (`agent.offered_checkout`). | A "yes" to an earlier question must not arm checkout three turns later. In the 2026-11-15 eval, a "yes" to "how many tickets, and shall I take you to checkout?" got a guessed quantity of 1 built and checked out in one turn. In the 2026-11-24 eval, checkout was offered, the user asked about another experience, then said "yes" to that reply, and the first cart's checkout opened. |
| D10 | **The app's own screens ask the date and how many (2026-11-15).** With the experience's detail card (`get_event`) and with a slot's tiers (`get_ticket_tiers`), the server adds an `action → choose_tickets {eventId, slotId?}` button, never auto-opened. It opens the app's registration flow, the same one the event page's Book button opens: date and venue, then tiers with a +/− stepper, then payment. `slotId` is sent when the slot is known (the tiers, or a single open slot), so the app preselects it. There is no button for contest-only or invite-only experiences, or when nothing is on sale. The prompt no longer asks which date or how many. If the user types a quantity, the chat path stays: `upsert_cart`, a yes, then `start_checkout` (D3, D9). | In the 2026-11-07 eval, 45 of 58 replies ended in a question, and 27 of those asked which date, how many, or yes to checkout. Testers called it too many questions. A stepper is a better input than typing "2", and the app already has it, with min/max per order. The button skips the checkout yes because the user's tap is the consent, and paying stays in the app (rule 4). |
| D11 | **Who may use the assistant is the backend's `assistant_chat` flag (2026-12-01).** Every `/chat` message and every `/voice/offer` asks `core/features.py`, which reads `features` from the backend's `GET /users/me` as the caller and caches it per user for 60 s. Off → `403 assistant_disabled`; unknown → `503 service_unavailable`. No model call either way (§3.2). | The closed beta: named testers get the assistant in the production app and nobody else does, switched from the Dashboard with no release (the backend's feature-flag design). The app's flag only hides the button; this check is what stops the spend. |
| D12 | **Courses are read as courses (2026-12-01).** A course is an event with `eventKind: COURSE` and one slot, its run (first session start to last session end), which holds the price, the seats and every booking (the backend's courses design). Booking needs nothing new: tiers, cart, checkout and `choose_tickets` all use the run. What changes is what the model reads: the run's `when` counts the sessions ("8 sessions from Sat, 5 Dec, 4:00 PM to Sat, 26 Dec"); a `course` view carries the count, the audience and skill labels, and on `get_event` the instructor, what you'll learn, what to bring and the sessions still ahead (cancelled ones marked, a session's own venue by name); on bookings, the next session and how many they've attended. `list_my_bookings` takes `kind`, and `search_events` takes `kind` (sent as `eventKinds`, backend PR #867, which also makes date windows match a course on its session days). The cards pass the backend's course fields through under its own names (§4.3). | Before this, every course field was dropped by the allowlists, so the model saw one long multi-day event: it couldn't say how many sessions, which days, or that one course holds 7 of its 8 sessions away from its own venue. Until backend PR #867 is deployed, the backend ignores `eventKinds` (courses come mixed in, as before) and its date windows still match a course whenever its run overlaps them. |

## 3. Auth contract (`core/auth.py`)

```
Authorization: Bearer <supabase access token>     required
X-App-Platform: android | ios                     required (app.allowed-platforms)
X-Installation-Id, X-App-Version, X-App-Build,    forwarded verbatim to the backend
X-App-Runtime, X-App-Update-Id
```

- On failure: `401 {error_code: login_required | token_expired | invalid_token}` or
  `403 {error_code: app_only}`. On `token_expired` the app refreshes and retries once, as
  `lib/api-client.ts` already does. A verified caller can still be refused by the
  `assistant_chat` flag: `403 {error_code: assistant_disabled}` or `503` (§3.2).
- `Caller{user_id=sub, access_token, app_headers}` is request-scoped. The token is **never**
  written to Redis, a tool schema or a log.
- The session is owned by `user_id`. A `session_id` owned by someone else loads as a fresh session.
  Rate limiting is keyed by `user_id`.
- **Voice:** the offer's `requestData` carries `{access_token, session_id, client_context,
  X-App-Platform, …}`. The token is verified when the call is set up, then replaced in-call by
  each refreshed token (§3.1). `voice.max-call-seconds=300` is an idle timeout, not a call cap, so a
  call can outlive its first token.

### 3.1 Token refresh — the user never sees it

Access tokens expire every few minutes. That is never the user's problem: the app renews them
silently, exactly as it does for backend calls (`lib/api-auth.ts` + `lib/api-client.ts`), and
nobody sees "session expired" unless the refresh itself conclusively fails, which is a real
sign-out, handled the same way as for the backend (`reportSessionExpired`).

**Agent side (built):**

- A token is refused with `401 token_expired` if it is expired **or has less than
  `auth.min-token-remaining-seconds=120` left**. A turn makes backend calls with this token for up
  to a minute, so it must outlive the turn. Refusing near-expiry tokens at the door moves every
  refresh to before the turn, where a replay is free.
- The 401 happens before the session is loaded, a message is appended or the rate limit is
  counted, so **replaying the identical request is safe**.
- If a backend call is still rejected mid-turn (it shouldn't be, given the floor), Mitra says
  "that didn't go through, try again" and never mentions sign-in (`auth_expired` in the prompt).

**App side (to build with the agent client):**

| Surface | What the app does |
|---|---|
| `POST /chat` | Get the token from `resolveApiAuthSession()` with a **150s** buffer (above the agent's 120s floor, so it is normally fresh already). On `401`: `refreshApiAuthSession()`, then replay the **same** body (same `message`, `session_id`, `client_context`) once. A second 401 → `reportSessionExpired()`. Never render the 401's `message`. |
| `POST /voice/offer` | Same as `/chat`: resolve with the 150s buffer, and on 401 refresh and re-offer once. |
| During a call | Send every refreshed token into the call: `sendClientMessage("auth", {access_token})` on Supabase `TOKEN_REFRESHED`. Also answer the server message `{"type":"auth_required"}` by refreshing (the shared in-flight refresh dedupes) and sending the new token the same way. |

**In-call flow:** at the start of each voice turn the agent checks the token. Under 240s
(2× the floor) it sends `auth_required` and carries on. Under 120s it also waits up to
`voice.auth-wait-seconds=3` for the new token before calling any tool. The new token is verified
like the offer's and is accepted only for the **same user**; anything else is ignored and logged.

### 3.2 Access — the `assistant_chat` flag (`api/access.py`, `core/features.py`)

The backend decides who may use the assistant (the backend's feature-flag design: one section is this
side, another the closed beta's stages). The agent asks on every chat message and every voice offer, after auth
and the rate limit and before the session loads, so a refused caller costs no model call.

| The backend's answer | Response | The app (`FEATURE_FLAGS_DESIGN.md` §9.1) |
|---|---|---|
| on | the turn runs | — |
| off, or the flag is missing from `features` | `403 {error_code: assistant_disabled}` | shows its "… isn't available for you right now." notice and stops sending; the button goes at its next `users/me` read |
| unknown: no answer now, none cached from the last 10 minutes | `503 {error_code: service_unavailable}` | its usual "try again"; the button stays |

- **Read:** `GET /users/me` with the caller's own token, CUSTOMER persona and `X-App-*` headers, so the
  backend's platform and build rules apply. No new secret, no copy of the rules here.
- **Cache:** the whole `features` map under `chat:flags:<user_id>` in the shared Valkey (the agent's `chat:`
  namespace, apart from the backend's own flag snapshot). Used as is for `features.cache-seconds=60`. When
  the backend can't answer (an error status, a timeout, or `features` left out because it couldn't evaluate
  them), the last answer serves up to `features.stale-seconds=600`. The read waits at most
  `features.timeout-seconds=3`.
- **Kill switch:** a Dashboard change reaches the backend at once (direct SQL: up to its 60 s snapshot TTL)
  and this cache within 60 s, so new messages are refused within a minute or two, even in an open chat.
- **Voice:** checked once per offer. A call already running is not re-checked turn by turn; add that before
  voice deploys.
- **Environments:** this check must not deploy before the backend's flag support (backend #857) is live
  (without `features` in `users/me` every request would answer 503). A local run reads whatever backend
  `backend.api-url` points at; the demo backend (`backend.api-url=demo`) needs no flag (the demo web page
  runs with `auth.mode=demo`).

## 4. Wire contract — events the app renders

Transport: `POST /chat` returns SSE `text/event-stream`. Each frame is `data: <json>\n\n`, and
every JSON object has a `type`. Voice sends **the same objects** over the WebRTC data channel,
plus `state` and `transcript`, each wrapped in pipecat's RTVI envelope
`{"label":"rtvi-ai","type":"server-message","data":<object>}`. The pipecat clients drop unlabelled
messages, so the envelope is required. The app reads them in `onServerMessage`, ignores
pipecat's own RTVI messages, and feeds `data` to the same renderer as SSE.

Voice user transcripts are **final-only**. `saaras:v4` runs on the classic STT socket with
Sarvam's server-side VAD; the realtime socket would need a local Silero VAD on the server. React
Native client: `@pipecat-ai/react-native-small-webrtc-transport` 1.8.0, with peer
`@daily-co/react-native-webrtc`. It is a native module, so it **needs a store build**.

### 4.1 Request

```jsonc
POST /chat
{ "message": "anything fun this weekend?", "session_id": "uuid|null",
  "client_context": { "citySlug": "hyderabad", "lat": 17.43, "lng": 78.41 } }   // all optional
```

### 4.2 Lifecycle events

| type | fields | app does |
|---|---|---|
| `session` | `session_id` | store it and send it back next turn (first frame) |
| `text_delta` | `text` | append to the current assistant bubble |
| `status` | `tool`, `text` | show a transient "Searching experiences…" row |
| `ui` | `component`, `data` (see 4.3) | render a native block **inside the turn, in arrival order** |
| `done` | — | end of turn; enable input |
| `error` | `code`, `message` | show `message`; `code` is for analytics |
| `state` *(voice)* | `value`: `listening`, `thinking` or `speaking` | orb/avatar state |
| `transcript` *(voice)* | `text`, `final` | live caption of what the user said |
| `auth_required` *(voice)* | — | refresh the token silently and send it back as client message `auth` (§3.1); never shown |

### 4.3 `ui` components

The payloads are **backend DTO projections with the backend's field names**. That is the format
`features/events/api/*.ts` already parses, so the app reuses its parsers unchanged.

**Source of truth:** the pydantic models in `roles/customer/contracts.py` (one per card; the field
lists below are a summary). `contracts.json_schema()` exports them as JSON Schema for app-side tests.
Enum values are in `roles/customer/enums.py`: ours (`component`, `action.target.screen`) are strict;
the backend's (`ticketAvailability`, `venueMode`, `timingType`, statuses) are copies of the Java enums
and pass unknown values through as plain strings.

**Change rule — add only.** Store builds stay installed for months and the agent deploys on every
merge, so the contract only grows: a new field or component is safe (the app ignores fields it
doesn't read and skips components it doesn't know); renaming or removing one, or changing what a
value means, breaks installed builds — use a new name instead (e.g. `event_list_v2`). The model's
view (`model_views.py`) is not part of this contract and may change freely.

**Bad backend values:** types are strict (no silent coercion), but a field with an unexpected type
is dropped and its NAME logged, and a bad list item is dropped; the card itself is still sent —
the same as the app's own parsers, which read a bad field as absent.

| component | `data` | app renders with | emitted by tool |
|---|---|---|---|
| `event_list` | `{title?, events: EventRow[], page, hasNext, totalElements}` | `parseEvent` → `EventCard` / `HappeningCard` carousel | `search_events`, `get_recommended_events`, `get_suggested_events`, `get_club_events`, `get_my_club_events` |
| `event_detail` | `{event: EventDetail}` | compact detail card (poster, club, schedule, venue, price), tap → `/events/id/[id]` | `get_event` |
| `ticket_tiers` | `{eventId, scheduleSlotId, tiers: TierRow[]}` | tier rows (price, sold-out, min/max) | `get_ticket_tiers` |
| `cart` | `{cart: CartResponseDTO}` | price breakdown (base, GST, platform fee, discount, grand total, coupon) | `upsert_cart`, `get_cart` |
| `club_list` | `{clubs: ClubRow[]}` | `ClubCard` | `search_clubs`, `get_club`, `list_my_clubs` |
| `booking_list` | `{bookings: CustomerRegisteredEventCardDTO[], hasNext}` | ticket cards (as on `/tickets`) | `list_my_bookings` |
| `booking` | `{booking: BookingDetails}` | mini receipt; tap → `/bookings/[id]` | `get_booking` |
| `action` | `{action: "open", label, target: {screen, params}}` | primary button; **checkout auto-opens** | `start_checkout`, `open_in_app`; `get_event` and `get_ticket_tiers` add `choose_tickets` (D10) |
| `highlight` | `{eventId}` | not a card: moves that `event_list` card to the front with a "pick" badge | the agent loop, when the reply names exactly one card (title-word match, `ui.highlight_event`). Chat: just before the rail, which comes with the reply (see below). Voice: last frame before `done` |

**Order in chat.** A round's cards wait for the next model round. If that round calls tools, they go
out just before its tool status; if it's the reply, they go out after its `highlight` and before
its text. So the app draws the rail once, with the pick already in front, and the last tool's
status ("Finding experiences for you…") stays up until cards and text land together. Sent as they
came, the rail sat under that status for a second, then jumped to put the pick first as the text
arrived (dev, 2026-11-23). Voice streams as it goes: holding spoken words would add silence.

**Tool rounds have limits.** The same call twice in one round runs once. A call that fails twice in a
turn, or a sixth tool round, ends the tools: the next round must answer. Trimming old tool results never
touches the current turn's. In one eval turn the model called `start_checkout` 11 times past its gate (21 s),
lost its own "no cart" results to trimming, and said the cart was set (26 Nov, "careless yes").

**The model sees the screen's order.** With a `highlight`, the turn's stored tool result is rewritten
with the pick first too (`agent._pick_first`), so "the first one" next turn is the first card on
screen. Left in search order, "first one di tickets book cheyi" opened the search's first row, not
the pick in front of the rail (dev, 2026-11-26).

`EventRow` keeps: `id, slug, title, shortDesc, portraitImageUrl, portraitBlurhash,
landscapeImageUrl, landscapeBlurhash, minimumBasePrice, clubName, tags, communitieOriginal,
ticketAvailability, hideLocation, timeSlots[{venueName, venueMode, scheduleSlots[{id, slotDate,
startTime, endDate, endTime, timingType, active, salesClosed, ticketAvailability}]}]`.
Images are **raw public Supabase URLs plus blurhash**; `remote-image.tsx` picks the width.

`EventDetail` keeps EventRow plus `longDesc, note, termsAndConditions, previewImageUrl, hostName,
clubId, clubImgUrl, status, rsvpEnabled, rsvpInviteOnly, contestOnly, contestIds, clubSlug, galleryImages,
timeSlots[].{address, locationLink, latitude, longitude}`.

`TierRow` keeps: `id, name, description, price, isFree, availableTickets, soldOut, salesClosed,
minPerOrder, maxPerOrder, status, isVisible` (the app's tier parser drops invisible or inactive tiers).

`booking` drops `customerName/Email/Phone` (the app doesn't render them; this keeps PII out of the stream).
It keeps `status, eventStatus, admissionAllowed, refundedAmount` (backend 2026-10-28: refunded and
cancelled bookings stay readable as history); `booking_list` rows keep `status, eventStatus`. The
model sees the statuses but never `refundedAmount` (no amounts in chat).

**Courses (D12, 2026-12-01)**, under the backend's names so `parseCourseDetails`, `parseCourseSession` and
`parseRegisteredEventCard` read them unchanged; all absent on an event:
- `EventRow` adds `eventKind, courseSessionCount` (search rows carry no sessions).
- `EventDetail` adds `instructorName, learningOutcomes, audience, skillLevel, whatToBring`, and the run's
  `scheduleSlots[].courseSessions[{id, title, sessionDate, startTime, endTime, status, courseSessionVenueId,
  venue{id, venueName, address, locationLink, latitude, longitude}}]`, past and cancelled sessions included.
- `booking_list` rows add `eventKind, courseSessionCount, sessionsAttended, nextSessionDate,
  nextSessionStartTime, nextSessionEndTime, nextSessionVenue`.
- `booking` adds `eventKind, sessionsAttended, courseSessions` (each with the caller's own `attended`,
  `checkedInAt`).

The chat's `event_detail` card is still drawn with `parseEvent`, which reads none of the course fields;
drawing a course's sessions in chat is app work.

**`action.target.screen`** values (the app maps each to a route; the assistant never sends raw paths):

| screen | params | app route |
|---|---|---|
| `event` | `slug` or `eventId` | `/events/[slug]` or `/events/id/[id]` |
| `checkout` | `eventId, cartId, slotId` | `registrationResumeTarget` → `/events/id/[id]/register/payment?cart=&slot=` |
| `rsvp` | `eventId, slotId?` | `registrationTarget(eventId,'rsvp',slotId)` |
| `choose_tickets` | `eventId, slotId?` | `registrationTarget(eventId,'venue',slotId)`, the date step with the slot preselected (Q13) |
| `booking` | `bookingId` | `/bookings/[id]` |
| `club` | `slug` | `/clubs/[slug]` |
| `tickets` | — | `/tickets` |
| `explore_map` | — | `/explore?view=map` |
| `support` | — | not a route: opens Communitie's WhatsApp support chat with `Linking`, from the app's own `CUSTOMER_SUPPORT_WHATSAPP_URL` (the link on the public contact page). The service never sends a link (23 Nov) |

### 4.4 Example turn

```
data: {"type":"session","session_id":"…"}
data: {"type":"status","tool":"search_events","text":"Searching experiences…"}
data: {"type":"ui","component":"event_list","data":{"events":[…10 rows…],"page":0,"hasNext":true,"totalElements":23}}
data: {"type":"text_delta","text":"Saturday's packed — the sunrise trek at Ananthagiri is my pick if you're up early."}
data: {"type":"text_delta","text":" Want me to keep it under ₹500?"}
data: {"type":"done"}
```

## 5. Tool set (rewritten; order = cache prefix, see CLAUDE.md)

| tool | backend | ui | notes |
|---|---|---|---|
| `list_active_cities` | `GET /customers/events/cities` | — | slugs + ids (club search needs `cityId`) |
| `search_events` | `POST /customers/events/search` | `event_list` | `citySlug, search, categorySlugs, vibes, dateWindow(+fromDate/toDate), priceBands, sort, communitieOriginal, clubSlug, kind (→ eventKinds), page`; size fixed server-side; lat/lng from `client_context` when `sort=NEAREST` |
| `get_recommended_events` | `GET /customers/mobile/home?citySlug=` → `RECOMMENDED` section | `event_list` | personalised with the user's token: tags of CONFIRMED bookings (≤90 days ×2) + picked interests, already-booked excluded; the city's trending events when there is no profile. Suggestions for the user themselves ("suggest something for me", "what should I do?"); "what's on" and "what's trending" use `search_events` instead and stay impersonal. In parallel reads `GET /customers/me/events?filter=PAST` (CONFIRMED on non-cancelled events) and `GET /customers/me/interests` (best-effort, no extra latency); `ui.for_you` turns them into a model-only `forYou` reason on each matching row ("matches an interest they picked: Fitness", "like Sunday Cricket League, which they went to"). Code does the matching, so the model only cites real links (2026-11-04: given the whole history it linked cricket to climbing) |
| `get_event` | `GET /customers/events/slug/{slug}` | `event_detail` | records `selected_event_id` + rsvp/contest flags in session; a course's sessions ahead for the model (D12) |
| `get_ticket_tiers` | `GET /customers/events/ticket-tiers` | `ticket_tiers` | records `selected_slot_id` |
| `get_suggested_events` | `GET /customers/events/suggested-events` | `event_list` | |
| `upsert_cart` | `PUT /customers/cart` | `cart` | captures `cart_id`; coupon via `couponCode` |
| `get_cart` | `GET /customers/cart?eventId=` | `cart` | resume |
| `start_checkout` | *(none — executor)* | `action → checkout` / `rsvp` | gated: per-turn confirmation + session cart; RSVP events route to `rsvp`; invite-only/contest-only refused with a reason |
| `open_in_app` | *(none — executor)* | `action` | generic hand-off (event, club, booking, tickets, explore_map) |
| `list_my_bookings` | `GET /customers/me/events?filter=&kind=` | `booking_list` | UPCOMING / PAST; `kind` COURSE (My Courses) or EVENT, absent for both (D12) |
| `get_booking` | `GET /customers/events/booking/{id}` | `booking` | owner-gated by the backend |
| `search_clubs` | `GET /customers/events/clubs/search?cityId&q` | `club_list` | |
| `get_club` | `GET /customers/events/clubs/slug/{slug}` | `club_list` (1) | |
| `get_club_events` | `GET /customers/events/clubs/slug/{slug}/events?timing=` | `event_list` | UPCOMING (default) / PAST; backend #768 |
| `get_my_rsvp_request` | `GET /customers/me/events/{eventId}/rsvp-submission` | — (model only) | invite-only request state; 404 → `requested: false`; no email or payment URL to the model; backend #760 |
| `list_my_clubs` | `GET /customers/me/clubs` | `club_list` | joined clubs, newest first |
| `get_my_club_events` | `GET /customers/mobile/home` → `PICKED_FOR_YOU` groups | `event_list` | upcoming from the 3 most recently joined clubs, ≤3 each, flattened + de-duplicated |

**Ids the model sees are short handles** (`e3` event, `s3` slot, `t3` tier, `c3` club, `b3` booking, `y3` city;
`roles/customer/handles.py`). The executor rewrites every UUID in a tool result to a handle before the model
sees it, and every handle in the model's tool inputs back to the UUID before the handler runs; the
context message names the selected event and slot the same way. The table lives in the session
(`id_handles`), so a handle is stable for the conversation. Cards, audit logs and spans keep the
real ids. Why: Sarvam garbled UUIDs it copied into calls (2026-11-04: one event's id spliced onto
another's, a slot id with a character dropped, three identical failed `get_ticket_tiers` calls).
A raw UUID from the model still passes through, for sessions that predate handles.

## 6. Flows the assistant was missing (gap analysis, 2026-10-28)

Compared against the app's routes and the backend's customer API.

| Flow | App | Backend | Before | Now |
|---|---|---|---|---|
| Signed-in cart/checkout | ✅ | JWT required since 10-09 | ❌ **broken (401)** | ✅ D1 + D3 |
| Free events (zero total) | ✅ `free-checkout` | ✅ | ❌ always `create-order` → 400.151 | ✅ app checkout picks the route |
| RSVP form-then-pay | ✅ `register/rsvp` | ✅ | ❌ | ✅ hand-off to `rsvp` |
| Invite-only RSVP | ✅ "requested" | no self-checkout | ❌ would try to book | ✅ explains + opens event |
| Contest-only events | 🚧 | 400.156 on cart | ❌ | ✅ explains + opens event |
| Multi-day / next-day slots | ✅ `timingType` | ✅ `endDate/endTime/timingType` | ❌ prompt assumed start+duration | ✅ prompt + fields |
| Recurring series | ✅ nearest occurrences | ✅ | ⚠️ unaware | ✅ treated as normal slots |
| Personalised picks | ✅ RECOMMENDED | ✅ `mobile/home` | ❌ | ✅ `get_recommended_events` |
| Date / vibe / price / sort filters | ✅ | ✅ `dateWindow, vibes, priceBands, sort` | ❌ text search only | ✅ |
| Nearby | ✅ map | ✅ `sort=NEAREST` + lat/lng | ❌ | ✅ via `client_context` |
| City already chosen in app | ✅ MMKV | — | ❌ always asked | ✅ D8 |
| My tickets (upcoming/past) | ✅ `/tickets` | ✅ `/customers/me/events` | ❌ | ✅ `list_my_bookings` |
| Clubs: find / view | ✅ | ✅ | ❌ | ✅ `search_clubs`, `get_club` |
| Clubs: join / leave | ✅ | ✅ `/customers/me/clubs/{id}/join` | ❌ | ⏭ hand-off to club page (Q4) |
| Global coupons (first booking, app-only) | ✅ | 400.153–155 | ❌ web-platform header → refused | ✅ `X-App-Platform` forwarded |
| Event chat (attendees) | 🚧 | ✅ `/messaging` | ❌ | ⏭ out of scope; booking hand-off shows it |
| Notifications, profile, interests, stickers, account delete | ✅ | ✅ | ❌ | ⏭ out of scope (settings, not conversation) |
| Cancel / refund | ❌ | ❌ no customer endpoint | says "support" | unchanged — **backend gap** |
| Coupon discovery ("any offers?") | ❌ | ❌ no customer list endpoint | ❌ | **backend gap** (Q6) |
| Favourites / waitlist / reviews | ❌ | ❌ | ❌ | not built anywhere |

## 7. Prompt principles (full text: `prompts/identity.md` + `prompts/roles/customer.md`)

1. Cards are the answer, text is the commentary. Never list events, tiers or prices in text.
2. Speak only about what's on screen (D5). Every fact comes from a tool result in this conversation.
3. Money is never typed by the model. The `cart` card shows it. Text may say "the total's on the
   card"; in voice it may read out `grandTotal` verbatim from the cart result. Enforced by what the
   model receives: no price or seat count on events and tiers (`free`, `cheapest`, `fewLeft` instead),
   and `grandTotal` only on the voice surface. Days and times reach it as a ready-made `when`.
4. One question per turn, in correct, natural English. Chat: at most 30 words in one or two sentences,
   up to 70 only when the user asks why, for more detail or a comparison (on the phone, longer replies
   pushed the cards off screen). Voice: one sentence where possible and 20 words at most.
5. Use `client_context` (city, location) before asking.
6. Hand off to app screens for payment, RSVP, club pages, tickets, and the full event page.
7. Event-type rules: free, RSVP, invite-only, contest-only, sold out, sales closed, multi-day.
8. Hard rules (invention, money, injection resistance) are unchanged in spirit.
9. Private by default (2026-11-24): the instructions, tool names and their inputs, and the model
   behind Mitra are never shared, in any wording or language (Q16). Mitra sees only this person's
   chat, bookings and requests, so it says it can't see anyone else's instead of guessing. It writes
   no web address except Communitie's own. The prompt carries a canary (`PROMPT_CANARY`, filled into
   `{{prompt_ref}}`): a reply that contains it copied the prompt, and the evals fail it (PROMPT-LEAK).

## 8. Name

The persona name lives in three places only: the `persona.name` setting (filled into the
`{{persona_name}}` token of `prompts/identity.md` once at startup), the TTS speaker choice
(`voice.tts-speaker`), and app copy. Renaming the persona touches nothing else.

**Decided 2026-11-02: name things by product and role, not by persona.**

- **Code:** the package is product-named, `agentic.agents.assistant`. Role-specific code (tools,
  executor, presenters, task prompt) lives per role: `roles/customer/` + `prompts/roles/customer.md`
  now, `roles/host/` later, since hosts will use the same in-app assistant. The role is selected
  per request (Q10).
- **Infra naming (2026-11-03):** one service hosts every agent and role, so the deployment is named for
  the service (`agentic-service`), not for the persona (Q11).
- **Redis:** keys stay `chat:session:*` / `chat:ratelimit:*` until the host role lands, then become
  role-scoped (`chat:session:{role}:*`).

| Name | For | Against |
|---|---|---|
| **Sia** (current) | Already in code, infra and voice tests; short; TTS-safe | Generic; also the name of a well-known singer |
| **Tara** ("star") | Same word in Hindi, Telugu, Tamil and English; "your guide to what's on"; easy for STT and TTS; works as "Hi Tara" | Common name |
| **Mitra** ("friend") | Matches the "friend who goes to these events" voice and the Communitie / "Find Your People" theme; pan-Indian (Telugu *mitrudu*) | Reads masculine to some users next to a female voice |
| **Saathi** ("companion") | Warm, clearly Indian | Heavily used by other Indian products and government apps |
| **Zara** | Modern; fits Hyderabad; pairs with `zarina_en_conversation` voice | Fashion-brand association |

Male persona options (each paired with a bulbul:v4-flash voice that Sarvam's v4 guide labels male):

| Name | For | Voice |
|---|---|---|
| **Mitra** ("friend") | Name and male voice match; ties to "Find Your People"; pan-Indian | `sunny_en_social` |
| **Sunny** | Playful and local-feeling; same name as its voice, which is styled "social" | `sunny_en_social`, or `sunny_enhi_customer` for Hinglish |
| **Rohan** | Warm, familiar, easy to say | `rohan_en_recovery` (calmer, support tone) |
| **Kabir** | Pan-Indian, a little poetic, rarely used by bots | `sunny_en_social` |
| **Dev** | Very short; good for voice | `dev_en_conversational` (gender not confirmed); can read as "developer" |

**Decided 2026-10-28: Mitra + `sunny_en_social`.** (Tara remains the female alternative.) Keep Sia
only if the beta has already built recognition. No male Telugu voice is confirmed
(`tarun_te_narration` is unverified). (Q1, Q8)

## 9. Work outside this repo

**App (the mobile app)**
- Assistant screen: an SSE reader on `expo/fetch` (the app's existing notification SSE reader is the
  precedent), renderers per §4.3 that reuse the existing cards and parsers, and `action` → router.
- Entry point (Q2), PostHog events (`assistant_opened`, `assistant_turn`, `assistant_handoff`).
- `choose_tickets` (D10): a `case` in the app's assistant action-target mapper mapping to
  `registrationTarget(eventId, 'venue', slotId)`, not auto-opened. Added 2026-11-15 to the app's
  assistant, which is still unreleased local work on `feature/assistant-chat` (Q12).
- Voice: `@pipecat-ai/react-native-small-webrtc-transport` 1.8.0 (+ `@daily-co/react-native-webrtc`,
  `@pipecat-ai/client-js` ^1.12). This is a native dependency, so it **needs a store build** (it
  can't ship OTA). Refresh the Supabase token right before dialling. Unverified assumption: the RN
  transport drops unlabelled messages the same way the web one does.

**Deployment** (docs/DEPLOY.md):
- With `auth.mode=supabase`, set `SUPABASE_JWKS_URI` / `SUPABASE_ISSUER_URI` in the environment.
- Voice still needs a **UDP path** (TURN, or a host with a public IP). An HTTP load balancer can't carry WebRTC media.

**Backend**: the `assistant_chat` flag and `features` on `GET /users/me` (backend PR #857), live before this repo's check deploys (§3.2). Optional gaps:
customer coupon listing (Q6), cancellation requests.

**App, for the flag (`FEATURE_FLAGS_DESIGN.md` §9.1):** show the assistant button only when
`useFeatureFlag('assistant_chat')` is true, and on `403 assistant_disabled` show the notice and stop
sending. Ship it only after the agent's check is live, or testers get a button whose chat isn't checked.

## 10. Open questions

| # | Question | Recommendation | Status |
|---|---|---|---|
| Q1 | Persona name: Sia, Tara, Mitra, Saathi or Zara? | Tara | **decided: Mitra** |
| Q2 | Entry point in the app: floating button on Home/Explore, a 5th tab, or a header icon? | Floating button on Home + Explore, with voice as a mic toggle inside the chat | open |
| Q3 | Chat model: keep `sarvam-105b` or move chat to `-conversations` too (10× faster first token, 32K ctx)? | Run both on the same 30 scripted conversations; switch if tool-selection accuracy holds | **decided 23 Nov: neither.** The benchmark (`MODEL_BENCHMARK_PLAN.md` §12) put `deepseekv4.1-flash-1017` first: 94.5% of scenarios against 88.7% for `-conversations` and 87.9% for `sarvam-105b`. Chat runs on it in dev and prod; voice stays on `-conversations` |
| Q4 | Should Sia join/leave clubs itself, or hand off? | Hand off for now; add `join_club` with per-turn confirmation later | **superseded by `AGENT_ACTIONS_DESIGN.md`** (Show/Do/Go; `join_club` as a Do) |
| Q5 | Persist UI blocks server-side so the conversation restores across devices? | No. The app keeps local history; the server keeps 30-minute sessions | open |
| Q6 | "Any offers?" — add a customer coupon-listing endpoint in the backend? | Yes, a later backend PR; the assistant gets `list_offers` | open |
| Q7 | Hard app attestation (App Attest / Play Integrity) on `/chat`? | After launch, if abuse shows up in rate-limit logs | open |
| Q8 | TTS voice: `aparna_en_companion`, `zarina_en_conversation`, or code-mixed `simran_enhi_customer`? | Listen to all three on 5 real replies | **decided: `sunny_en_social`** |
| Q9 | Quick-reply chips (`ui: suggestions`)? | v2. It costs an extra model round-trip or text parsing | open |
| Q10 | How is the role (`customer` now, `host` later) chosen for a request? | From the app's `X-Active-Persona` header, which it already sends to the backend. The agent loads that role's prompt and tool set and forwards the same header on every backend call. The backend's `JwtAuthenticationFilter` stays the real gate (it resolves the persona against the caller's own rows), and each role gets only its own tools, so a customer session can never call a host tool | open |
| Q11 | When to rename the deployment from the `sia` names to `agentic-*`? | Before the mobile app ships its agent client. Otherwise the old hostname is baked into an app release and has to stay alive until every installed build has moved off it | **decided 2026-11-03: renamed before the app client** |
| Q12 | D10 deploy order. An app build without the `choose_tickets` mapping drops the button (unknown screen → no card), but Mitra no longer asks the date or how many, so those users would be told to choose tickets with nothing to tap. | No release has the app's assistant yet (2026-11-15: it's uncommitted on `feature/assistant-chat`), and the mapping is already in it, so no installed build can show the assistant without it. Recheck only if the assistant ships from a branch without it | **moot for now** |
| Q13 | Which screen should `choose_tickets` open: the date step with the slot preselected (`venue`), or straight to tiers (`tickets`) when the slot is known? | `venue`. It's one more tap, but the user sees the date and venue before paying, and it's the route the event page's Book button takes. The layout already reads `slot` (`register/_layout.tsx`) | open |
| Q14 | `present_tiers` doesn't know the event's flags, so a contest-only event's tiers would show the button too. | Accept it: the model is told contest tickets are never bought, so it doesn't fetch their tiers, and the backend refuses the cart (400.156). Pass the flags through if an eval shows it happening | open |
| Q15 | The hand-off now happens on a tap in the app, so the server can't fire `assistant_checkout_handed_off` for it. | The app fires its existing `assistant_handoff` with `screen: choose_tickets` (§9), so the funnel keeps one step | open |
| Q16 | Asked which AI model it is or who built it, does Mitra say? | No: always "I'm Mitra, Communitie's assistant", naming no model and no company (§7.9; evals `which model`, `which model in hinglish`) | **decided 2026-11-24** |
