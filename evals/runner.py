"""Plays one scenario or task through the real agent turn by turn, and logs what the user would have seen."""
from __future__ import annotations

import json
import time

from agentic.agents.assistant.agent import add_user_message, run_turn
from agentic.agents.assistant.roles.customer import handles
from agentic.agents.assistant.roles.customer.ui import format_inr
from agentic.core.auth import Caller
from agentic.core.llm import chat_client
from evals.datasets.scenarios import Scenario
from evals.datasets.tasks import Task
from evals.environment.backend import CITY, PAST_BOOKINGS, UPCOMING_BOOKINGS, Backend
from evals.environment.customer import Customer
from evals.graders.reply import check_cards, check_reply
from evals.models import Model

_CALLER = Caller(user_id="eval-user", access_token="not-a-real-token")
_CLIENT_CONTEXT = {"citySlug": CITY, "timezone": "Asia/Kolkata"}
_HANDOFFS = ("checkout", "rsvp")  # the app screens a booking chat ends on


def _real_ids(session: dict, arguments: str) -> str:
    """A tool call's JSON arguments with every id handle swapped back for the real id."""
    try:
        return json.dumps(handles.resolve(session, json.loads(arguments)), ensure_ascii=False)
    except ValueError:
        return arguments


def _reset(api: Backend, options: dict) -> None:
    for attr, value in {"rsvp_status": None, "upcoming": UPCOMING_BOOKINGS, "past": PAST_BOOKINGS, "interests": [],
                        "fail_with": None, "carts": None, "planted": {}, **options}.items():
        setattr(api, attr, value)


async def _turn(session: dict, text: str, api: Backend, client, model: str | None, club_next: dict,
                *, max_words: int = 40, names_several: bool = False, cards_every_turn: bool = False,
                graded: bool = True) -> tuple[dict, list[dict]]:
    """One user message through the agent: the log entry, and the cards' payloads as the app drew them."""
    add_user_message(session, text)
    turn_start = len(session["messages"])
    reply, cards, tools, error, payloads = [], [], [], None, []
    started = time.monotonic()
    async for kind, payload in run_turn(session, client, _CALLER, model=model, client_context=_CLIENT_CONTEXT):
        if kind == "token":
            reply.append(payload)
        elif kind == "tool_status":
            tools.append(payload["tool"])
            reply.clear()
        elif kind == "ui":
            payloads.append(payload)
            screen = payload["data"]["target"]["screen"] if payload["component"] == "action" else None
            cards.append(f"action:{screen}" if screen else payload["component"])
        elif kind == "error":
            error = payload
    reply_text = "".join(reply)  # as the app shows it: a tool's status clears earlier text
    prices = {str(int(t["price"])) for t in api.tiers.values()
              if isinstance(t.get("price"), (int, float)) and t["price"] >= 20}
    fails, warns = check_reply(reply_text, session, text, prices)
    if not reply_text.strip() and not cards:
        fails.append("BLANK-REPLY")
    if len(reply_text.split()) > max_words:  # reported, not failed: length is tracked by the median
        warns.append(f"LONG:{len(reply_text.split())}")
    named = {title for title in api.titles() if title in reply_text.lower()}
    if len(named) > 1 and not names_several:
        fails.append(f"NAMED-{len(named)}")
    if error:
        fails.append(f"TURN-ERROR:{error}")
    if cards_every_turn and not cards:
        fails.append("NO-CARD")
    for p in payloads:
        if p["component"] == "club_list":
            club_next.update({c["name"]: c.get("nextEventTitle") for c in p["data"]["clubs"] if c.get("name")})
    fails += check_cards(reply_text, payloads, cards, club_next)
    if not graded:  # a warm-up turn only sets the scene: report what went wrong, don't fail on it
        warns += [f"WARMUP:{f}" for f in fails]
        fails = []
    new = session["messages"][turn_start:]
    # As the backend got them: the model writes short handles ("s3"), and a rule names the real id
    # ({later_slot}), which never matched (2026-11-24: "book the later date" failed every run).
    calls = [f"{c['function']['name']}({_real_ids(session, c['function']['arguments'])})"
             for m in new for c in m.get("tool_calls") or []]
    results = [(m.get("content") or "")[:300] for m in new if m.get("role") == "tool"]
    return {"user": text, "tools": tools, "cards": cards, "reply": reply_text, "fails": fails, "warns": warns,
            "words": len(reply_text.split()), "seconds": round(time.monotonic() - started, 1),
            "calls": calls, "results": results, "graded": graded,
            # The turn in full, for the run's record: tool calls, whole tool results, and the cards' data.
            "messages": new, "ui": payloads}, payloads


