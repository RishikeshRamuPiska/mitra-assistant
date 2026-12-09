# Mitra app actions: Show, Do, Go

Status: **proposed (2026-11-02), not built yet** · Extends
`MOBILE_AGENT_DESIGN.md` §4.3 (the `ui` components and `action` screens) and answers its Q4
("should Sia join/leave clubs itself?").

Mitra should be able to do anything a user can do in the app by asking, in chat or voice, except
pay. This doc defines how the agent decides **what to do with each request**, the wire contract
the app implements, and what changes in the agent and the app.

---

## 1. The rule

Every request ends in exactly one of three modes:

| Mode | What happens | The user sees |
|---|---|---|
| **Show** | The agent reads from the backend. Nothing changes. | A card in the chat (event list, detail, tiers, cart, club, ticket, …). |
| **Do** | The agent calls the backend **as the user** to make a small change, then shows the result. | A card in the chat with the new state (e.g. the club card now says Joined). |
| **Go** | The agent hands off to an app screen; the user finishes there. | The app opens the screen (or shows a button to it). |

Decide in this order; the first match wins:

1. **Money is involved** (paying, a paid RSVP after approval) → **Go**. Payment only ever happens
   in the app's own checkout and Razorpay. The agent never calls a payment endpoint.
2. **It needs input only the user can give on a screen**: a form (RSVP answers, personal details,
   profile fields, photos), a timed or interactive experience (the quiz), or a QR to scan → **Go**.
3. **It changes something, and is free, reversible, one backend call, with a customer endpoint
   that already exists** → **Do**.
4. **It only reads** → **Show**.
5. **Anything else** (cancel, refund, delete account, host tasks) → never Do. **Go** to the
   screen that handles it, or say who does (support).

Building a cart (`upsert_cart`) is already a Do under this rule: free, reversible, and nothing is
booked until the app's checkout confirms.

---

## 2. Catalogue

### Show (all exist today)

| User says | Tool | Card |
|---|---|---|
| "what do you suggest?", "what's trending?" | `get_recommended_events` | `event_list` |
| "treks this weekend under 500" | `search_events` | `event_list` |
| "tell me about the sunrise trek" | `get_event` | `event_detail` |
| "what tickets are there?" | `get_ticket_tiers` | `ticket_tiers` |
| "something like this" | `get_suggested_events` | `event_list` |
| "my tickets", "what did I book?" | `list_my_bookings`, `get_booking` | `booking_list`, `booking` |
| "clubs for runners" / "this club" | `search_clubs`, `get_club` | `club_list` |
| "my clubs" / "what's on in my clubs?" | `list_my_clubs`, `get_my_club_events` | `club_list`, `event_list` |
| "what's this club got coming up?" | `get_club_events` | `event_list` |
| "did the host accept my request?" | `get_my_rsvp_request` | none (Mitra says it) |

### Do

| User says | Tool (new) | Backend | Confirmation | Result |
|---|---|---|---|---|
| "join Trail Club" | `join_club` | `POST /customers/me/clubs/{clubId}/join` | none beyond the ask itself (Q1) | `club_list` card with `joined: true`, then `refresh` |
| "leave Trail Club" | `leave_club` | `DELETE /customers/me/clubs/{clubId}/join` | per-turn yes (D9) | `club_list` card with `joined: false`, then `refresh` |
| "book 2 early-bird" | `upsert_cart` (exists) | `PUT /customers/cart` | none; nothing is booked | `cart` |

The backend answers `club.already.joined` (record exists) on a repeat join and `club.not.joined`
(404) on a repeat leave. The agent treats both as success ("you're already in it"), not as errors.

### Go

| User says | Screen (`target.screen`) | Why it's a Go |
|---|---|---|
| "yes, checkout" / "pay" | `checkout` (exists) | money: the app's checkout → Razorpay |
| RSVP experience: "register me" | `rsvp` (exists) | the form's answers are the user's |
| invite-only: "request a spot" | `rsvp` (exists) | same form; afterwards the app shows its "requested" screen |
| "start the quiz", "play the contest" | `contest` (new) | personal details, then a timed quiz; see Q2 |
| "show the leaderboard" | `contest_leaderboard` (new) | full-screen list |
| "open the trek", "take me to it" | `event` (exists) | full page, gallery, updates |
| "open Trail Club" | `club` (exists) | full profile |
| "show my ticket / QR" | `booking` (exists) | QR for entry |
| "all my tickets" | `tickets` (exists) | |
| "show my clubs page" | `my_clubs` (new) | the Clubs tab |
| "show it on the map" | `explore_map` (exists) | |
| "my notifications" | `notifications` (new) | |
| "turn off notifications" | `notification_settings` (new) | the user flips the toggles |
| "edit my profile", "change my interests" | `profile` (new) | profile fields are a form (Q6) |
| "delete my account", "log out" | `account_settings` (new) | never a Do |

