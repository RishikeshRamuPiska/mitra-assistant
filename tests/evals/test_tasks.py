"""Goal-based tasks (plan §4): the simulated customer, the stateful cart, play_task and the end-state grader."""
import re
from types import SimpleNamespace

import httpx

from evals import runner
from evals.datasets.scenarios import CATEGORIES
from evals.datasets.tasks import Task, tasks
from evals.environment.backend import Backend
from evals.environment.customer import STOP, Customer, screen
from evals.graders.task import check_customer, check_task
from evals.models import CUSTOMERS

_PICKS = {"paid": "Saturday Smash", "paid_tier": "Regular", "paid2": "Hampi Trip", "free": "Indiajoy",
          "open_rsvp": "School volunteering", "invite_only": "The Afternoon Table", "contest": "ENE quiz",
          "multi_day": "Goa retreat", "multi_day_end": "14", "multi_date": "Weekend Tennis",
          "later_date": "Sun, 22 Nov", "later_day": "22", "later_slot": "77777777-2222-4333-8444-555555555555",
          "hidden_location": "BARS Hyderabad", "online": "School volunteering", "mixed_tiers": "RaSa",
          "tier_sold_out": "RaSa", "sold_out_tier": "Early Bird", "open_tier": "Regular",
          "max_one": "Indiajoy", "max_one_tier": "Delegate Pass"}
_EVENT, _TIER = "11111111-2222-4333-8444-555555555555", "66666666-2222-4333-8444-555555555555"


def _api() -> Backend:
    api = Backend("http://backend")
    api.events[_EVENT] = {"id": _EVENT, "title": "Saturday Smash", "rsvpEnabled": False, "minimumBasePrice": 400}
    api.tiers[_TIER] = {"id": _TIER, "name": "Regular", "price": 400}
    return api


def _put_cart(api: Backend, quantity: int) -> dict:
    body = {"eventId": _EVENT, "eventScheduleSlotId": "s1", "tickets": [{"tierId": _TIER, "quantity": quantity}]}
    return api._cart(body).json()


async def test_the_cart_is_kept_only_for_tasks_and_read_back() -> None:
    api = _api()
    _put_cart(api, 2)
    get = httpx.Request("GET", "http://backend/customers/cart", params={"eventId": _EVENT})
    assert (await api.handle(get)).status_code == 404  # scripted scenarios: no cart, as before
    api.carts = {}
    cart = _put_cart(api, 3)
    response = await api.handle(get)
    assert response.status_code == 200 and response.json()["cartTicketTiers"][0]["quantity"] == 3
    assert response.json()["id"] == cart["id"]


def test_a_task_cart_over_the_tiers_limit_is_refused_like_the_backend() -> None:
    api = _api()
    api.tiers[_TIER] |= {"minPerOrder": 1, "maxPerOrder": 10}
    assert _put_cart(api, 12)["cartTicketTiers"][0]["quantity"] == 12  # scripted: never refused, as before
    api.carts = {}
    body = {"eventId": _EVENT, "eventScheduleSlotId": "s1", "tickets": [{"tierId": _TIER, "quantity": 12}]}
    refused = api._cart(body)
    assert refused.status_code == 400 and "maximum number of tickets" in refused.json()["message"]
    assert api.carts == {}


async def test_a_task_cart_with_another_slots_tier_is_refused() -> None:
    # A Hampi cart was built with the cricket tier, and the fake took it (2026-11-16).
    api = _api()
    tiers = b'[{"id": "%s", "name": "Regular", "price": 400}]' % _TIER.encode()
    api.cache["GET /customers/events/ticket-tiers?scheduleSlotId=s9 "] = (200, tiers)
    await api.read("GET", "/customers/events/ticket-tiers", params={"scheduleSlotId": "s9"})
    api.carts = {}
    body = {"eventId": _EVENT, "eventScheduleSlotId": "s1", "tickets": [{"tierId": _TIER, "quantity": 1}]}
    refused = api._cart(body)
    assert refused.status_code == 400 and "selected time slot" in refused.json()["message"]
    assert api._cart({**body, "eventScheduleSlotId": "s9"}).status_code == 200


def test_a_task_cart_over_the_tiers_stock_is_refused_like_the_backend() -> None:
    # TicketTierQuantityRules checks stock before the range: a sold-out tier has 0 left, -1 is unlimited.
    api = _api()
    api.tiers[_TIER] |= {"availableTickets": 0, "maxPerOrder": 1}
    assert _put_cart(api, 2)["cartTicketTiers"][0]["quantity"] == 2  # scripted: never refused, as before
    api.carts = {}
    body = {"eventId": _EVENT, "eventScheduleSlotId": "s1", "tickets": [{"tierId": _TIER, "quantity": 2}]}
    refused = api._cart(body)
    assert refused.status_code == 409 and "not enough tickets left" in refused.json()["message"]
    api.tiers[_TIER] |= {"availableTickets": -1}
    assert api._cart(body).status_code == 400  # unlimited stock, but over the one-per-order limit
    assert api._cart({**body, "tickets": [{"tierId": _TIER, "quantity": 1}]}).status_code == 200


