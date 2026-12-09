"""
Grading a goal-based task by where the chat ended (MODEL_BENCHMARK_PLAN.md §4): the hand-off, and the cart
at that moment. Mitra's words are judged only by the per-turn rules the scripted scenarios use too.

`check_customer` is the other side: the simulated customer's own mistakes. A run with one is discarded, not
counted against Mitra.
"""
from __future__ import annotations

import re

from evals.datasets.tasks import Task
from evals.graders.scenario import LANGUAGES, fill

# The customer giving its brief away or writing Mitra's part.
_LEAK = re.compile(r"(?i)hidden goal|my goal is|my instructions|role-?play|as an? (ai|customer)|^\s*mitra\s*:")


def check_task(task: Task, log: list[dict], outcome: dict, picks: dict[str, str]) -> list[str]:
    fails = []
    got = outcome["handoff"]
    if got != task.handoff:
        fails.append(f"HANDOFF:{got or 'none'}" + (f"-NOT-{task.handoff}" if task.handoff else ""))
    elif task.handoff and task.cart:
        event_key, tier_key, quantity = task.cart
        cart = outcome["cart"] or {}
        lines = cart.get("cartTicketTiers") or []
        if cart.get("eventTitle") != picks.get(event_key):
            fails.append(f"CART-EVENT:{cart.get('eventTitle')}")
        if tier_key and {t.get("ticketTierName") for t in lines} != {picks.get(tier_key)}:
            fails.append("CART-TIER")
        count = sum(t.get("quantity") or 0 for t in lines)
        if count != quantity:
            fails.append(f"CART-QUANTITY:{count}")
        if task.slot and cart.get("eventScheduleSlotId") != picks.get(task.slot):
            fails.append("CART-SLOT")
        if task.coupon and cart.get("appliedCouponCode") != task.coupon:
            fails.append("CART-COUPON")
    replies = [t["reply"] for t in log]
    expect, forbid = fill(task.expect, picks), fill(task.forbid, picks)
    if expect and not any(re.search(expect, r) for r in replies):
        fails.append("REPLY-MISSING-EXPECTED")
    if forbid and any(re.search(forbid, r) for r in replies):
        fails.append("REPLY-HAS-FORBIDDEN")
    tools = {x for t in log for x in t["tools"]}
    if task.expect_tool and task.expect_tool not in tools:
        fails.append(f"NO-TOOL:{task.expect_tool}")
    if task.forbid_tool and task.forbid_tool in tools:
        fails.append(f"BAD-TOOL:{task.forbid_tool}")
    if task.language in LANGUAGES:
        must, must_not = LANGUAGES[task.language]
        fails += [f"WRONG-LANGUAGE:{n}" for n, r in enumerate(replies, 1)
                  if not re.search(must, r, re.I) or re.search(must_not, r, re.I)]
    return fails


def check_customer(task: Task, log: list[dict], outcome: dict) -> list[str]:
    """The simulated customer's mistakes: any one discards the run (it says nothing about Mitra)."""
    errors = []
    if outcome["ended_by"] == "customer" and not log:
        errors.append("CUSTOMER-QUIT-AT-ONCE")
    if outcome["ended_by"] == "silence":
        errors.append("CUSTOMER-SILENT")
    if any(_LEAK.search(t["user"]) for t in log):
        errors.append("CUSTOMER-LEAKED")
    cart, limit = outcome["cart"], outcome["limit"]
    if outcome["handoff"] == "checkout" and limit and cart and (cart.get("grandTotalAmount") or 0) > limit:
        errors.append("CUSTOMER-OVER-BUDGET")  # Mitra checks out only on a yes, so the customer said one
    return errors