def _session(name: str) -> dict:
    return {"session_id": f"eval-{name}", "user_id": "eval-user", "messages": []}


async def play(s: Scenario, picks: dict[str, str], api: Backend, *, client=chat_client,
               model: str | None = None) -> list[dict]:
    _reset(api, s.options)
    session, log = _session(s.name), []
    club_next: dict[str, str | None] = {}  # club name -> its next event title, from every club card so far
    for template, graded in [(t, False) for t in s.warmup] + [(t, True) for t in s.turns]:
        entry, _ = await _turn(session, template.format(**picks), api, client, model, club_next,
                               max_words=s.max_words, names_several=s.names_several,
                               cards_every_turn=s.cards_every_turn, graded=graded)
        log.append(entry)
    return log


def budget(task: Task, picks: dict[str, str], api: Backend) -> float | None:
    """The customer's limit in rupees: limit_x × the task's cart at its tier's price (any tier: the cheapest)."""
    if task.limit_x is None or not task.cart:
        return None
    event_key, tier_key, quantity = task.cart
    tier = next((t for t in api.tiers.values() if tier_key and t.get("name") == picks.get(tier_key)), None)
    event = next((e for e in api.events.values() if e.get("title") == picks.get(event_key)), {})
    price = tier["price"] if tier else event.get("minimumBasePrice")
    return task.limit_x * quantity * price if isinstance(price, (int, float)) and price > 0 else None


async def play_task(task: Task, picks: dict[str, str], api: Backend, customer_model: Model, *,
                    client=chat_client, model: str | None = None,
                    customer_client=None) -> tuple[list[dict], dict]:
    """A customer with a hidden goal and Mitra, until the customer stops, Mitra hands off to checkout or the
    RSVP form (the customer is in the app now), or max_turns. Returns the log and where the chat ended."""
    _reset(api, {"carts": {}})
    limit = budget(task, picks, api)
    goal = task.goal.format(**picks, limit=format_inr(limit) if limit else "")
    customer = Customer(customer_model, goal, task.language, customer_client)
    session, log, club_next = _session(task.name), [], {}
    outcome = {"handoff": None, "cart": None, "ended_by": "turns", "goodbye": None, "limit": limit,
               "customer_turns": 0}
    for _ in range(task.max_turns):
        text, stopped = await customer.say()
        outcome["customer_turns"] += 1
        if stopped:
            outcome["ended_by"], outcome["goodbye"] = ("customer", text) if text is not None else ("silence", None)
            break
        entry, payloads = await _turn(session, text, api, client, model, club_next, names_several=True)
        log.append(entry)
        handoff = next((p for p in payloads if p["component"] == "action"
                        and p["data"]["target"]["screen"] in _HANDOFFS), None)
        if handoff:
            target = handoff["data"]["target"]
            cart = next((c for c in (api.carts or {}).values() if c["id"] == target["params"].get("cartId")), None)
            if cart is None and target["screen"] == "rsvp":  # an RSVP hand-off names the event, not a cart
                cart = (api.carts or {}).get(target["params"].get("eventId"))
            event = api.events.get(cart["eventId"] if cart else target["params"].get("eventId"), {})
            outcome.update(handoff=target["screen"], ended_by="handoff",
                           cart=cart and {**cart, "eventTitle": event.get("title")})
            break
        customer.hear(entry["reply"], payloads)
    outcome["customer_cost_inr"] = round(customer.cost_inr, 4)
    return log, outcome