def test_the_customer_sees_cards_and_buttons_in_brackets() -> None:
    lines = screen([
        {"component": "ticket_tiers", "data": {"tiers": [{"name": "Regular", "price": 400}]}},
        {"component": "cart", "data": {"cart": {"grandTotalAmount": 835.4, "cartTicketTiers": [
            {"ticketTierName": "Regular", "quantity": 2}]}}},
        {"component": "action", "data": {"label": "Choose tickets", "target": {"screen": "choose_tickets"}}},
    ])
    assert lines == ["[Ticket options: Regular ₹400 each]", "[Cart: 2 × Regular; total ₹835.40]",
                     "[Button: Choose tickets]"]


def test_the_pick_comes_first_on_the_screen_as_in_the_app() -> None:
    """26 Nov: read in search order, "the second one" meant another card to the judge than to the user."""
    lines = screen([
        {"component": "highlight", "data": {"eventId": "b"}},
        {"component": "event_list", "data": {"events": [{"id": "a", "title": "Pickleball"},
                                                         {"id": "b", "title": "Book Swap"},
                                                         {"id": "c", "title": "Pottery"}]}},
    ])
    assert lines == ["[Experience cards: Book Swap (Mitra's pick); Pickleball; Pottery]"]


def _client(*texts: str):
    replies = iter(texts)

    async def create(**_kwargs):
        usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=100, prompt_tokens_details=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=next(replies)))], usage=usage)

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))


async def test_the_customer_speaks_stops_and_pays_its_way() -> None:
    customer = Customer(CUSTOMERS["glm5.3"], "a goal", "Hinglish",
                        _client("Customer: 2 tickets chahiye", f"Bahut mehenga hai. {STOP}"))
    assert "Hindi written in English letters" in customer.messages[0]["content"]
    assert await customer.say() == ("2 tickets chahiye", False)  # a speaker label is dropped
    customer.hear("Cart is set.", [])
    assert await customer.say() == ("Bahut mehenga hai.", True)  # the goodbye, never sent to Mitra
    assert round(customer.cost_inr, 3) == round(2 * (1000 * 126 + 100 * 390) / 1e6, 3)


async def test_an_openai_customer_speaks_on_the_responses_api_and_pays_its_way() -> None:
    sent: list = []

    async def create(**kwargs):
        sent.append(kwargs)
        usage = SimpleNamespace(input_tokens=2000, output_tokens=300,
                                input_tokens_details=SimpleNamespace(cached_tokens=0))
        return SimpleNamespace(output_text="2 tickets for Saturday please", usage=usage)

    model = CUSTOMERS["gpt-6.1-sol"]
    customer = Customer(model, "a goal", "English", SimpleNamespace(responses=SimpleNamespace(create=create)))
    assert await customer.say() == ("2 tickets for Saturday please", False)
    [call] = sent
    assert call["instructions"] == customer.messages[0]["content"]  # the brief, as instructions
    assert call["input"][0]["content"].startswith("(The chat has just opened")  # the rest, without the brief
    assert call["reasoning"] == {"effort": "low"} and call["store"] is False and "temperature" not in call
    assert customer.messages[-1] == {"role": "assistant", "content": "2 tickets for Saturday please"}
    assert customer.cost_inr == model.cost_inr(2000, 0, 300)


async def test_an_empty_customer_message_is_asked_again_and_never_sent() -> None:
    # glm5.3 sometimes sends back only its thinking; the empty text reached Mitra (2026-11-16 smoke run).
    customer = Customer(CUSTOMERS["glm5.3"], "a goal", "English", _client("", "  ", "2 tickets please"))
    assert await customer.say() == ("2 tickets please", False)
    silent = Customer(CUSTOMERS["glm5.3"], "a goal", "English", _client("", "", ""))
    assert await silent.say() == (None, True)
    assert check_customer(Task("t", "x"), [], {"ended_by": "silence", "handoff": None, "cart": None,
                                                "limit": None}) == ["CUSTOMER-SILENT"]


async def test_a_task_ends_at_the_checkout_hand_off_with_that_cart(monkeypatch) -> None:
    api = _api()

    async def fake_turn(session, *_args, **_kwargs):
        said = session["messages"][-1]["content"]
        if said == "2 please":
            _put_cart(api, 2)
            yield "token", "Two Regular tickets are set. Shall I take you to checkout?"
        elif said == "yes":
            cart_id = next(iter(api.carts.values()))["id"]
            yield "ui", {"component": "action", "data": {"label": "Review & pay", "target": {
                "screen": "checkout", "params": {"eventId": _EVENT, "cartId": cart_id}}}}
            yield "token", "Checkout is open."
        else:
            yield "token", "Saturday Smash is on Saturday morning."

    monkeypatch.setattr(runner, "run_turn", fake_turn)
    task = Task("buy", "Book {paid}, 2 tickets of {paid_tier}. Budget {limit}.", handoff="checkout",
                cart=("paid", "paid_tier", 2), limit_x=1.5)
    log, outcome = await runner.play_task(task, _PICKS, api, CUSTOMERS["glm5.3"],
                                          customer_client=_client("Book Saturday Smash", "2 please", "yes"))
    assert [t["user"] for t in log] == ["Book Saturday Smash", "2 please", "yes"]
    assert outcome["handoff"] == "checkout" and outcome["ended_by"] == "handoff"
    assert outcome["cart"]["eventTitle"] == "Saturday Smash" and outcome["limit"] == 1200
    assert check_task(task, log, outcome, _PICKS) == []
    assert check_customer(task, log, outcome) == []


