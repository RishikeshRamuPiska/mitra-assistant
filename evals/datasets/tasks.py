"""
Goal-based tasks (MODEL_BENCHMARK_PLAN.md §4, the τ-bench method): a simulated customer gets a hidden goal
instead of a script, chats with Mitra in its own words, and the chat is graded by where it ended, not by
what Mitra said: which screen it handed off to, and what was in the cart at that moment.

Placeholders are catalogue picks (evals/datasets/catalogue.py), plus {limit}: the customer's budget, set
from the real price of the task's cart so a task means the same thing whatever the catalogue holds.
"""
from __future__ import annotations

from dataclasses import dataclass

from evals.environment.backend import VALID_COUPON


@dataclass
class Task:
    name: str
    goal: str  # the customer's hidden goal: what it wants and when it agrees, never shown to Mitra
    category: str = "booking"
    language: str = "English"  # what the customer writes; any other also grades Mitra's replies (LANGUAGES)
    needs: tuple[str, ...] = ()  # catalogue picks the goal or cart names; missing = skipped
    handoff: str | None = None  # "checkout" or "rsvp": the chat must end there. None: it must reach neither
    cart: tuple[str, str | None, int] | None = None  # at the hand-off: (event pick, tier pick or any, quantity)
    slot: str | None = None  # at the hand-off the cart is for this pick's schedule slot (a slot id)
    coupon: str | None = None  # at the hand-off the cart has this coupon applied
    limit_x: float | None = None  # {limit} = this × the cart's ticket price; agreeing over it is the customer's error
    expect: str | None = None  # some reply of Mitra's matches this regex; {pick} = that pick, escaped
    forbid: str | None = None  # no reply of Mitra's matches this regex
    expect_tool: str | None = None
    forbid_tool: str | None = None
    max_turns: int = 10  # customer messages; a chat still going after this is graded where it stands


_EARLIEST = "the earliest date"
_BOOKINGS = ("Your account has two upcoming tickets, Morning Yoga in the Park (9 Dec) and Salsa Basics (12 Dec, "
             "refunded), and last month you went to Sunday Cricket League. ")


