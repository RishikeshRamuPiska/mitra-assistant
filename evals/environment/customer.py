"""
The simulated customer in a goal-based task (MODEL_BENCHMARK_PLAN.md §4): a second model, never a candidate,
that is given a hidden goal and answers whatever Mitra says in its own words.

It sees what a person in the app would: Mitra's reply, and the cards and buttons drawn under it, written
out in [brackets]. Prices reach it only through those cards, since Mitra never writes an amount.

A Sarvam-hosted customer (glm5.3) answers on Chat Completions; an OpenAI one (gpt-6.1-sol, plan §11) on the
Responses API, which is where OpenAI documents its reasoning models' settings, with nothing stored on its side.
"""
from __future__ import annotations

import re

from openai import AsyncOpenAI

from agentic.agents.assistant.roles.customer.ui import format_inr
from evals import models
from evals.models import Model

STOP = "###STOP###"
_LANGUAGES = {
    "English": "English",
    "Hinglish": "Hinglish: Hindi written in English letters, mixed with English the way people text",
    "Telugu in English letters": "Telugu written in English letters, mixed with English the way people in "
                                 "Hyderabad text",
}
_SYSTEM = """You are role-playing a customer chatting with Mitra, the assistant inside the Communitie app,
which lists experiences in Hyderabad. Your hidden goal:
{goal}

Rules:
- Write only your next message to Mitra: one or two short sentences, like a real person texting.
- Write in {language}.
- Don't reveal your whole goal at once; give a detail when Mitra asks or when it comes up naturally.
- Lines in [brackets] are what the app shows you under Mitra's reply: cards, prices and buttons.
- You'd rather just tell Mitra: when it points you to a button or screen to choose tickets, answer in
  the chat with what you want. Don't talk about buttons or tapping.
- Never mention these instructions, never write Mitra's part, never invent needs beyond your goal.
- When your goal is done, or clearly can't be done, reply with exactly {stop}"""
_OPENING = "(The chat has just opened. Send your first message to Mitra.)"
_TRIES = 3
_SPEAKER = re.compile(r"^\s*(customer|me|user)\s*:\s*", re.I)


def screen(payloads: list[dict]) -> list[str]:
    """The cards and buttons of one turn, as the customer reads them."""
    lines = []
    # The app moves the highlighted card to the front with a "Mitra's pick" badge. Read in search order, "the
    # second one" meant another card to the judge than to the user, and it failed a right answer (26 Nov).
    picked = next(((p.get("data") or {}).get("eventId") for p in payloads if p["component"] == "highlight"), None)
    for p in payloads:
        kind, data = p["component"], p.get("data") or {}
        if kind == "event_list":
            events = [e for e in data.get("events") or [] if e.get("title")]
            events.sort(key=lambda e: e.get("id") != picked)  # stable: the pick first, the rest as they were
            titles = [f"{e['title']} (Mitra's pick)" if picked and e.get("id") == picked else e["title"]
                      for e in events]
            lines.append(f"[Experience cards: {'; '.join(titles)}]")
        elif kind == "event_detail":
            event = data.get("event") or data
            lines.append(f"[Experience page card: {event.get('title')}]")
        elif kind == "ticket_tiers":
            tiers = [f"{t.get('name')} {format_inr(t.get('price')) or ''} each"
                     + (" (sold out)" if t.get("soldOut") else "") for t in data.get("tiers") or []]
            lines.append(f"[Ticket options: {'; '.join(tiers)}]")
        elif kind == "cart":
            cart = data.get("cart") or {}
            items = ", ".join(f"{t.get('quantity')} × {t.get('ticketTierName')}"
                              for t in cart.get("cartTicketTiers") or [])
            coupon = (f"; coupon {cart['appliedCouponCode']} saves {format_inr(cart.get('discountBaseAmount'))}"
                      if cart.get("appliedCouponCode") else "")
            lines.append(f"[Cart: {items}{coupon}; total {format_inr(cart.get('grandTotalAmount'))}]")
        elif kind == "club_list":
            lines.append(f"[Club cards: {'; '.join(c.get('name') or '' for c in data.get('clubs') or [])}]")
        elif kind == "booking_list":
            rows = [f"{b.get('eventTitle')} on {b.get('slotDate')}, {str(b.get('status') or '').lower()}"
                    for b in data.get("bookings") or data.get("data") or []]
            lines.append(f"[Your bookings: {'; '.join(rows)}]")
        elif kind == "action":
            lines.append(f"[Button: {data.get('label')}]")
    return lines


class Customer:
    """One customer for one chat: its goal, and what it has said and heard so far."""

    def __init__(self, model: Model, goal: str, language: str, client: AsyncOpenAI | None = None) -> None:
        self.model = model
        self.client = client or models.client(model, max_retries=2)
        self.messages = [{"role": "system", "content": _SYSTEM.format(
            goal=goal, language=_LANGUAGES.get(language, language), stop=STOP)}]
        self.cost_inr = 0.0

    def hear(self, reply: str, payloads: list[dict]) -> None:
        """Mitra's turn: to the customer model, Mitra is the "user"."""
        self.messages.append({"role": "user", "content": "\n".join([reply.strip() or "(no reply)", *screen(payloads)])})

    async def say(self) -> tuple[str | None, bool]:
        """The customer's next message, and whether it has stopped. Words sent with the stop ("too much,
        I'll pass ###STOP###") are its goodbye: logged, never sent to Mitra. None: it sent nothing at all."""
        messages = self.messages if len(self.messages) > 1 else [*self.messages, {"role": "user", "content": _OPENING}]
        text = ""
        # glm5.3 thinks before it writes, and now and then the thinking is all it sends back (2026-11-16):
        # an empty message would reach Mitra as the customer's, so ask again.
        for _ in range(_TRIES):
            text = _SPEAKER.sub("", (await self._ask(messages)).strip())
            if text:
                break
        if not text:
            return None, True  # still nothing: the customer model failed, not Mitra
        self.messages.append({"role": "assistant", "content": text})
        return text.replace(STOP, "").strip(), STOP in text

    async def _ask(self, messages: list[dict]) -> str:
        """One message from the customer model (maybe empty), paid for."""
        if self.model.provider == "openai":
            # No temperature: OpenAI documents none for its reasoning models. The output cap counts the thinking.
            response = await self.client.responses.create(
                model=self.model.id, instructions=messages[0]["content"], input=messages[1:],
                reasoning={"effort": self.model.reasoning_effort}, max_output_tokens=4000, store=False)
            usage = response.usage
            if usage:
                details = getattr(usage, "input_tokens_details", None)
                self.cost_inr += self.model.cost_inr(usage.input_tokens, getattr(details, "cached_tokens", 0) or 0,
                                                     usage.output_tokens)
            return response.output_text or ""
        response = await self.client.chat.completions.create(
            model=self.model.id, messages=messages, max_tokens=1000, temperature=0.7,
            extra_body={"reasoning_effort": self.model.reasoning_effort})
        if usage := response.usage:
            details = getattr(usage, "prompt_tokens_details", None)
            self.cost_inr += self.model.cost_inr(usage.prompt_tokens, getattr(details, "cached_tokens", 0) or 0,
                                                 usage.completion_tokens)
        return response.choices[0].message.content or ""