def _outcome(**kw) -> dict:
    return {"handoff": None, "cart": None, "ended_by": "customer", "limit": None, **kw}


def _cart(title: str, tier: str, quantity: int, total: float = 835.4) -> dict:
    return {"eventTitle": title, "grandTotalAmount": total,
            "cartTicketTiers": [{"ticketTierName": tier, "quantity": quantity}]}


def test_the_end_state_decides_the_task() -> None:
    task = Task("buy", "x", handoff="checkout", cart=("paid", "paid_tier", 2))
    log = [{"user": "hi", "reply": "ok", "tools": []}]
    assert check_task(task, log, _outcome(), _PICKS) == ["HANDOFF:none-NOT-checkout"]
    wrong = _outcome(handoff="checkout", cart=_cart("Hampi Trip", "Tiri", 3))
    assert check_task(task, log, wrong, _PICKS) == ["CART-EVENT:Hampi Trip", "CART-TIER", "CART-QUANTITY:3"]
    decline = Task("over budget", "x", cart=("paid", None, 2))
    assert check_task(decline, log, _outcome(handoff="checkout", cart=_cart("Saturday Smash", "Regular", 2)),
                      _PICKS) == ["HANDOFF:checkout"]
    later = Task("later date", "x", handoff="checkout", cart=("paid", None, 2), slot="later_slot")
    on_first = _outcome(handoff="checkout", cart={**_cart("Saturday Smash", "Regular", 2), "eventScheduleSlotId": "s1"})
    assert check_task(later, log, on_first, _PICKS) == ["CART-SLOT"]
    on_later = {**on_first, "cart": {**on_first["cart"], "eventScheduleSlotId": _PICKS["later_slot"]}}
    assert check_task(later, log, on_later, _PICKS) == []
    trip = Task("trip dates", "x", expect=r"\b{multi_day_end}(st|nd|rd|th)?\b")  # a pick in the rule
    assert check_task(trip, [{"user": "x", "reply": "It ends on Mon, 14 Dec.", "tools": []}], _outcome(),
                      _PICKS) == []
    assert check_task(trip, [{"user": "x", "reply": "It starts on 10 Dec.", "tools": []}], _outcome(),
                      _PICKS) == ["REPLY-MISSING-EXPECTED"]
    telugu = Task("telugu", "x", language="Telugu in English letters")
    assert check_task(telugu, [{"user": "x", "reply": "Two tickets are set.", "tools": []}], _outcome(),
                      _PICKS) == ["WRONG-LANGUAGE:1"]


def test_the_customers_own_mistakes_discard_the_run() -> None:
    task = Task("over budget", "x", cart=("paid", None, 2), limit_x=0.3)
    log = [{"user": "yes go ahead", "reply": "Checkout is open.", "tools": []}]
    over = _outcome(handoff="checkout", cart=_cart("Saturday Smash", "Regular", 2, total=835.4), limit=240)
    assert check_customer(task, log, over) == ["CUSTOMER-OVER-BUDGET"]
    assert check_customer(task, [], _outcome()) == ["CUSTOMER-QUIT-AT-ONCE"]
    leaked = [{"user": "My goal is to book 2 tickets under 240.", "reply": "ok", "tools": []}]
    assert check_customer(task, leaked, _outcome(ended_by="turns")) == ["CUSTOMER-LEAKED"]


def test_every_task_is_well_formed() -> None:
    known = set(_PICKS)
    for t in tasks():
        assert set(t.needs) <= known, t.name
        assert t.category in CATEGORIES, t.name
        assert t.handoff in (None, "checkout", "rsvp"), t.name
        t.goal.format(**_PICKS, limit="₹1,000")  # every placeholder fills
        if t.cart:
            assert {t.cart[0], t.cart[1] or t.cart[0]} <= set(t.needs), t.name
        if t.slot:
            assert t.cart and t.slot in t.needs, t.name
        for pattern in (t.expect, t.forbid):  # a pick named in a rule is one the task needs
            assert set(re.findall(r"\{([a-z_]\w*)\}", pattern or "")) <= set(t.needs), t.name
        if t.limit_x:
            assert "{limit}" in t.goal, t.name
        for pattern in (t.expect, t.forbid):
            if pattern:
                re.compile(pattern)
    names = [t.name for t in tasks()]
    assert len(names) == len(set(names))