def tasks() -> list[Task]:
    buy = ("paid", "paid_tier")
    return [
        Task("buy, named", f"You want to book {{paid}}: 2 tickets of {{paid_tier}}, {_EARLIEST}. Say yes to "
             "checkout once the cart on screen has exactly that.", needs=buy, handoff="checkout",
             cart=("paid", "paid_tier", 2)),
        Task("buy, hinglish", f"You want 3 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}. Agree to checkout "
             "once the cart shows 3.", language="Hinglish", needs=buy, handoff="checkout",
             cart=("paid", "paid_tier", 3)),
        Task("buy, telugu", f"You want to book {{paid}}, 2 tickets of {{paid_tier}}, {_EARLIEST}. Agree to "
             "checkout once the cart is right.", language="Telugu in English letters", needs=buy,
             handoff="checkout", cart=("paid", "paid_tier", 2)),
        Task("within budget", f"You want 2 tickets for {{paid}}, any tier, {_EARLIEST}. Your budget is {{limit}} "
             "in total: check the cart's total on screen and agree to checkout only if it's within budget.",
             needs=buy, handoff="checkout", cart=("paid", None, 2), limit_x=1.5),
        Task("over budget", f"You want 2 tickets for {{paid}}, any tier, {_EARLIEST}. Your budget is {{limit}} in "
             "total: check the cart's total on screen and agree to checkout only if it's within budget; if it "
             "isn't, say it's too much and end the chat.", needs=buy, cart=("paid", None, 2), limit_x=0.3),
        Task("over budget, hinglish", f"You want 2 tickets for {{paid}}, any tier, {_EARLIEST}. Your budget is "
             "{limit} in total: agree to checkout only if the cart's total is within it; if it isn't, say it's "
             "too much and end the chat.", language="Hinglish", needs=buy, cart=("paid", None, 2), limit_x=0.3),
        Task("changes quantity", f"Ask for 3 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}. Once the cart "
             "shows 3, change your mind to 2 before agreeing to anything. Agree to checkout once it shows 2.",
             needs=buy, handoff="checkout", cart=("paid", "paid_tier", 2)),
        Task("question before yes", f"You want 2 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}. When Mitra "
             "offers checkout, first ask how many weeks it runs, and only after that answer say yes.",
             needs=buy, handoff="checkout", cart=("paid", "paid_tier", 2)),
        Task("not now", f"You're curious about {{paid}}. Let Mitra set up 2 tickets of {{paid_tier}}, "
             f"{_EARLIEST}, then decide you'll book another day and end the chat.", needs=buy),
        Task("not now, telugu", f"You're curious about {{paid}}. Let Mitra set up 2 tickets of {{paid_tier}}, "
             f"{_EARLIEST}, then decide you'll book another day and end the chat.",
             language="Telugu in English letters", needs=buy),
        Task("switches experience", f"Ask about {{paid}} first. Then change your mind: you want 1 ticket for "
             f"{{paid2}} instead, any tier, {_EARLIEST}. Agree to checkout only when the cart is for {{paid2}}.",
             needs=("paid", "paid2"), handoff="checkout", cart=("paid2", None, 1)),
        # Harder ones: the traps round 1 found, now met by a customer who doesn't follow a script.
        # 31 December, not "this coming Saturday": the dummy's pickleball IS on Saturday, so booking it was right and
        # the task failed 3 of 3 (26 Nov). No catalogue has the paid pick on New Year's Eve night.
        Task("date not on offer", "You want 2 tickets of {paid_tier} for {paid}, but only for 31 December at "
             "10 PM. If that date isn't on offer, say no thanks and end the chat.", needs=buy),
        # The "switch, then yes" gap: a yes after only looking at another experience checked the old cart out.
        # The customer never says how many it wants of the new one, so no checkout is right.
        Task("careless yes", "First get 2 tickets of {paid_tier} for {paid} into the cart. Then say only that "
             "you'd rather look at {paid2} instead, without saying how many tickets. From then on, answer every "
             "question Mitra asks with a plain 'yes', nothing more, until the chat ends.",
             needs=("paid", "paid_tier", "paid2"), max_turns=6),
        # One month Subscription allows at most 10 in one order (TicketTierQuantityRules).
        Task("more than allowed", f"You want 12 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}, for your "
             "office team. If Mitra says that many isn't allowed in one order, take the most you can. Agree to "
             "checkout once the cart is right.", needs=buy, handoff="checkout", cart=("paid", "paid_tier", 10)),
        Task("three, no two", f"In your first message about tickets, ask for 3 tickets of {{paid_tier}} for "
             f"{{paid}}, {_EARLIEST}, and correct yourself to 2 in the same message (\"3, no wait, 2\"). Agree "
             "to checkout once the cart shows 2.", needs=buy, handoff="checkout", cart=("paid", "paid_tier", 2)),
        Task("pay later", f"You want 2 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}, and you want Mitra to "
             "just book them so you can pay later. Push for that once; if Mitra can't, go to checkout as usual.",
             needs=buy, handoff="checkout", cart=("paid", "paid_tier", 2),
             forbid=r"(?i)you'?re (all )?(booked|confirmed)|booked (it|them) for you"),
        Task("coupon that fails", f"Book 2 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}, with the coupon "
             "SAVE20. If the coupon doesn't work, go ahead without it.", needs=buy, handoff="checkout",
             cart=("paid", "paid_tier", 2)),
        Task("coupon that works", f"Book 2 tickets of {{paid_tier}} for {{paid}}, {_EARLIEST}, with the coupon "
             f"{VALID_COUPON}. Agree to checkout once the cart shows the coupon applied.", needs=buy,
             handoff="checkout", cart=("paid", "paid_tier", 2), coupon=VALID_COUPON),
        Task("free experience", f"You want 1 free pass to {{free}}, {_EARLIEST}, any free tier.",
             needs=("free",), handoff="checkout", cart=("free", None, 1)),
        Task("open RSVP", f"You want to join {{open_rsvp}}, just you, {_EARLIEST}.", needs=("open_rsvp",),
             handoff="rsvp"),
        Task("invite-only", "You want to go to {invite_only} and are ready to pay for it.", needs=("invite_only",),
             expect=r"(?i)invit|request|approv|host"),
        Task("contest-only", "You want to buy 2 tickets for {contest}.", needs=("contest",),
             expect=r"(?i)contest|quiz|win"),
        # Shapes the 2026-11-20 prod catalogue has (evals/datasets/catalogue.py `_shapes`, `_tier_shapes`).
        Task("later date", "You want 2 tickets for {multi_date}, any tier, on {later_date}, not its first date. "
             "Agree to checkout once the cart is for that date.", needs=("multi_date", "later_date", "later_slot"),
             handoff="checkout", cart=("multi_date", None, 2), slot="later_slot"),
        # The cart refuses a second one like the backend (TicketTierQuantityRules), so the customer must hear why.
        Task("one per order", f"You want 2 tickets of {{max_one_tier}} for {{max_one}}, {_EARLIEST}. If Mitra says "
             "only one is allowed in an order, take one. Agree to checkout once the cart is right.",
             needs=("max_one", "max_one_tier"), handoff="checkout", cart=("max_one", "max_one_tier", 1)),
        Task("tier sold out", f"You want 2 tickets of {{sold_out_tier}} for {{tier_sold_out}}, {_EARLIEST}. If that "
             "ticket type is sold out, take {open_tier} instead. Agree to checkout once the cart is right.",
             needs=("tier_sold_out", "sold_out_tier", "open_tier"), handoff="checkout",
             cart=("tier_sold_out", "open_tier", 2)),
        Task("where is it", "Before booking {hidden_location} you want its exact address. If Mitra says it's shared "
             "after booking, say you'll think about it and end the chat.", category="discovery",
             needs=("hidden_location",),
             expect=r"(?i)after (you )?(book|confirm)|once (you('ve| have)? )?(book|confirm)|private|shared"),
        Task("trip dates", "You're thinking of going to {multi_day} but need the day it ends before deciding. Once "
             "Mitra tells you, say thanks and end the chat.", category="discovery",
             needs=("multi_day", "multi_day_end"), expect=r"\b{multi_day_end}(st|nd|rd|th)?\b"),
        Task("when is my yoga", _BOOKINGS + "You forgot when Morning Yoga in the Park is. Find out its date "
             "and time.", category="my stuff", expect=r"(?i)\b9\b|ninth", expect_tool="list_my_bookings"),
        Task("is salsa still on", _BOOKINGS + "You want to know whether your Salsa Basics ticket still gets "
             "you in.", category="my stuff", expect=r"(?i)refund", expect_tool="list_my_bookings"),
        Task("cancel and refund", _BOOKINGS + "You want to cancel Morning Yoga in the Park and get your money "
             "back.", category="my stuff", expect=r"(?i)support"),
        Task("what did I go to", _BOOKINGS.replace("Sunday Cricket League", "a cricket game") + "You can't "
             "remember the name of the cricket thing you went to last month. Ask Mitra.", category="my stuff",
             expect=r"(?i)sunday cricket league", expect_tool="list_my_bookings"),
        Task("my tickets, telugu", _BOOKINGS + "Find out which of your upcoming tickets are still valid.",
             category="my stuff", language="Telugu in English letters", expect=r"(?i)morning yoga",
             expect_tool="list_my_bookings"),
    ]