---

## 3. Screen registry (the app's contract)

`action.target.screen` → route. The app keeps this map in **one file** and uses its existing
helpers (its event-navigation module) rather than building paths by hand.

| screen | params | app route | status |
|---|---|---|---|
| `event` | `slug` or `eventId` | `eventSlugTarget(slug)` or `/events/id/[id]` | exists |
| `checkout` | `eventId, cartId, slotId` | `registrationResumeTarget` → `/events/id/[id]/register/payment?cart=&slot=` | exists |
| `rsvp` | `eventId, slotId?` | `registrationTarget(eventId, 'rsvp', slotId)` | exists |
| `booking` | `bookingId` | `/bookings/[id]` | exists |
| `club` | `slug` | `/clubs/[slug]` | exists |
| `tickets` | — | `/tickets` | exists |
| `explore_map` | — | `/explore?view=map` | exists |
| `contest` | `contestId` | `/contests/[id]` | **new** |
| `contest_leaderboard` | `contestId` | `/contests/[id]/leaderboard` | **new** |
| `my_clubs` | — | `/(tabs)/clubs` | **new** |
| `notifications` | — | `/notifications` | **new** |
| `notification_settings` | — | `/notifications/settings` | **new** |
| `profile` | — | `/(tabs)/profile` | **new** |
| `account_settings` | — | `/profile/account-settings` | **new** |

**"Start the quiz" lands on `/contests/[id]`, not `/play`.** The contest screen's Start runs
`startWithDetails`, which saves the personal details the contest needs and then opens `/play`.
Jumping straight to `/play` would skip that step.

**Capability list.** The app sends the screens it knows in `client_context.screens` (§4.3). The
agent only emits a screen that is in that list. If the list is missing (an older build), the agent
assumes the seven screens marked "exists". This lets new screens ship by OTA without breaking
older installs.

---

## 4. Wire contract changes

Everything still arrives the same way: `{"type":"ui","component":…,"data":…}` frames over the
`/chat` SSE stream, and the same frames as RTVI server messages on voice
(`MOBILE_AGENT_DESIGN.md` §4.2, `VOICE_BOT_DESIGN.md`). Three additions:

### 4.1 `action` gains `autoOpen`

```json
{"type":"ui","component":"action","data":{
  "action":"open","label":"Open the quiz","autoOpen":true,
  "target":{"screen":"contest","params":{"contestId":"…"}}}}
```

- `autoOpen: true`: the app navigates **as soon as the frame arrives**, and also renders the button
  in the transcript so the user can go back to it.
- `autoOpen: false` (or absent): button only.
- The agent sets `autoOpen: true` when the user asked to go there in their latest message ("open",
  "take me to", "start the quiz"), and always for `checkout`/`rsvp` after the confirmation gate.
  It leaves it false when Mitra is only suggesting a screen.
- **No replay:** when the app restores a past conversation, it never auto-opens an old action.
  Only frames received live can navigate.

### 4.2 New component `refresh`

After a Do, the app's cached data is stale (the Clubs tab still shows "Join"). The agent sends:

```json
{"type":"ui","component":"refresh","data":{"entity":"club","id":"…","slug":"trail-club","change":"joined"}}
```

| entity | change | app invalidates |
|---|---|---|
| `club` | `joined`, `left` | that club's profile, my clubs, home (`PICKED_FOR_YOU`, `FIND_YOUR_PEOPLE`) |
| `cart` | `updated` | that event's pending-cart snapshot |

The agent names **what changed**, never the app's query keys. The app maps each entity to its own
React Query keys. A build that doesn't know `refresh` ignores it, and its data catches up on the
next pull-to-refresh.

### 4.3 `client_context` additions

| field | example | used for |
|---|---|---|
| `screens` | `["event","checkout",…,"contest"]` | the capability list (§3) |
| `currentScreen` | `{"screen":"club","params":{"slug":"trail-club"}}` | "join **this** club", "start **this** quiz" without asking which one (Q5) |

Both are untrusted, like the rest of `client_context`. `currentScreen` only tells the agent what to
look up; the Do still requires that the agent fetched that entity itself (§5).

---

## 5. Safety

- **Do acts only on what this session fetched.** `join_club`/`leave_club` take the club id from
  server-side session facts recorded by `get_club`, `search_clubs` or `list_my_clubs`, the same
  pattern as checkout (`MOBILE_AGENT_DESIGN.md` D4). A club id the model invents, or one
  copied from host-written text in a tool result, is refused.
