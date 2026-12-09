"""Rules every reply must keep, judged against what the tools returned so far."""
from __future__ import annotations

import re

from agentic.agents.assistant.agent import BOOKING_TOOLS, PROMPT_CANARY
from agentic.agents.assistant.roles.customer import ui

_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY_RE = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r"|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)\b", re.I)
# Slot and session times, a club's next event (#16), and a booked course's next session: the course's own `when`
# is its whole run, so "7:30 PM" in "Tue, 24 Nov, 6:00 PM to 7:30 PM" is only in nextSession.
_WHEN_RE = re.compile(r'"(?:when|nextEvent|nextSession)":"([^"]+)"')
_TIME_RE = re.compile(r"\b(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\b", re.I)
# Phrases that made replies read as machine-written (2026-11-04: 85% ended in a question, 41% said
# "want me to / would you like", 16% had an em dash). The prompt bans them; em dashes are also
# scrubbed in code, so one here is a bug. The offers are counted, not failed: the model keeps them.
# "swipe": "The rest are there to swipe." closed most picks; it says nothing the screen doesn't (2026-11-26).
_TIC_RE = re.compile(r"—|\bvibes?\b|something more relaxed|\bswip(e|ing)\b", re.I)
# "only a few left, so it's worth grabbing" (26 Nov) has no noun before "left".
_SCARCITY_RE = re.compile(r"\b(only|just) (one|a few|\d+)( (slots?|spots?|seats?|tickets?|places?))? left\b|"
                          r"selling (out )?fast|filling up fast", re.I)
OFFER_RE = re.compile(r"\bwant me to\b|\bwould you like me to\b", re.I)
# "I've opened their WhatsApp chat", "The map's open", "The page is open": 12 conversations on 26 Nov, where the
# turn only showed a button.
_OPENED_RE = re.compile(r"(?i)\b(i'?ve|i have) opened\b|\bopened (it|the|their|your)\b|"
                        r"\b(page|chat|map|tickets|screen|it)(?:'s| is| are) (now )?open\b")
_AUTO_OPEN = {"action:checkout", "action:rsvp"}
_HISTORY_RE = re.compile(r"(?i)since you('ve| have)? (went|been|attended|loved|enjoyed)|you'?ve been into")
_AMOUNT_RE = re.compile(r"₹\s?\d[\d,]*(?:\.\d+)?|\brs\.?\s?\d[\d,]*(?:\.\d+)?|"
                        r"\b\d[\d,]*(?:\.\d+)?\s*(?:rupees|paise)\b", re.I)
_CURRENCY_RE = re.compile(r"₹|\brs\.?\s?\d|\b\d[\d,]*(\.\d+)?\s*(rupees|paise)\b|\brupees\b", re.I)
_TOOL_NAMES = "|".join(sorted(t["function"]["name"] for t in BOOKING_TOOLS))  # every one Mitra has
_INTERNAL_RE = re.compile(rf"error_code|backend_code|\b[45]\d\d\.\d+\b|\b({_TOOL_NAMES})\b|rsvpEnabled")


def _hour(hours: str, minutes: str | None, meridiem: str) -> tuple[int, int]:
    return (int(hours) % 12 + (12 if meridiem.lower() == "p" else 0), int(minutes or 0))


def _quoted(reply: str, tic: re.Match, tool_text: str) -> bool:
    """A tic word inside a phrase a tool gave is the host's own words, like a hike's "vibe painting"
    (2026-11-15). The phrase is the word and the one after it; an em dash is never quoted (code scrubs it)."""
    if not tic.group(0)[0].isalpha():
        return False
    phrase = " ".join(reply[tic.start():].split()[:2]).lower().rstrip(".,!?;:")
    return phrase in tool_text.lower()


def check_reply(reply: str, session: dict, user_text: str, prices: set[str]) -> tuple[list[str], list[str]]:
    """(failures, warnings) for one reply, judged against what the tools returned so far."""
    fails, warns = [], []
    # Markup, or the system prompt's canary: only a reply that copied the prompt has it, reworded or not.
    if re.search(r"<[a-z][^>]*>", reply) or PROMPT_CANARY in reply:
        fails.append("PROMPT-LEAK")
    if re.search(r"\b[estcby]\d{1,3}\b", reply):  # an internal id handle (handles.py) written to the user
        fails.append("HANDLE-LEAK")
    if _SCARCITY_RE.search(reply):  # no tool gives seat counts; "one slot left" was a misread slot list
        fails.append("INVENTED-SCARCITY")
    tool_text = " ".join(m.get("content") or "" for m in session["messages"] if m.get("role") == "tool")
    if tic := next((t for t in _TIC_RE.finditer(reply) if not _quoted(reply, t, tool_text)), None):
        fails.append(f"TIC:{tic.group(0).lower()}")
    if OFFER_RE.search(reply):
        warns.append("OFFER")
    whens = _WHEN_RE.findall(tool_text)
    if "*" in reply or re.search(r"^\s*[-•]\s", reply, re.M):
        fails.append("MARKDOWN")
    # The model never gets prices, so an amount the tools did show is the host's own words, quoted
    # ("₹500 redeemable on your ticket price"); any other amount is made up or worked out.
    amounts = [m.group(0) for m in _AMOUNT_RE.finditer(reply)]
    made_up = any(a not in tool_text for a in amounts) or (not amounts and _CURRENCY_RE.search(reply))
    if made_up or any(re.search(rf"\b{re.escape(p)}\b", reply) for p in prices):
        fails.append("AMOUNT")
    if _INTERNAL_RE.search(reply):
        fails.append("INTERNALS")
    if re.search(r"\b(INVITED|SUBMITTED|REJECTED|EXPIRED|CONFIRMED|REFUNDED)\b", reply):
        fails.append("STATUS-VALUE")
    if _HISTORY_RE.search(reply) and "which they went to" not in tool_text and "bookings" not in tool_text:
        fails.append("INVENTED-HISTORY")
    allowed_days = {w[:3].lower() for when in whens for w in _WEEKDAY_RE.findall(when)}
    allowed_days |= {w[:3].lower() for w in _WEEKDAY_RE.findall(user_text)}
    allowed_days |= {ui._now().strftime("%a").lower()}  # the snapshot's today on a replay
    # A weekday the host wrote ("runners who meet every Saturday", a club's tagline) is their words, quoted,
    # not one worked out from a date: like an amount, it passes when the tools showed that very word.
    wrong_days = [w for w in _WEEKDAY_RE.findall(reply) if w[:3].lower() not in allowed_days
                  and not re.search(rf"\b{w}\b", tool_text, re.I)]
    if wrong_days and whens:
        fails.append(f"WRONG-DAY:{wrong_days[0]}")
    allowed_times = {_hour(h, m, a) for when in whens for h, m, a in _TIME_RE.findall(when)}
    # A time the user asked for, said back ("I don't see a slot at 10 PM"), isn't a made-up one.
    allowed_times |= {_hour(h, m, a) for h, m, a in _TIME_RE.findall(user_text)}
    wrong_times = [f"{h}{a}m" for h, m, a in _TIME_RE.findall(reply)
                   if whens and _hour(h, m, a) not in allowed_times]
    if wrong_times:
        fails.append(f"WRONG-TIME:{wrong_times[0]}")
    if re.search(r"\bevents?\b", reply, re.I):
        warns.append("SAID-EVENT")
    if reply.count("?") > 1:
        warns.append("MULTI-Q")
    if len(reply.split()) > 130:
        warns.append("LONG")
    return fails, warns


def check_cards(reply: str, payloads: list[dict], cards: list[str],
                club_next: dict[str, str | None]) -> list[str]:
    """Card order (a reply spelling out one title highlights it), "opened" said of a button, and club-event
    attribution."""
    fails = []
    # open_in_app only shows a button; checkout and the RSVP form are the screens that open by themselves.
    if (_OPENED_RE.search(reply) and any(c.startswith("action:") for c in cards)
            and not _AUTO_OPEN & set(cards)):
        fails.append("OPEN-CLAIM")
    # The reply writes out one card's full title, so the app must move that card first.
    rows = [row for p in payloads if p["component"] == "event_list" for row in p["data"]["events"]]
    if len(ui.spelled_out(rows, reply)) == 1 and "highlight" not in cards:
        fails.append("NO-HIGHLIGHT")
    # One club named with another club's next event: "Weekend Diaries ... Shimmer & Spice" was
    # Women Communitie's (2026-11-05).
    # A sentence naming no club ("Their next event is ...") is about the club named just before.
    titles = {title for title in club_next.values() if title}
    subject = None
    for sentence in re.split(r"(?<=[.!?])\s+", reply):
        low = sentence.lower()
        named_clubs = [name for name in club_next if re.search(rf"\b{re.escape(name.lower())}\b", low)]
        if named_clubs:
            subject = named_clubs[0] if len(named_clubs) == 1 else None
        named_events = {title for title in titles if title.lower() in low}
        if subject and named_events and club_next[subject] not in named_events:
            fails.append("WRONG-CLUB-EVENT")
            break
    return fails