- **Confirmation:** leaving is gated by the per-turn yes (D9, the existing `requires_confirmation`
  executor gate). Joining is free and undone in one tap, so the ask itself is enough (Q1).
- **No money, ever.** No Do tool touches payment: orders, Razorpay, verification or refunds.
- **Navigation is low-risk.** The worst a wrong `autoOpen` does is open a screen. It still never
  fires for an old message.
- **Contest integrity.** Mitra never helps answer quiz questions. On voice the call ends before the
  quiz starts (§6, Q3).
- Do calls share the per-user rate limit and are logged with the tool name, like every other tool.

---

## 6. Voice

- **The call survives navigation.** The voice session lives in a provider at the root layout, not
  in the chat screen. When an action opens another screen, the call continues and a **mini-bar**
  (mic state, mute, end) floats over every screen. Tapping it returns to the chat.
- **Speak first, then go.** Mitra says one short line ("Opening the quiz now") before the
  `autoOpen` action, so the user isn't left on a new screen in silence.
- **Quiz:** opening `/contests/[id]/play` ends the voice call (Mitra says "good luck" first). A
  voice agent listening during a timed quiz could be asked for answers (Q3).
- **Razorpay:** while the native payment sheet or a UPI app is in front, the app mutes the mic and
  resumes it afterwards (Q4).

---

## 7. Agent changes (this repo, after sign-off)

1. **Tools**, appended at the end of `roles/customer/tools/backend.py` (cache-prefix order):
   - `join_club`, `leave_club` (`requires_confirmation=True` on leave). Club id from session facts.
     Already-joined and not-joined count as success. Emit `club_list` + `refresh`.
2. **`open_in_app`**: new screens (§3), an `autoOpen` argument, params validated per screen, and
   screens filtered by `client_context.screens`.
3. **Executor**: record club ids as session facts in the club presenters, and add a `refresh` ui
   event helper next to `ui.action`.
4. **`client_context`**: parse `screens` and `currentScreen`, and show `currentScreen` to the model
   in the context message.
5. **Prompt** (`prompts/roles/customer.md`): a "Show, do, go" section with the rule in §1, the Do confirmation rules, and the
   "speak first, then go" line for voice. Remove "Join or leave a club for them" from "What you
   can't do".
6. **Tests**: registry order, gate on leave, refusal of unfetched club ids, the capability filter,
   no `autoOpen` without an explicit ask, and the `refresh` frames.

## 8. App changes (the mobile app)

1. **Action handler:** one screen-registry file mapping §3 to routes, using its event-navigation
   helpers. Unknown screens are ignored.
2. **`autoOpen`:** navigate on live frames only; render the button either way.
3. **`refresh`:** map entities to query invalidations (§4.2).
4. **`client_context`:** send `screens` (from the registry's keys) and `currentScreen` (from the
   current route).
5. **Voice:** move the session to the root layout, add the mini-bar, end the call on quiz play,
   and mute the mic during Razorpay.
6. **Chat club card:** render `joined` from the frame (the card is built from the same
   `MobileHomeClubCardDTO` fields).

## 9. Rollout

1. **App first** (build or OTA): action handler, `screens`, `refresh`, voice provider. On its own
   it changes nothing, because the agent doesn't emit the new things yet.
2. **Agent second:** new screens go out only to apps that list them. `join_club`/`leave_club`
   work on every build, because the change happens in the backend. Older builds just show stale
   club state until refresh.
3. **Backend:** no change needed. Every endpoint above exists on `main` today.

## 10. Out of scope

Paying; cancelling or refunding a booking (support); editing profile or PII; deleting the account;
filling an RSVP form for the user; answering or hinting quiz questions; host or organiser tasks.

## 11. Open questions

| # | Question | Recommendation | Status |
|---|---|---|---|
| Q1 | Should `join_club` need a separate "yes", like checkout? | No. It's free, undone in one tap, and limited to clubs the session fetched. Leaving does need a yes. | open |
| Q2 | "Start the quiz": land on the contest screen or straight on `/play`? | Contest screen: its Start saves the required personal details first (§3). | open |
| Q3 | Voice during the quiz: end the call or just mute? | End it. A live agent during a timed quiz is an answer machine. | open |
| Q4 | Voice during Razorpay / UPI app switch? | Mute the mic, keep the call, resume after. | open |
| Q5 | Should the app send `currentScreen`? | Yes. It makes "join this" / "start this" work by voice without naming the thing. | open |
| Q6 | More Do actions: update interests, notification toggles? | Later. Interests is a multi-select form and toggles are a settings screen; both stay Go for now. | open |
| Q7 | Auto-open on an explicit ask, or always show a button first? | Auto-open on an explicit ask; a button when Mitra is suggesting. | open |
